# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""A row of the CSV import is not a success if the member will not be invoiced (#4934).

Real files through process_import_background, up to the first invoice.
"""

from unittest.mock import patch

import frappe
from frappe.utils import today

from verenigingen.services.billing.eligibility_checker import EligibilityChecker, EligibilityResult
from verenigingen.services.csv_import.member_import_service import MemberImportService
from verenigingen.tests.support.next_period_invoice import invoice_next_period, only_dues_schedule
from verenigingen.utils.error_handling import sanitize_error_for_audit
from verenigingen.verenigingen.doctype.mijnrood_csv_import.mijnrood_csv_import import (
    process_import_background,
    validate_import_file,
)
from verenigingen.verenigingen.doctype.mijnrood_csv_import.test_mijnrood_csv_import_pipeline import (
    _BaseMijnroodPipelineTest,
)

SCHEDULE = "Membership Dues Schedule"


class TestCsvRowNotInvoiced4934(_BaseMijnroodPipelineTest):
    def setUp(self):
        super().setUp()
        self._save_settings()
        # Mock justified: Infrastructure - the import commits, so a running worker would take its jobs
        queue = patch("frappe.enqueue")
        queue.start()
        self.addCleanup(queue.stop)
        self.number = str(4934000 + int(frappe.generate_hash(length=4), 16))

    def tearDown(self):
        self._restore_settings()
        super().tearDown()

    def _type_4934(self, label, minimum=5):
        """A membership type whose monthly template is the one of the setting."""
        mtype = self.create_test_membership_type(f"{label} 4934", minimum_amount=minimum, amount=10)
        template = self.ensure_dues_schedule_template(
            f"Monthly {mtype.name}",
            {
                "billing_frequency": "Monthly",
                "dues_rate": 10,
                "suggested_amount": 10,
                "minimum_amount": minimum,
                "membership_type": mtype.name,
                "contribution_mode": "Fixed",
            },
        )
        frappe.db.set_single_value("Verenigingen Settings", "csv_monthly_dues_schedule", template.name)
        return mtype.name

    def _import_4934(self, *rows):
        """Import these rows as one file. Returns the import."""
        base = {
            "Lidnr": self.number,
            "Voornaam": "Csv",
            "Achternaam": f"Row{self.number}",
            "E-mailadres": f"csv{self.number}@example.org",
            "Inschrijfdataum": today(),
        }
        doc = self._make_import_doc(
            [{**base, **row} for row in rows], create_volunteer_records=0, create_user_accounts=0
        )
        process_import_background(doc.name)
        for name in frappe.get_all("Membership", {"member": ["in", self._members_4934()]}, pluck="name"):
            # Before the membership type: cancelling one saves the schedule, which needs the type.
            self.factory.track_document("Membership", name, priority=5)
        for name in self._members_4934():
            self.factory.track_document("Member", name)
        doc.reload()
        self.assertEqual(doc.import_status, "Completed", doc.error_log)
        return doc

    def _members_4934(self):
        return frappe.get_all("Member", {"member_id": ["like", f"{self.number}%"]}, pluck="name")

    def _member_4934(self):
        return frappe.db.get_value("Member", {"member_id": self.number})

    def _expired_member_4934(self, mtype, amount="10"):
        """A member of an earlier import. The membership expired; that does not end the schedule."""
        doc = self._import_4934(
            {"Lidmaatschapstype": mtype, "Contributiebedrag": amount, "Betaalperiode": "Maandelijks"}
        )
        self.assert_success_4934(doc)
        frappe.db.set_value("Membership", {"member": self._member_4934()}, "status", "Expired")
        return only_dues_schedule(self._member_4934()).name

    def assert_success_4934(self, doc):
        self.assertIn("Import completed successfully", doc.import_summary)
        self.assertFalse(doc.error_log)

    def assert_attention_4934(self, doc, *words, count=1):
        self.assertNotIn("successfully", doc.import_summary)
        self.assertIn(f"{count} need attention", doc.import_summary)
        for word in words:
            self.assertIn(word, doc.error_log)

    def _active_memberships_4934(self):
        return frappe.db.count(
            "Membership", {"member": self._member_4934(), "status": "Active", "docstatus": 1}
        )

    def test_an_ordinary_row_is_a_success_and_is_invoiced(self):
        doc = self._import_4934(
            {
                "Lidmaatschapstype": self._type_4934("A"),
                "Contributiebedrag": "12,50",
                "Betaalperiode": "Maandelijks",
            }
        )
        self.assert_success_4934(doc)
        self.assertEqual(invoice_next_period(self, only_dues_schedule(self._member_4934())), (12.5, 1))

    def test_a_client_cannot_add_lines_to_the_result(self):
        """The lines belong to one run. A field of the same name on a sent document does nothing."""
        doc = self._make_import_doc([], create_volunteer_records=0, create_user_accounts=0)
        sent = frappe.get_doc({**doc.as_dict(), "_need_attention": ["Row 1 sent by a client"]})
        self.assertEqual(sent._need_attention, ["Row 1 sent by a client"])  # so it did arrive
        sent._finalize_import_results(0, 0, 0, [])
        doc.reload()
        self.assert_success_4934(doc)

    def test_an_expired_member_who_gets_another_type_needs_attention(self):
        schedule = self._expired_member_4934(self._type_4934("A"))
        new_type = self._type_4934("B")
        doc = self._import_4934(
            {"Lidmaatschapstype": new_type, "Contributiebedrag": "10", "Betaalperiode": "Maandelijks"}
        )
        self.assert_attention_4934(
            doc,
            "Row 2",
            self.number,
            sanitize_error_for_audit(schedule),
            "Type mismatch",
            "Make the membership by hand",
            "for type B",
        )
        self.assertEqual(self._active_memberships_4934(), 0)

        # What the message asks staff to do works.
        membership = frappe.get_doc(
            {
                "doctype": "Membership",
                "member": self._member_4934(),
                "membership_type": new_type,
                "start_date": today(),
            }
        ).insert()
        membership.submit()
        self.factory.track_document("Membership", membership.name, priority=5)
        stored = only_dues_schedule(self._member_4934())
        stored.membership_type = new_type
        stored.save()
        self.assertEqual(invoice_next_period(self, only_dues_schedule(self._member_4934())), (10.0, 1))

    def test_a_schedule_that_is_not_active_needs_attention(self):
        mtype = self._type_4934("A")
        schedule = self._expired_member_4934(mtype)
        row = {"Lidmaatschapstype": mtype, "Contributiebedrag": "10", "Betaalperiode": "Maandelijks"}
        for values, words in (
            ({"status": "Paused"}, "status Paused"),
            ({"status": "Active", "auto_generate": 0}, "Auto generation is disabled"),
            ({"auto_generate": 1, "test_mode": 1}, "test mode"),
        ):
            with self.subTest(words):
                frappe.db.set_value(SCHEDULE, schedule, values)
                self.assert_attention_4934(self._import_4934(row), words)
                self.assertEqual(self._active_memberships_4934(), 0)

    def test_an_old_schedule_with_another_amount_needs_attention(self):
        mtype = self._type_4934("A")
        self._expired_member_4934(mtype)
        doc = self._import_4934(
            {"Lidmaatschapstype": mtype, "Contributiebedrag": "12", "Betaalperiode": "Maandelijks"}
        )
        self.assert_attention_4934(doc, "12.00 (Monthly)", "10.00 (Monthly)", "already has dues schedule")
        self.assertEqual(self._active_memberships_4934(), 0)

    def test_an_old_schedule_with_another_frequency_follows_the_file(self):
        """The file is a choice of staff, and the member is billed what it says."""
        mtype = self._type_4934("A")
        self._expired_member_4934(mtype)
        annual = self.ensure_dues_schedule_template(
            f"Annual {mtype}",
            {
                "billing_frequency": "Annual",
                "dues_rate": 10,
                "suggested_amount": 10,
                "minimum_amount": 5,
                "membership_type": mtype,
                "contribution_mode": "Fixed",
            },
        )
        frappe.db.set_single_value("Verenigingen Settings", "csv_annual_dues_schedule", annual.name)
        self.assert_success_4934(
            self._import_4934(
                {"Lidmaatschapstype": mtype, "Contributiebedrag": "10", "Betaalperiode": "Jaarlijks"}
            )
        )
        self.assertEqual(invoice_next_period(self, only_dues_schedule(self._member_4934())), (10.0, 12))

    def test_a_member_whose_schedule_was_cancelled(self):
        """The pipeline makes no new schedule next to a cancelled one that it may not reuse."""
        mtype = self._type_4934("A")
        schedule = self._expired_member_4934(mtype)
        frappe.db.set_value(SCHEDULE, schedule, "status", "Cancelled")
        row = {"Lidmaatschapstype": mtype, "Contributiebedrag": "10", "Betaalperiode": "Maandelijks"}
        self.assert_attention_4934(
            self._import_4934(row), "never be invoiced", "and its dues schedule by hand"
        )
        self.assertEqual(self._active_memberships_4934(), 0)

        # A Lifetime membership has no schedule: nothing is due, in the first import and in a later one.
        frappe.db.set_value("Membership Type", mtype, "billing_period", "Lifetime")
        frappe.clear_document_cache("Membership Type", mtype)
        self.assert_success_4934(self._import_4934(row))
        self.assertEqual(self._active_memberships_4934(), 1)
        self.assert_success_4934(self._import_4934(row))

    def test_a_member_who_left_and_comes_back_with_the_import_is_invoiced(self):
        mtype = self._type_4934("A")
        self._expired_member_4934(mtype)
        frappe.db.set_value("Membership", {"member": self._member_4934()}, "status", "Active")
        membership = frappe.get_doc("Membership", {"member": self._member_4934()})
        membership.cancel()
        frappe.db.set_value("Member", self._member_4934(), "status", "Quit")
        doc = self._import_4934(
            {"Lidmaatschapstype": mtype, "Contributiebedrag": "12,50", "Betaalperiode": "Maandelijks"}
        )
        self.assert_attention_4934(doc, "=== 1 member(s) active again after leaving ===")
        self.assertEqual(doc.error_log.count("==="), 2, doc.error_log)  # that one heading only
        self.assertNotIn("no invoices", doc.error_log)
        self.assertEqual(invoice_next_period(self, only_dues_schedule(self._member_4934())), (12.5, 1))

    def test_an_amount_of_zero_is_not_replaced_by_the_standard_amount(self):
        doc = self._import_4934(
            {
                "Lidmaatschapstype": self._type_4934("A"),
                "Contributiebedrag": "0",
                "Betaalperiode": "Maandelijks",
            }
        )
        self.assert_attention_4934(doc, "0.00 (Monthly)", "10.00 (Monthly)", "Correct this and import again")
        self.assertEqual(self._active_memberships_4934(), 0)

    def test_importing_the_same_file_again_after_the_invoice_is_a_success(self):
        row = {
            "Lidmaatschapstype": self._type_4934("A"),
            "Contributiebedrag": "12,50",
            "Betaalperiode": "Maandelijks",
        }
        self._import_4934(row)
        self.assertEqual(invoice_next_period(self, only_dues_schedule(self._member_4934())), (12.5, 1))
        self.assert_success_4934(self._import_4934(row))

        # Mock justified: the answer of the check while the period is already invoiced, which is no obstacle
        with patch.object(
            EligibilityChecker,
            "check_for_duplicates",
            return_value=EligibilityResult(False, "already invoiced", "duplicate"),
        ):
            self.assert_success_4934(self._import_4934(row))

    def test_an_amount_in_the_member_record_is_named_as_the_cause(self):
        mtype = self._type_4934("A")
        self._import_4934({})
        frappe.db.set_value("Member", self._member_4934(), "dues_rate", 31)
        row = {"Lidmaatschapstype": mtype, "Contributiebedrag": "10", "Betaalperiode": "Maandelijks"}
        self.assert_attention_4934(self._import_4934(row), "31.00 (Monthly)", "member record")
        self.assert_success_4934(self._import_4934({**row, "Contributiebedrag": "31"}))
        self.assertEqual(invoice_next_period(self, only_dues_schedule(self._member_4934())), (31.0, 1))

    def test_an_active_member_whose_schedule_is_paused_needs_attention(self):
        mtype = self._type_4934("A")
        row = {"Lidmaatschapstype": mtype, "Contributiebedrag": "10", "Betaalperiode": "Maandelijks"}
        self.assert_success_4934(self._import_4934(row))
        frappe.db.set_value(SCHEDULE, only_dues_schedule(self._member_4934()).name, "status", "Paused")
        self.assert_attention_4934(self._import_4934(row), "Row 2", "status Paused")
        self.assertEqual(self._active_memberships_4934(), 1)

    def test_a_second_row_with_another_amount_or_frequency_needs_attention(self):
        row = {
            "Lidmaatschapstype": self._type_4934("A"),
            "Contributiebedrag": "10",
            "Betaalperiode": "Maandelijks",
        }
        doc = self._import_4934(row, {**row, "Contributiebedrag": "12"})
        self.assert_attention_4934(doc, "1 row(s) not imported", "only row 2 counts")
        self.assertNotIn("no invoices", doc.error_log + doc.import_summary)
        self.assertEqual(self._active_memberships_4934(), 1)
        doc = self._import_4934({**row, "Contributiebedrag": "12"})
        self.assert_attention_4934(doc, "Row 2", "12.00 (Monthly)", "10.00 (Monthly)")
        self.assertIn("nothing was changed in the dues", doc.error_log)
        self.assertNotIn("no invoices", doc.error_log + doc.import_summary)
        doc = self._import_4934({**row, "Betaalperiode": "Jaarlijks"})
        self.assert_attention_4934(doc, "10.00 (Annual)", "10.00 (Monthly)")
        self.assert_success_4934(self._import_4934({**row, "Contributiebedrag": ""}))
        self.assertEqual(invoice_next_period(self, only_dues_schedule(self._member_4934())), (10.0, 1))

    def test_a_row_with_a_type_and_no_amount_column_needs_attention(self):
        doc = self._import_4934({"Lidmaatschapstype": self._type_4934("A")})
        self.assert_attention_4934(doc, "no active membership", "Contributiebedrag")

    def test_a_file_without_membership_data_is_a_success(self):
        self.assert_success_4934(self._import_4934({}))

    def test_a_member_without_an_email_address_gets_a_customer_and_is_invoiced(self):
        doc = self._import_4934(
            {
                "E-mailadres": "",
                "Lidmaatschapstype": self._type_4934("A"),
                "Contributiebedrag": "10",
                "Betaalperiode": "Maandelijks",
            }
        )
        self.assert_success_4934(doc)
        self.assertEqual(invoice_next_period(self, only_dues_schedule(self._member_4934())), (10.0, 1))

    def test_a_failed_membership_leaves_no_customer(self):
        doc = self._import_4934(
            {
                "E-mailadres": "",
                "Lidmaatschapstype": self._type_4934("A"),
                "Contributiebedrag": "1",
                "Betaalperiode": "Maandelijks",
            }
        )
        self.assert_attention_4934(doc, "minimum")
        self.assertEqual(frappe.db.count("Customer", {"member": self._member_4934()}), 0)

    def test_the_reason_stays_visible_next_to_other_errors(self):
        """Another row that is refused may not push this reason out of the log."""
        mtype = self._type_4934("A")
        row = {"Lidmaatschapstype": mtype, "Betaalperiode": "Maandelijks"}
        other = {
            "Lidnr": f"{self.number}9",
            "Achternaam": f"Other{self.number}",
            "E-mailadres": f"other{self.number}@example.org",
        }
        real = MemberImportService.create_or_update_member

        def refuse_other(service, row_data, **kwargs):
            if row_data["member_id"] == other["Lidnr"]:
                raise frappe.ValidationError("another error")
            return real(service, row_data=row_data, **kwargs)

        # Mock justified: the kind of refusal of the other row does not matter
        with patch.object(MemberImportService, "create_or_update_member", refuse_other):
            doc = self._import_4934(
                {**row, "Contributiebedrag": "1"}, {**row, **other, "Contributiebedrag": "10"}
            )
        self.assert_attention_4934(doc, "minimum", "another error", count=2)
        self.assertLess(
            doc.error_log.index("minimum"), doc.error_log.index("another error"), "the log is cut"
        )

    def test_a_row_that_is_not_imported_is_not_a_success(self):
        doc = self._import_4934({"Lidmaatschapstype": "onbekend"})
        self.assert_attention_4934(doc, "1 row(s) not imported")

    def test_a_row_that_fails_is_not_a_success(self):
        for outcome in (frappe.ValidationError("another error"), ("failed: another reason", None)):
            with self.subTest(outcome=outcome):
                # Mock justified: why the row fails does not matter
                with patch.object(
                    MemberImportService,
                    "create_or_update_member",
                    side_effect=[outcome],
                ):
                    doc = self._import_4934({})
                self.assertNotIn("successfully", doc.import_summary)
                self.assertIn("1 need attention", doc.import_summary)

    def test_who_is_not_invoiced_is_named_in_the_summary(self):
        doc = self._import_4934({"Lidmaatschapstype": self._type_4934("A")})
        self.assertIn(
            f"1 member(s) for whom no invoices will be made: Lidnr {self.number}", doc.import_summary
        )

    def test_who_comes_back_and_is_not_invoiced_is_counted_once(self):
        mtype = self._type_4934("A")
        self._import_4934({})
        frappe.db.set_value("Member", self._member_4934(), "status", "Quit")
        doc = self._import_4934({"Lidmaatschapstype": mtype})
        self.assert_attention_4934(
            doc, "active again after leaving", "no invoices will be made", "Contributiebedrag"
        )

    def _row_outcomes_4934(self, outcomes):
        """These members' rows fail in the member step: `outcomes` is {Lidnr: exception or return value}."""
        real = MemberImportService.create_or_update_member

        def fail_or_import(service, row_data, **kwargs):
            outcome = outcomes.get(row_data["member_id"])
            if isinstance(outcome, Exception):
                raise outcome
            return outcome or real(service, row_data=row_data, **kwargs)

        # Mock justified: why the row fails does not matter
        return patch.object(MemberImportService, "create_or_update_member", fail_or_import)

    def _other_row_4934(self, suffix, **values):
        number = f"{self.number}{suffix}"
        return {"Lidnr": number, "E-mailadres": f"csv{number}@example.org", **values}

    def _full_log_4934(self, doc):
        name = frappe.db.get_value(
            "File", {"attached_to_name": doc.name, "file_name": ["like", "import_errors%"]}
        )
        self.assertTrue(name, "no full log attached")
        return frappe.get_doc("File", name).get_content()

    def test_a_row_that_raises_does_not_replace_the_lines_of_other_rows(self):
        # The columns of the file are those of the first row
        empty = {"Adres": "", "Plaats": ""}
        failed, raised = self._other_row_4934(1, **empty), self._other_row_4934(2, **empty)
        # A street of 390 characters does not fit in an address
        no_address = {"Adres": "Lange straat " * 30, "Plaats": "Utrecht"}
        outcomes = {
            failed["Lidnr"]: ("failed: another reason", None),
            raised["Lidnr"]: frappe.ValidationError("another error"),
        }
        with self._row_outcomes_4934(outcomes):
            doc = self._import_4934(failed, no_address, raised)

        self.assertIn("2 need attention", doc.import_summary)
        for text in (doc.error_log, self._full_log_4934(doc)):
            for line in ("failed: another reason", "related record issues: address", "another error"):
                self.assertEqual(text.count(line), 1, f"{line!r} in:\n{text}")

    def test_the_report_and_mollie_are_not_cut_off_by_many_rows(self):
        mtype = self._type_4934("A")
        below = {"Lidmaatschapstype": mtype, "Contributiebedrag": "1", "Betaalperiode": "Maandelijks"}
        self._import_4934(below)
        # Dead, with a subscription at Mollie still running: a critical issue for the next import
        member = frappe.get_doc("Member", self._member_4934())
        member.db_set("status", "Deceased")
        customer = member.customer or self.factory.create_test_customer().name
        member.db_set("customer", customer)
        frappe.db.set_value("Customer", customer, "custom_mollie_subscription_id", "sub_madeup")

        raising = [self._other_row_4934(n) for n in range(100, 155)]
        outcomes = {row["Lidnr"]: frappe.ValidationError(f"error of {row['Lidnr']};") for row in raising}
        with self._row_outcomes_4934(outcomes):
            doc = self._import_4934(below, self._other_row_4934(1, **below), *raising)

        full = self._full_log_4934(doc)
        for text in (doc.error_log, full):
            parts = (
                "no invoices will be made",
                "status was not changed",
                "CRITICAL MOLLIE ISSUES",
                "sub_madeup",
            )
            for part in (*parts, "Validation Warnings"):
                self.assertEqual(text.count(part), 1, f"{part!r} in:\n{text}")
        self.assertIn("more errors", doc.error_log)
        self.assertNotIn(f"error of {raising[-1]['Lidnr']};", doc.error_log)
        for row in raising:
            self.assertIn(f"error of {row['Lidnr']};", full)
        self.assertIn(f"Total Errors: {len(raising)}", full)

    def test_a_failed_membership_is_told_once(self):
        mtype = self._type_4934("A")
        row = {"Lidmaatschapstype": mtype, "Contributiebedrag": "1", "Betaalperiode": "Maandelijks"}
        doc = self._import_4934(row)
        self.assert_attention_4934(doc, "no invoices will be made", "minimum")
        self.assertNotIn("related record issues", doc.error_log)

        other = self._other_row_4934(1, Adres="Lange straat " * 30, Plaats="Utrecht", **row)
        doc = self._import_4934(other)
        self.assertIn("related record issues: address", doc.error_log)
        self.assertNotIn("address, membership", doc.error_log)

    def test_a_file_that_passes_the_check_empties_the_error_log(self):
        for row, status, log in (
            ({"Lidnr": "1", "Voornaam": "Csv", "Achternaam": "Check"}, "success", ""),
            ({"Plaats": "Utrecht", "Postcode": "1234 AB"}, "error", "Missing required columns"),
        ):
            with self.subTest(status):
                doc = self._make_import_doc([row], create_volunteer_records=0, create_user_accounts=0)
                doc.db_set("error_log", "of an earlier check")
                self.assertEqual(validate_import_file(doc.name)["status"], status)
                stored = frappe.db.get_value("Mijnrood CSV Import", doc.name, "error_log") or ""
                self.assertNotIn("earlier", stored)
                self.assertIn(log, stored) if log else self.assertEqual(stored, "")

    def test_an_import_does_not_keep_the_log_of_an_earlier_check(self):
        """A file whose check failed can still be submitted."""
        row = self._other_row_4934(1, Voornaam="Csv", Achternaam="Earlier", Inschrijfdataum=today())
        doc = self._make_import_doc([row], create_volunteer_records=0, create_user_accounts=0)
        doc.db_set("error_log", "of an earlier check")
        with self._row_outcomes_4934({row["Lidnr"]: frappe.ValidationError("another error")}):
            process_import_background(doc.name)
        stored = frappe.db.get_value("Mijnrood CSV Import", doc.name, "error_log")
        self.assertIn("another error", stored)
        self.assertNotIn("earlier check", stored)
