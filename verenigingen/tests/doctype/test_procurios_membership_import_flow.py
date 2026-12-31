# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""Real integration flow tests for the Procurios membership importer.

Creates real Members (with a procurios_id), real Membership Types wired to
real dues-schedule templates, and configures Verenigingen Settings with real
CSV dues-schedule templates. No business logic is mocked: the per-row
processor, MembershipImportService, and the Membership controller all run for
real, and we assert the observable effects (counters, created Membership
status, dues-schedule existence, error_log contents).
"""

import os
import tempfile
from unittest.mock import patch

import frappe
from frappe.utils import add_years, today

from verenigingen.tests.utils.force_delete import force_delete

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.membership.test_member_check_then_insert_4630 import (
    membership_row_held_during_insert,
)
from verenigingen.tests.support.procurios_import_stubs import (
    _submit_import_doc_without_worker_2491,
)
from verenigingen.services.billing.eligibility_checker import EligibilityChecker, EligibilityResult
from verenigingen.services.member.approval import application_payments
from verenigingen.tests.support.customer_creation_faults import BROKEN_CUSTOMER_GROUP, break_customer_group
from verenigingen.tests.support.no_worker_dispatch import NoWorkerDispatch
from verenigingen.tests.support.non_resumable_errors import deadlock, lock_wait_timeout
from verenigingen.utils.csv.procurios_membership_validator import ProcuriosMembershipRow
from verenigingen.utils.error_handling import sanitize_error_for_audit
from verenigingen.verenigingen.doctype.procurios_membership_import.procurios_membership_import import (
    process_import_background,
)

HEADER = "Debiteur Id,Debiteur Naam,Type,Looptijd,Ingangsdatum,Opgezegd,Einddatum,Normale prijs (type),Id"

SETTINGS_FIELDS = (
    "csv_monthly_dues_schedule",
    "csv_quarterly_dues_schedule",
    "csv_annual_dues_schedule",
)


def _logged_4934(text):
    """`text` as the error log shows it: the sanitizer takes the timestamp in a test name for a phone number."""
    return sanitize_error_for_audit(text)


class TestMembershipImportFlow(NoWorkerDispatch, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._created_files = []
        self._created_imports = []
        self._created_users = []

        # Real Membership Types for the two mapped Procurios types.
        self.monthly_type = self.create_test_membership_type("ProcMonthly", amount=2.5)
        self.annual_type = self.create_test_membership_type("ProcAnnual", amount=20.0)

        # Real dues-schedule templates wired into Verenigingen Settings so the
        # active-membership path can resolve a template from payment_period.
        self._saved_settings = {
            f: frappe.db.get_single_value("Verenigingen Settings", f) for f in SETTINGS_FIELDS
        }
        settings = frappe.get_single("Verenigingen Settings")

        # Wire the CSV monthly template to the SAME membership type the active row
        # maps to (self.monthly_type), and make it a DISTINCT template from the
        # type's auto-created default. MembershipCreationService._resolve_dues_template
        # rejects a payment-period template whose membership_type differs from the
        # row's type and silently falls back to the type's default template. If the
        # CSV template were tied to an arbitrary type (or were the same as the
        # default), the "dues schedule created" assertion would pass even when the
        # payment_period -> csv_*_dues_schedule resolution is broken. The unique name
        # keeps the template tied to *this* test's unique membership type.
        self.monthly_template = self.ensure_dues_schedule_template(
            f"Procurios Monthly {self.monthly_type.name}",
            {
                "membership_type": self.monthly_type.name,
                "billing_frequency": "Monthly",
                "dues_rate": 2.5,
                "suggested_amount": 2.5,
                "minimum_amount": 1.25,
            },
        )
        settings.csv_monthly_dues_schedule = self.monthly_template.name
        settings.csv_quarterly_dues_schedule = self.ensure_dues_schedule_template("Procurios Quarterly").name
        settings.csv_annual_dues_schedule = self.ensure_dues_schedule_template("Procurios Annual").name
        settings.flags.ignore_validate = True
        settings.flags.ignore_mandatory = True
        settings.save(ignore_permissions=True)
        frappe.db.commit()

    def tearDown(self):
        for name in self._created_imports:
            force_delete("Procurios Membership Import", name)
        for name in self._created_files:
            force_delete("File", name)
        for name in self._created_users:
            force_delete("User", name)
        settings = frappe.get_single("Verenigingen Settings")
        for field, value in self._saved_settings.items():
            settings.set(field, value)
        settings.flags.ignore_validate = True
        settings.flags.ignore_mandatory = True
        settings.save(ignore_permissions=True)
        frappe.db.commit()
        super().tearDown()

    # ---- helpers ----

    def _make_csv_file(self, rows):
        fd, path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(HEADER + "\n")
            for r in rows:
                f.write(r + "\n")
        with open(path, "rb") as fh:
            filedoc = frappe.get_doc(
                {
                    "doctype": "File",
                    "file_name": "procurios_memb_flow.csv",
                    "is_private": 1,
                    "content": fh.read(),
                }
            ).insert(ignore_permissions=True)
        os.unlink(path)
        self._created_files.append(filedoc.name)
        return filedoc.file_url

    def _make_import_doc(self, csv_url):
        return frappe.get_doc(
            {"doctype": "Procurios Membership Import", "csv_file": csv_url, "csv_delimiter": "Comma"}
        ).insert(ignore_permissions=True)

    def _run_import(self, rows, mapping, as_user=None):
        """Create + validate the import doc, apply the type mapping, SUBMIT it,
        then run the background processor synchronously. Returns the reloaded doc.

        This mirrors the production trigger: the real UI submits the import doc,
        and BaseCSVImport.on_submit enqueues process_import_background with
        now=False (which does NOT run inline in tests). We therefore submit the
        doc (docstatus=1) and then run the enqueued job by hand against the
        SUBMITTED doc, exactly as a worker would. Running the job on a submitted
        doc is what surfaces the post-submit child-table-write regression that a
        draft-only harness never caught.

        The doc prep (validate/save/submit) always runs as the current (admin)
        user; only the background processor runs as `as_user` when supplied, so
        tests can exercise the importer under a non-System-Manager identity.
        """
        url = self._make_csv_file(rows)
        doc = self._make_import_doc(url)
        self._created_imports.append(doc.name)

        # Populates membership_type_mapping from the CSV's distinct Type values.
        doc._validate_and_preview_csv()
        doc.reload()

        # The mapping must be complete BEFORE submit — membership_type_mapping is
        # not allow_on_submit, so it can only be written while docstatus=0.
        for child in doc.membership_type_mapping:
            if child.procurios_type in mapping:
                child.membership_type = mapping[child.procurios_type]
        doc.save()
        _submit_import_doc_without_worker_2491(doc)
        frappe.db.commit()

        if as_user:
            original_user = frappe.session.user
            try:
                frappe.set_user(as_user)
                process_import_background(doc.name, test_mode=False)
            finally:
                frappe.set_user(original_user)
        else:
            process_import_background(doc.name, test_mode=False)

        doc.reload()
        return doc

    def _make_non_sm_admin_user(self):
        """Create a user that can drive the importer but is NOT a System Manager.

        Two gates guard the background job:
        - ``prepare_background_import`` calls ``frappe.only_for(Roles.ADMIN_ROLES)``
          (System Manager, Verenigingen Administrator, Verenigingen Staff) — cleared by holding the
          *Verenigingen Administrator ROLE* (an atomic role that does NOT confer
          System Manager).
        - ``process_import_background`` is ``@critical_api`` (CRITICAL) — granted
          only through a role PROFILE (Rule 4). The *Verenigingen Treasurer*
          profile grants CRITICAL and, unlike the Verenigingen Administrator
          profile, does NOT bundle System Manager.

        Result: the user clears both gates yet ``frappe.get_roles`` excludes
        System Manager, so ``Membership.validate_dates``'s minimum-1-year rule
        still THROWS for it — proving the per-row Administrator elevation inside
        ``_create_historical_membership`` is load-bearing.
        """
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        email = "procurios.import.nonsm@example.com"
        if not frappe.db.exists("User", email):
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": email,
                    "first_name": "Procurios",
                    "last_name": "NonSM",
                    "send_welcome_email": 0,
                }
            ).insert(ignore_permissions=True)
        self._created_users.append(email)

        # Assigning the profile syncs the user's roles to EXACTLY the profile's set.
        grant_matching_role_profiles(email, "Verenigingen Treasurer")

        # Add the Verenigingen Administrator ROLE directly (bypassing User.save,
        # which would re-strip it back to the profile's role set) so the
        # only_for(ADMIN_ROLES) gate passes. This role does NOT grant System Manager.
        if "Verenigingen Administrator" not in frappe.get_roles(email):
            frappe.get_doc(
                {
                    "doctype": "Has Role",
                    "parent": email,
                    "parenttype": "User",
                    "parentfield": "roles",
                    "role": "Verenigingen Administrator",
                }
            ).insert(ignore_permissions=True)
        frappe.db.commit()
        frappe.clear_cache(user=email)
        return email

    # ---- tests ----

    def test_active_row_creates_membership_and_dues_schedule(self):
        member = self.create_test_member(procurios_id="900001")
        doc = self._run_import(
            ["900001,Test A,Maandlid,1 Maand,2022-11-27,,,2.5,900001"],
            {"Maandlid": self.monthly_type.name},
        )
        self.assertEqual(doc.memberships_created, 1)
        m = frappe.get_all(
            "Membership",
            filters={"member": member.name},
            fields=["name", "status", "procurios_membership_id"],
        )
        self.assertEqual(len(m), 1)
        self.assertEqual(m[0].status, "Active")
        self.assertEqual(m[0].procurios_membership_id, "900001")

        # Prove the dues schedule was built from the CSV monthly template resolved
        # via payment_period ("Maandelijks" -> csv_monthly_dues_schedule), NOT from
        # the membership type's fallback default template. Asserting mere existence
        # would pass even if the payment_period resolution silently fell back.
        schedule = frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": member.name, "is_template": 0},
            ["name", "template_reference"],
            as_dict=True,
        )
        self.assertIsNotNone(schedule, "no dues schedule was created for the active member")
        self.assertEqual(
            schedule.template_reference,
            self.monthly_template.name,
            "dues schedule must come from the CSV payment-period template, not the "
            "membership type's fallback default",
        )

    def test_no_member_skips_and_logs(self):
        doc = self._run_import(
            ["999999,Nobody,Maandlid,1 Maand,2022-11-27,,,2.5,900002"],
            {"Maandlid": self.monthly_type.name},
        )
        self.assertEqual(doc.memberships_created, 0)
        self.assertEqual(doc.memberships_skipped, 1)
        self.assertIn("no Member with procurios_id=999999", doc.error_log)

    def test_cancelled_row_creates_historical_no_dues(self):
        member = self.create_test_member(procurios_id="900003")
        doc = self._run_import(
            ["900003,Test C,Jaarlid,1 Jaar,2018-01-01,2020-06-01,,20,900003"],
            {"Jaarlid": self.annual_type.name},
        )
        self.assertEqual(doc.memberships_created, 1)
        m = frappe.get_all(
            "Membership",
            filters={"member": member.name},
            fields=["name", "status"],
        )
        self.assertEqual(len(m), 1)
        self.assertEqual(m[0].status, "Cancelled")
        self.assertFalse(frappe.db.exists("Membership Dues Schedule", {"member": member.name}))

    def test_idempotent_rerun_creates_nothing_new(self):
        member = self.create_test_member(procurios_id="900004")
        rows = ["900004,Test D,Maandlid,1 Maand,2022-11-27,,,2.5,900004"]
        first = self._run_import(rows, {"Maandlid": self.monthly_type.name})
        self.assertEqual(first.memberships_created, 1)

        second = self._run_import(rows, {"Maandlid": self.monthly_type.name})
        self.assertEqual(second.memberships_created, 0)
        self.assertEqual(frappe.db.count("Membership", {"member": member.name}), 1)

    def test_expired_row_creates_historical_expired(self):
        member = self.create_test_member(procurios_id="900007")
        # Einddatum in the past with no Opgezegd -> Expired. A historic 2018 start
        # + the annual period yields a past renewal_date, and NO cancellation_date
        # is stored, so Membership.set_status resolves to "Expired" (the cancellation
        # branch is skipped and the past-renewal branch is reached).
        doc = self._run_import(
            ["900007,Test G,Jaarlid,1 Jaar,2018-01-01,,2019-01-01,20,900007"],
            {"Jaarlid": self.annual_type.name},
        )
        self.assertEqual(doc.memberships_created, 1, msg=doc.error_log)
        m = frappe.get_all(
            "Membership",
            filters={"member": member.name},
            fields=["name", "status", "cancellation_date"],
        )
        self.assertEqual(len(m), 1)
        self.assertEqual(m[0].status, "Expired")
        self.assertFalse(m[0].cancellation_date, "Expired rows must not carry a cancellation_date")
        self.assertFalse(frappe.db.exists("Membership Dues Schedule", {"member": member.name}))

    def test_expired_row_of_a_lifetime_type_is_expired_since_its_end_date(self):
        """A Lifetime membership does not expire by itself (#5033), so the end date comes from the file."""
        member = self.create_test_member(procurios_id="900033")
        lifetime = self.create_test_membership_type("ProcLifetime", amount=20.0)
        frappe.db.set_value("Membership Type", lifetime.name, "billing_period", "Lifetime")
        frappe.clear_document_cache("Membership Type", lifetime.name)
        doc = self._run_import(
            ["900033,Test L,Levenslang,1 Jaar,2018-01-01,,2024-03-01,20,900033"],
            {"Levenslang": lifetime.name},
        )
        self.assertEqual(doc.memberships_created, 1, msg=doc.error_log)
        rows = frappe.get_all("Membership", {"member": member.name}, ["status", "renewal_date"])
        self.assertEqual([(m.status, str(m.renewal_date)) for m in rows], [("Expired", "2024-03-01")])

    def test_admin_elevation_lets_short_cancelled_row_import(self):
        """The per-row Administrator elevation is load-bearing.

        A cancelled row whose cancellation is <12 months after the start date
        trips Membership.validate_dates' minimum-1-year throw for any
        non-System-Manager user. Running the whole import as a non-SM user, the
        row would error-skip if the elevation were removed; with the elevation it
        imports as Cancelled.
        """
        member = self.create_test_member(procurios_id="900006")
        user_email = self._make_non_sm_admin_user()
        self.assertNotIn(
            "System Manager",
            frappe.get_roles(user_email),
            "test user must NOT be a System Manager or the elevation would be untested",
        )

        # cancellation 2020-06-01 is only ~5 months after start 2020-01-01 (<12mo).
        doc = self._run_import(
            ["900006,Test F,Jaarlid,1 Jaar,2020-01-01,2020-06-01,,20,900006"],
            {"Jaarlid": self.annual_type.name},
            as_user=user_email,
        )
        self.assertEqual(doc.memberships_created, 1, msg=doc.error_log)
        m = frappe.get_all(
            "Membership",
            filters={"member": member.name},
            fields=["name", "status"],
        )
        self.assertEqual(len(m), 1)
        self.assertEqual(m[0].status, "Cancelled")

    def test_mixed_batch_active_cancelled_and_no_member(self):
        """One CSV file, three rows: an active (member exists), a cancelled
        (member exists), and a no-member row. Exercises the in-loop cache
        mutations that single-row tests never touch."""
        active_member = self.create_test_member(procurios_id="910001")
        cancelled_member = self.create_test_member(procurios_id="910002")

        doc = self._run_import(
            [
                "910001,Active One,Maandlid,1 Maand,2022-11-27,,,2.5,910001",
                "910002,Cancelled Two,Jaarlid,1 Jaar,2018-01-01,2020-06-01,,20,910002",
                "919999,Ghost Three,Maandlid,1 Maand,2022-11-27,,,2.5,910003",
            ],
            {"Maandlid": self.monthly_type.name, "Jaarlid": self.annual_type.name},
        )

        # Two created (active + cancelled historical), one skipped (no member).
        self.assertEqual(doc.memberships_created, 2, msg=doc.error_log)
        self.assertEqual(doc.memberships_skipped, 1)

        # Active member -> Active Membership + dues schedule.
        active = frappe.get_all(
            "Membership",
            filters={"member": active_member.name},
            fields=["name", "status", "procurios_membership_id"],
        )
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].status, "Active")
        self.assertEqual(active[0].procurios_membership_id, "910001")
        self.assertTrue(
            frappe.db.exists(
                "Membership Dues Schedule", {"member": active_member.name, "is_template": 0}
            ),
            "active member must get a dues schedule",
        )

        # Cancelled member -> Cancelled historical Membership, no dues schedule.
        cancelled = frappe.get_all(
            "Membership",
            filters={"member": cancelled_member.name},
            fields=["name", "status"],
        )
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0].status, "Cancelled")
        self.assertFalse(
            frappe.db.exists("Membership Dues Schedule", {"member": cancelled_member.name}),
            "historical cancelled member must NOT get a dues schedule",
        )

        # No-member row skipped and logged.
        self.assertIn("no Member with procurios_id=919999", doc.error_log)

        # Skipped summary reflects exactly the one no_member skip.
        self.assertIn("no_member: 1", doc.skipped_summary)

    def _expired_membership_4775(self, member):
        old = frappe.get_doc(
            {
                "doctype": "Membership",
                "member": member,
                "membership_type": self.monthly_type.name,
                "start_date": add_years(today(), -5),
            }
        )
        old.flags.skip_dues_schedule_creation = True
        old.insert().submit()
        return old.name  # _run_import() commits it before the import starts

    def test_a_row_held_for_a_second_does_not_stop_the_import(self):
        """#4775: a lock error abandons the whole import, with the members before it done and the rest not."""
        ids = ("947751", "947752", "947753")
        members = [self.create_test_member(procurios_id=procurios_id).name for procurios_id in ids]
        old = self._expired_membership_4775(members[1])
        with membership_row_held_during_insert(self, old):
            doc = self._run_import(
                [f"{i},Test {i},Maandlid,1 Maand,2022-11-27,,,2.5,{i}" for i in ids],
                {"Maandlid": self.monthly_type.name},
            )
        self.assertEqual(doc.memberships_created, 3, doc.error_log)
        for member in members:
            self.assertEqual(frappe.db.count("Membership", {"member": member, "status": "Active"}), 1)

    def test_already_active_membership_skips_and_logs(self):
        member = self.create_test_member(procurios_id="900005")
        # Give the member a pre-existing active membership.
        self.create_test_membership(member=member.name, membership_type=self.monthly_type.name)
        doc = self._run_import(
            ["900005,Test E,Maandlid,1 Maand,2022-11-27,,,2.5,900005"],
            {"Maandlid": self.monthly_type.name},
        )
        self.assertEqual(doc.memberships_created, 0)
        self.assertIn("already has an active membership", doc.error_log)

    # ---- the payment period (Looptijd), from the file to the first invoice (#4934) ----

    def _type_with_csv_templates_4934(self, own_frequency="Annual", csv_templates_of=None):
        """A Membership Type billed `own_frequency`; the CSV templates belong to it, or to `csv_templates_of`.

        Not committed here: _run_import() commits before the import starts.
        """
        mtype = self.create_test_membership_type(f"Proc4934 {own_frequency}", amount=2.5)
        own = frappe.db.get_value("Membership Type", mtype.name, "dues_schedule_template")
        frappe.db.set_value("Membership Dues Schedule", own, "billing_frequency", own_frequency)
        for field, frequency in zip(SETTINGS_FIELDS, ("Monthly", "Quarterly", "Annual")):
            owner = csv_templates_of or mtype
            template = self.ensure_dues_schedule_template(
                f"Proc4934 {frequency} {mtype.name}",
                {
                    "membership_type": owner.name,
                    "billing_frequency": frequency,
                    "dues_rate": 2.5,
                    "suggested_amount": 2.5,
                    "minimum_amount": 1.25,
                },
            )
            frappe.db.set_single_value("Verenigingen Settings", field, template.name)
        return mtype

    def _live_schedules_4934(self, member):
        return frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member, "is_template": 0, "status": ["!=", "Cancelled"]},
            fields=["name", "billing_frequency", "dues_rate"],
        )

    def _first_invoice_4934(self, member):
        """(amount, months covered) of the first invoice that the member's schedule makes."""
        (schedule,) = self._live_schedules_4934(member)
        invoice = frappe.get_doc("Membership Dues Schedule", schedule.name).generate_invoice()
        self.assertIsNotNone(invoice, "the schedule was imported but refuses to make an invoice")
        self.factory.track_document("Sales Invoice", invoice.name)
        start = frappe.utils.getdate(invoice.custom_coverage_start_date)
        after = frappe.utils.getdate(frappe.utils.add_days(invoice.custom_coverage_end_date, 1))
        return invoice.grand_total, (after.year - start.year) * 12 + after.month - start.month

    def _assert_not_imported_4934(self, doc, member, *texts):
        self.assertEqual(doc.memberships_created, 0, doc.error_log)
        self.assertIn("error: 1", doc.skipped_summary)
        for text in texts:
            self.assertIn(text, doc.error_log)
        self.assertFalse(frappe.db.exists("Membership", {"member": member, "status": "Active"}))

    def test_4934_the_period_in_the_file_decides_how_often_the_amount_is_billed(self):
        mtype = self._type_with_csv_templates_4934()
        cases = [
            # text in Looptijd, amount in the file, months that one invoice covers
            ("1 Maand", 2.5, 1),
            ("3 maanden", 7.5, 3),
            ("1 kwartaal", 7.5, 3),
            ("12 maanden", 30.0, 12),
            ("1 Jaar", 30.0, 12),
        ]
        members = [self.create_test_member(procurios_id=f"49341{i}").name for i in range(len(cases))]
        doc = self._run_import(
            [
                f"49341{i},Test {i},Lid,{text},{frappe.utils.today()},,,{amount},49341{i}"
                for i, (text, amount, _months) in enumerate(cases)
            ],
            {"Lid": mtype.name},
        )
        self.assertEqual(doc.memberships_created, len(cases), doc.error_log)
        for member, (text, amount, months) in zip(members, cases):
            with self.subTest(looptijd=text):
                self.assertEqual(self._first_invoice_4934(member), (amount, months))

    def test_4934_half_a_year_is_imported_when_the_type_itself_is_billed_so(self):
        mtype = self._type_with_csv_templates_4934("Semi-Annual")
        member = self.create_test_member(procurios_id="493420").name
        doc = self._run_import(
            [f"493420,Test H,Lid,6 maanden,{frappe.utils.today()},,,15,493420"], {"Lid": mtype.name}
        )
        self.assertEqual(doc.memberships_created, 1, doc.error_log)
        self.assertEqual(self._first_invoice_4934(member), (15.0, 6))

    def test_4934_half_a_year_is_refused_when_the_type_is_billed_yearly(self):
        mtype = self._type_with_csv_templates_4934("Annual")
        member = self.create_test_member(procurios_id="493421").name
        doc = self._run_import(
            [f"493421,Test H,Lid,half jaar,{frappe.utils.today()},,,15,493421"], {"Lid": mtype.name}
        )
        self._assert_not_imported_4934(doc, member, "Semi-Annual", "Annual")
        self.assertEqual(self._live_schedules_4934(member), [])

    def test_4934_a_template_of_another_type_does_not_change_the_period(self):
        """The CSV template is of another type, so the type's own yearly template would be used."""
        mtype = self._type_with_csv_templates_4934("Annual", csv_templates_of=self.monthly_type)
        member = self.create_test_member(procurios_id="493422").name
        doc = self._run_import(
            [f"493422,Test O,Lid,1 Maand,{frappe.utils.today()},,,2.5,493422"], {"Lid": mtype.name}
        )
        self._assert_not_imported_4934(doc, member, "Monthly", "Annual")
        self.assertEqual(self._live_schedules_4934(member), [])

    def test_4934_an_unreadable_period_fails_its_own_row_only(self):
        mtype = self._type_with_csv_templates_4934()
        bad = ["2 maanden", "2 jaar", "onbekend", ""]
        members = [self.create_test_member(procurios_id=f"49343{i}").name for i in range(len(bad) + 1)]
        rows = [f"49343{i},Test {i},Lid,{t},{frappe.utils.today()},,,5,49343{i}" for i, t in enumerate(bad)]
        good = len(bad)
        rows.append(f"49343{good},Good,Lid,1 Maand,{frappe.utils.today()},,,5,49343{good}")
        doc = self._run_import(rows, {"Lid": mtype.name})

        self.assertEqual(doc.memberships_created, 1, doc.error_log)
        self.assertIn(f"error: {len(bad)}", doc.skipped_summary)
        for text in bad[:-1]:
            self.assertIn(f"'{text}'", doc.error_log)
        self.assertIn("Row 5: column 'Looptijd' (payment period) is empty", doc.error_log)
        for member in members[:-1]:
            self.assertFalse(frappe.db.exists("Membership", {"member": member}))
            self.assertEqual(self._live_schedules_4934(member), [])
        self.assertEqual(self._first_invoice_4934(members[-1]), (5.0, 1))

    def test_4934_a_historical_row_needs_no_period(self):
        """A cancelled membership is never billed, so its period is not a reason to lose the history."""
        member = self.create_test_member(procurios_id="493440").name
        doc = self._run_import(
            ["493440,Test C,Jaarlid,2 jaar,2018-01-01,2020-06-01,,20,493440"],
            {"Jaarlid": self.annual_type.name},
        )
        self.assertEqual(doc.memberships_created, 1, doc.error_log)
        self.assertEqual(self._live_schedules_4934(member), [])

    def _member_with_an_old_schedule_4934(self, mtype, procurios_id):
        """A member whose membership expired, with a schedule of 2.50 a month that is still live."""
        member = self.create_test_member(procurios_id=procurios_id).name
        doc = self._run_import(
            [f"{procurios_id},Test S,Lid,1 Maand,2022-11-27,,,2.5,{procurios_id}-old"], {"Lid": mtype.name}
        )
        self.assertEqual(doc.memberships_created, 1, doc.error_log)
        frappe.db.set_value("Membership", {"member": member}, "status", "Expired")
        return member

    def test_4934_a_schedule_the_member_already_has_follows_the_file(self):
        mtype = self._type_with_csv_templates_4934()
        member = self._member_with_an_old_schedule_4934(mtype, "493450")
        doc = self._run_import(
            [f"493450,Test S,Lid,12 maanden,{frappe.utils.today()},,,30,493450-new"], {"Lid": mtype.name}
        )
        self.assertEqual(doc.memberships_created, 1, doc.error_log)
        (schedule,) = self._live_schedules_4934(member)
        self.assertEqual((schedule.billing_frequency, schedule.dues_rate), ("Annual", 30.0))

    def test_4934_a_schedule_that_keeps_another_amount_fails_the_row(self):
        mtype = self._type_with_csv_templates_4934()
        member = self._member_with_an_old_schedule_4934(mtype, "493451")
        doc = self._run_import(
            [f"493451,Test S,Lid,1 Maand,{frappe.utils.today()},,,2.51,493451-new"], {"Lid": mtype.name}
        )
        self._assert_not_imported_4934(doc, member, "2.51 (Monthly)", "2.50 (Monthly)", "already has")
        (schedule,) = self._live_schedules_4934(member)
        self.assertEqual((schedule.billing_frequency, schedule.dues_rate), ("Monthly", 2.5))

    def test_4934_a_member_who_would_never_be_invoiced_fails_the_row(self):
        """The only schedule was cancelled by hand: it is not made active again and no other one is made."""
        mtype = self._type_with_csv_templates_4934()
        member = self._member_with_an_old_schedule_4934(mtype, "493452")
        frappe.db.set_value("Membership Dues Schedule", {"member": member}, "status", "Cancelled")
        doc = self._run_import(
            [f"493452,Test S,Lid,1 Maand,{frappe.utils.today()},,,2.5,493452-new"], {"Lid": mtype.name}
        )
        self._assert_not_imported_4934(doc, member, "would never be invoiced")

    def test_4934_a_free_membership_in_the_file_is_not_billed_the_standard_amount(self):
        mtype = self._type_with_csv_templates_4934()
        member = self.create_test_member(procurios_id="493460").name
        doc = self._run_import(
            [f"493460,Test F,Lid,1 Maand,{frappe.utils.today()},,,0,493460"], {"Lid": mtype.name}
        )
        self._assert_not_imported_4934(doc, member, "0.00 (Monthly)", "2.50 (Monthly)")

    def test_4934_an_amount_that_cannot_be_read_is_not_billed_as_the_standard_amount(self):
        mtype = self._type_with_csv_templates_4934()
        amounts = ["1.234", "2,50 per maand", "-2,50", "", "€ 7,50"]  # only the last one can be read
        members = [self.create_test_member(procurios_id=f"49347{i}").name for i in range(len(amounts))]
        rows = [
            f'49347{i},Test {i},Lid,1 Maand,{frappe.utils.today()},,,"{amount}",49347{i}'
            for i, amount in enumerate(amounts)
        ]
        doc = self._run_import(rows, {"Lid": mtype.name})

        self.assertEqual(doc.memberships_created, 1, doc.error_log)
        self.assertIn("error: 4", doc.skipped_summary)
        for text in ("Row 2: amount '1.234'", "Row 3: amount '2,50 per maand'", "Row 4: amount '-2,50'"):
            self.assertIn(text, doc.error_log)
        self.assertIn("Row 5: the file has no amount", doc.error_log)
        for member in members[:-1]:
            self.assertFalse(frappe.db.exists("Membership", {"member": member}))
            self.assertEqual(self._live_schedules_4934(member), [])
        self.assertEqual(self._first_invoice_4934(members[-1]), (7.5, 1))

    def test_4934_refused_rows_are_shown_after_the_check_of_the_file(self):
        url = self._make_csv_file(
            [f"49348{i},Test,Lid,{t},2022-11-27,,,5,49348{i}" for i, t in enumerate(("1 Maand", "2 jaar"))]
        )
        doc = self._make_import_doc(url)
        self._created_imports.append(doc.name)
        doc._validate_and_preview_csv()
        doc.reload()
        self.assertEqual(doc.import_status, "Ready for Import")
        self.assertIn("'2 jaar'", doc.error_log)
        self.assertIn(f"'{doc.import_status}'", doc.meta.get_field("error_section").depends_on)

    def _import_again_4934(self, procurios_id, mtype):
        """The row "1 Maand, 2.50" for a member of _member_with_an_old_schedule_4934."""
        return self._run_import(
            [f"{procurios_id},Test S,Lid,1 Maand,{frappe.utils.today()},,,2.5,{procurios_id}-new"],
            {"Lid": mtype.name},
        )

    def _correct_by_hand_4934(self, member, schedule_name, mtype):
        """Do what the message of a refused row advises."""
        membership = frappe.get_doc(
            {
                "doctype": "Membership",
                "member": member,
                "membership_type": mtype.name,
                "start_date": frappe.utils.today(),
            }
        ).insert()
        membership.submit()
        # Before the membership type: cancelling it saves the schedule, which needs the type.
        self.factory.track_document("Membership", membership.name, priority=5)
        stored = frappe.get_doc("Membership Dues Schedule", schedule_name)
        stored.update({"status": "Active", "membership_type": mtype.name})
        stored.save()

    def test_4934_a_schedule_that_makes_no_invoices_fails_the_row(self):
        mtype = self._type_with_csv_templates_4934()
        for i, status in enumerate(("Paused", "Suspended")):
            with self.subTest(status=status):
                member = self._member_with_an_old_schedule_4934(mtype, f"49349{i}")
                (schedule,) = self._live_schedules_4934(member)
                frappe.db.set_value("Membership Dues Schedule", schedule.name, "status", status)
                doc = self._import_again_4934(f"49349{i}", mtype)
                self._assert_not_imported_4934(
                    doc, member, _logged_4934(schedule.name), f"status {status}", "correct that schedule"
                )

                self._correct_by_hand_4934(member, schedule.name, mtype)
                self.assertEqual(self._first_invoice_4934(member), (2.5, 1))

    def test_4934_a_schedule_of_another_type_fails_the_row(self):
        old_type = self._type_with_csv_templates_4934()
        member = self._member_with_an_old_schedule_4934(old_type, "493495")
        (schedule,) = self._live_schedules_4934(member)
        new_type = self._type_with_csv_templates_4934("Monthly")
        doc = self._import_again_4934("493495", new_type)
        self._assert_not_imported_4934(doc, member, _logged_4934(schedule.name), "for type Proc4934 Monthly")

        self._correct_by_hand_4934(member, schedule.name, new_type)
        self.assertEqual(self._first_invoice_4934(member), (2.5, 1))

    def test_4934_another_reason_for_no_invoices_is_named(self):
        mtype = self._type_with_csv_templates_4934()
        member = self._member_with_an_old_schedule_4934(mtype, "493496")
        (schedule,) = self._live_schedules_4934(member)
        frappe.db.set_value("Membership Dues Schedule", schedule.name, "auto_generate", 0)
        doc = self._import_again_4934("493496", mtype)
        self._assert_not_imported_4934(doc, member, _logged_4934(schedule.name), "Auto generation is disabled")

    def _member_without_customer_4934(self, procurios_id):
        """A member without an e-mail address gets no customer when the member is made."""
        # Not with the factory: it refuses a member without an e-mail address.
        member = frappe.get_doc(
            {
                "doctype": "Member",
                "first_name": "TEST",
                "last_name": f"NoEmail{procurios_id}",
                "birth_date": "1980-01-01",
                "procurios_id": procurios_id,
            }
        )
        member = member.insert().name
        self.assertEqual(self._customers_4934(member), (None, []), "precondition: no customer")
        return member

    def _customers_4934(self, member):
        """(customer on the member, all customers that belong to the member)."""
        return (
            frappe.db.get_value("Member", member, "customer"),
            frappe.get_all("Customer", {"member": member}, pluck="name"),
        )

    def test_4934_a_member_without_a_customer_gets_one_and_is_invoiced(self):
        mtype = self._type_with_csv_templates_4934()
        member = self._member_without_customer_4934("493501")
        row = f"493501,Test C,Lid,1 Maand,{frappe.utils.today()},,,2.5,493501-"
        doc = self._run_import([row + "a", row + "b"], {"Lid": mtype.name})
        self.assertEqual(doc.memberships_created, 1, doc.error_log)
        customer, all_customers = self._customers_4934(member)
        self.assertEqual([customer], all_customers)
        self.assertEqual(self._first_invoice_4934(member), (2.5, 1))

        frappe.db.set_value("Membership", {"member": member}, "status", "Expired")
        doc = self._run_import([row + "c"], {"Lid": mtype.name})
        self.assertEqual(doc.memberships_created, 1, doc.error_log)
        self.assertEqual(self._customers_4934(member), (customer, all_customers))
        # Before the membership type: cancelling one saves the schedule, which needs the type.
        for name in frappe.get_all("Membership", {"member": member}, pluck="name"):
            self.factory.track_document("Membership", name, priority=5)

    def test_4934_a_customer_that_the_member_does_not_name_is_used_again(self):
        mtype = self._type_with_csv_templates_4934()
        member = self.create_test_member(procurios_id="493502")
        frappe.db.set_value("Member", member.name, "customer", None)
        doc = self._import_again_4934("493502", mtype)
        self.assertEqual(doc.memberships_created, 1, doc.error_log)
        self.assertEqual(self._customers_4934(member.name), (member.customer, [member.customer]))

    def test_4934_a_failed_row_leaves_no_customer(self):
        mtype = self._type_with_csv_templates_4934()
        member = self._member_without_customer_4934("493503")
        frappe.db.set_value("Member", member, "dues_rate", 31)
        doc = self._import_again_4934("493503", mtype)
        self._assert_not_imported_4934(doc, member, "31.00 (Monthly)")
        self.assertEqual(self._customers_4934(member), (None, []))

    def test_4934_an_ended_membership_needs_no_customer(self):
        mtype = self._type_with_csv_templates_4934()
        member = self._member_without_customer_4934("493504")
        doc = self._run_import(
            ["493504,Test C,Lid,1 Maand,2020-01-01,2022-05-01,2022-05-01,2.5,493504"], {"Lid": mtype.name}
        )
        self.assertEqual(doc.memberships_created, 1, doc.error_log)
        self.assertEqual(self._customers_4934(member), (None, []))

    def test_4934_a_customer_that_cannot_be_made_fails_the_row_with_the_reason(self):
        mtype = self._type_with_csv_templates_4934()
        member = self._member_without_customer_4934("493505")
        break_customer_group(self)
        doc = self._import_again_4934("493505", mtype)
        self._assert_not_imported_4934(doc, member, "Row 2", BROKEN_CUSTOMER_GROUP)
        self.assertEqual(self._customers_4934(member), (None, []))

    def test_4934_a_deadlock_while_making_the_customer_is_not_a_row_error(self):
        mtype = self._type_with_csv_templates_4934()
        member = self._member_without_customer_4934("493506")
        doc = self._make_import_doc(self._make_csv_file(["x"]))
        self._created_imports.append(doc.name)
        row = ProcuriosMembershipRow(
            row_number=2,
            debiteur_id="493506",
            debiteur_naam="Test C",
            procurios_type="Lid",
            payment_period="Maandelijks",
            start_date=frappe.utils.today(),
            dues_rate=2.5,
            procurios_membership_id="493506",
            status="Active",
            cancellation_date=None,
        )
        caches = doc._build_caches()
        caches.type_mapping = {"Lid": mtype.name}
        for error in (deadlock(), lock_wait_timeout()):
            with self.subTest(type(error).__name__), patch.object(
                application_payments, "resolve_non_group_customer_group", side_effect=error
            ):  # Mock justified: a real 1213 needs a second connection
                errors = []
                with self.assertRaises(type(error)):
                    doc._process_single_member(row, errors, caches, {"error": 0})
                self.assertEqual(errors, [])

    def test_4934_a_schedule_in_test_mode_fails_the_row(self):
        """The invoice run leaves such a schedule out."""
        mtype = self._type_with_csv_templates_4934()
        member = self._member_with_an_old_schedule_4934(mtype, "493507")
        (schedule,) = self._live_schedules_4934(member)
        frappe.db.set_value("Membership Dues Schedule", schedule.name, "test_mode", 1)
        doc = self._import_again_4934("493507", mtype)
        self._assert_not_imported_4934(doc, member, _logged_4934(schedule.name), "it is in test mode")

    def test_4934_a_period_that_is_already_invoiced_does_not_stop_the_import(self):
        """That schedule makes its next invoice later, so the member is billed as the file says."""
        mtype = self._type_with_csv_templates_4934()
        member = self._member_with_an_old_schedule_4934(mtype, "493497")
        with patch.object(
            EligibilityChecker,
            "check_for_duplicates",
            return_value=EligibilityResult(False, "Duplicate coverage prevented", "duplicate"),
        ):  # Mock justified: which period is next depends on today; the reaction to this answer is tested
            doc = self._import_again_4934("493497", mtype)
        self.assertEqual(doc.memberships_created, 1, doc.error_log)

    def test_4934_an_amount_on_the_member_is_named_as_the_cause(self):
        """There is no dues schedule yet, so the message may not send staff to one."""
        mtype = self._type_with_csv_templates_4934()
        member = self.create_test_member(procurios_id="493498").name
        frappe.db.set_value("Member", member, "dues_rate", 31)
        doc = self._import_again_4934("493498", mtype)
        self._assert_not_imported_4934(doc, member, "2.50 (Monthly)", "31.00 (Monthly)", "member record")
        self.assertNotIn("already has", doc.error_log)
        self.assertNotIn("Verenigingen Settings", doc.error_log)

    def test_4934_a_free_membership_is_imported_for_a_free_type(self):
        mtype = self._type_with_csv_templates_4934()
        frappe.db.set_value("Membership Type", mtype.name, "minimum_amount", 0)
        for template in frappe.get_all(
            "Membership Dues Schedule", {"membership_type": mtype.name, "is_template": 1}, pluck="name"
        ):
            frappe.db.set_value(
                "Membership Dues Schedule",
                template,
                {"minimum_amount": 0, "dues_rate": 0, "suggested_amount": 0},
            )
        member = self.create_test_member(procurios_id="493499").name
        doc = self._run_import(
            [f"493499,Test F,Lid,1 Maand,{frappe.utils.today()},,,0,493499"], {"Lid": mtype.name}
        )
        self.assertEqual(doc.memberships_created, 1, doc.error_log)
        (schedule,) = self._live_schedules_4934(member)
        self.assertEqual((schedule.billing_frequency, schedule.dues_rate), ("Monthly", 0))

    def test_4934_old_errors_disappear_when_the_corrected_file_is_checked(self):
        mtype = self._type_with_csv_templates_4934()
        self.create_test_member(procurios_id="493500")
        row = "493500,Test,Lid,{},2022-11-27,,,2.5,493500"
        doc = self._make_import_doc(self._make_csv_file([row.format("2 jaar")]))
        self._created_imports.append(doc.name)
        doc._validate_and_preview_csv()
        doc.reload()
        self.assertEqual(doc.import_status, "Failed")
        self.assertIn("'2 jaar'", doc.error_log)

        doc.csv_file = self._make_csv_file([row.format("1 Maand")])
        doc.save()
        doc._validate_and_preview_csv()
        doc.reload()
        self.assertEqual((doc.import_status, doc.error_log or ""), ("Ready for Import", ""))

        # The import itself does not leave an older text either.
        doc.membership_type_mapping[0].membership_type = mtype.name
        doc.save()
        _submit_import_doc_without_worker_2491(doc)
        doc.db_set("error_log", "a text from before the import")
        process_import_background(doc.name, test_mode=False)
        doc.reload()
        self.assertEqual((doc.memberships_created, doc.error_log or ""), (1, ""))

    def test_4934_more_errors_than_are_shown_are_counted(self):
        rows = [f"4935{i},Test,Lid,2 jaar,2022-11-27,,,2.5,4935{i}" for i in range(60)]
        doc = self._make_import_doc(self._make_csv_file(rows))
        self._created_imports.append(doc.name)
        doc._validate_and_preview_csv()
        doc.reload()
        self.assertTrue(doc.error_log.startswith("60 errors, the first 50 are shown:\nRow 2: "), doc.error_log[:90])

    def test_4934_a_decimal_comma_without_quotes_is_refused(self):
        """In a comma-separated file 2,50 is two cells: the amount would be 2 and the Id 50."""
        mtype = self._type_with_csv_templates_4934()
        member = self.create_test_member(procurios_id="493510").name
        doc = self._run_import(
            [
                f"493510,Test K,Lid,1 Maand,{frappe.utils.today()},,,2,50,493510",
                f"493511,Vries, de,Lid,1 Maand,{frappe.utils.today()},,,5,493511",
            ],
            {"Lid": mtype.name},
        )
        self.assertEqual((doc.import_status, doc.memberships_created), ("Failed", 0))
        self.assertIn("Row 2: more cells than the header", doc.error_log)
        self.assertIn("Row 3: more cells than the header", doc.error_log)
        self.assertEqual(doc.membership_type_mapping, [], "a shifted cell is not a membership type")
        self.assertFalse(frappe.db.exists("Membership", {"member": member}))
