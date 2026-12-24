"""The SEPA mandate checks report what is really the case (#4858).

The daily job found the members who pay by SEPA without a mandate, called them "critical", and then said
"All clear". The Fix button reported success for work it cannot do or that failed. And the sweep that creates
missing mandates linked each new mandate twice.
"""

import time
from unittest.mock import patch

import frappe
from frappe.utils import escape_html, get_url_to_form

from verenigingen.setup.notification_registry_setup import ensure_notification_registry_rows
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin
from verenigingen.verenigingen.doctype.member.mixins import sepa_mixin
from verenigingen.verenigingen_payments.api import sepa_mandate_management as mgmt
from verenigingen.verenigingen_payments.page.sepa_mandate_diagnostics import (
    sepa_mandate_diagnostics as diagnostics,
)
from verenigingen.verenigingen_payments.page.sepa_mandate_diagnostics.sepa_mandate_diagnostics import (
    bulk_fix_mandate_issues,
    fix_member_mandate_issues,
    get_mandate_issues,
)

DUES_IBAN = "NL91ABNA0417164300"
OTHER_IBAN = "NL39RABO0300065264"


class _MandateChecks4858(EnhancedTestCase):
    def _payer(self, last_name=None, rate=25.0, **schedule):
        """A member who pays the dues by SEPA and has no mandate."""
        member = self.create_test_member(
            first_name="NoMandate", last_name=last_name or f"T{frappe.generate_hash(length=8)}"
        )
        frappe.db.set_value(
            "Member",
            member.name,
            {
                "payment_method": "SEPA Direct Debit",
                "iban": DUES_IBAN,
                "bank_account_name": member.full_name,
            },
        )
        if rate is not None:
            self._dues(member.name, rate, **schedule)
        return frappe.get_doc("Member", member.name)

    def _dues(self, member, rate=25.0, **values):
        self.create_test_membership(member)
        schedule = self.get_active_schedule_for_member(member)
        # Written directly: a rate of 0 or a paused schedule is a state here, not the flow under test.
        frappe.db.set_value("Membership Dues Schedule", schedule.name, {"dues_rate": rate, **values})
        return schedule.name

    def _mandate(self, member, **values):
        values = {"iban": DUES_IBAN, "account_holder_name": member.full_name, **values}
        return self.create_test_sepa_mandate(member=member.name, **values)

    def _listed(self, member, category="sepa_selected_no_mandate"):
        rows = get_mandate_issues()["issues"][category]["members"]
        return member.name in {row["member_id"] for row in rows}


class TestTheDailyCheckTellsStaff4858(_MandateChecks4858):
    def setUp(self):
        super().setUp()
        ensure_notification_registry_rows()
        self.staff = (
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": f"mandate.alert.{frappe.generate_hash(length=8).lower()}@example.org",
                    "first_name": "MandateAlert",
                    "send_welcome_email": 0,
                    "enabled": 1,
                    "roles": [{"role": "Verenigingen Administrator"}],
                }
            )
            .insert()
            .name
        )
        self._forget()
        self.addCleanup(self._forget)

    def _forget(self):
        """A first day: the job does not remember any report."""
        frappe.cache.delete(frappe.cache.make_key(mgmt.REPORTED_ISSUES_KEY))

    def _run(self, day=0):
        """Run the job, as if ``day`` days from now."""
        with patch.object(time, "time", return_value=time.time() + day * 24 * 3600):
            result = mgmt.periodic_sepa_mandate_child_table_sync()
        self.assertTrue(result["success"], result)
        return result["results"]

    def _two_mandates(self, member):
        """Two mandates that both collect the dues."""
        first = self._mandate(member)
        second = self._mandate(member, iban=OTHER_IBAN, status="Draft")
        frappe.db.set_value("SEPA Mandate", second.name, {"status": "Active", "is_active": 1})
        return first, second

    def _messages(self):
        return frappe.get_all(
            "Notification Log",
            filters={"for_user": self.staff, "subject": ["like", "%SEPA mandate%"]},
            fields=["subject", "email_content"],
            order_by="creation asc",
        )

    def test_a_member_without_a_mandate_is_not_all_clear(self):
        member = self._payer()
        results = self._run()
        self.assertGreaterEqual(results["critical_issues"], 1)
        self.assertTrue(results["alert_sent"], results)
        self.assertNotIn("All clear", results["message"])
        (message,) = self._messages()
        self.assertIn(member.full_name, message.email_content)
        self.assertIn(get_url_to_form("Member", member.name), message.email_content)
        self.assertIn("/app/sepa_mandate_diagnostics", message.email_content)

    def test_no_iban_is_in_the_message(self):
        self._payer()
        member = self._payer()
        self._mandate(member, iban=OTHER_IBAN)
        self.assertTrue(self._listed(member, "mandate_member_data_mismatch"), "fixture")
        self._run()
        (message,) = self._messages()
        self.assertIn(member.name, message.email_content)
        text = message.email_content.replace(" ", "")  # stored as NL91ABNA... or as NL91 ABNA ...
        for iban in (DUES_IBAN, OTHER_IBAN):
            self.assertNotIn(iban, text)

    def test_many_members_give_one_message_with_a_count_and_a_short_list(self):
        for _i in range(mgmt.LISTED_IN_ALERT + 3):
            self._payer()
        total = self._run()["critical_issues"]
        (message,) = self._messages()
        self.assertIn(str(total), message.subject)
        self.assertEqual(message.email_content.count(get_url_to_form("Member", "x")[:-1]), mgmt.LISTED_IN_ALERT)
        self.assertIn(f"and {total - mgmt.LISTED_IN_ALERT} more", message.email_content)

    def test_the_same_list_is_not_sent_again_the_next_day(self):
        self._payer()
        self._run()
        results = self._run()
        self.assertEqual(len(self._messages()), 1)
        self.assertFalse(results["alert_sent"])
        self.assertNotIn("All clear", results["message"])

    def test_the_list_comes_back_after_a_week(self):
        self._payer()
        self._run()
        self.assertFalse(self._run(day=6.9)["alert_sent"])
        self.assertTrue(self._run(day=7)["alert_sent"])
        self.assertFalse(self._run(day=13)["alert_sent"], "a new week starts with the second message")
        _first, second = self._messages()
        self.assertNotIn("New:", second.email_content)

    def test_a_solved_problem_does_not_move_the_week(self):
        first, _second = self._payer(), self._payer()
        self._run()
        self._mandate(first)
        self.assertFalse(self._run(day=5)["alert_sent"])
        self.assertTrue(self._run(day=7)["alert_sent"])

    def test_a_second_mandate_with_the_same_problem_is_new(self):
        member = self._payer()
        frappe.db.set_value("Member", member.name, "bank_account_name", "Somebody Else")
        self._mandate(member)
        self._run()
        self._mandate(member, used_for_memberships=0, used_for_donations=1, iban=OTHER_IBAN)
        rows = get_mandate_issues()["issues"]["mandate_member_data_mismatch"]["members"]
        self.assertEqual(len([row for row in rows if row["member_id"] == member.name]), 2, "fixture")
        self.assertTrue(self._run()["alert_sent"])
        self.assertFalse(self._run()["alert_sent"])

    def test_another_difference_in_the_same_mandate_is_new_and_half_a_repair_is_not(self):
        member = self._payer()
        self._mandate(member, iban=OTHER_IBAN)
        self._run()
        frappe.db.set_value("Member", member.name, "bank_account_name", "Somebody Else")
        self.assertTrue(self._run()["alert_sent"])
        frappe.db.set_value("Member", member.name, "bank_account_name", member.full_name)
        self.assertFalse(self._run()["alert_sent"])

    def test_another_kind_of_problem_with_the_same_mandates_is_new(self):
        member = self._payer()
        self._two_mandates(member)
        frappe.db.delete("Member SEPA Mandate Link", {"parent": member.name})
        self._run()
        frappe.get_doc("Member", member.name).refresh_sepa_mandates_table()
        self.assertFalse(self._listed(member, "missing_child_table_entries"), "fixture")
        self.assertTrue(self._listed(member, "multiple_current_mandates"), "fixture")
        self.assertTrue(self._run()["alert_sent"])

    def test_new_problems_come_first_and_are_marked(self):
        old = [self._payer() for _i in range(mgmt.LISTED_IN_ALERT + 1)]
        self._run()
        # The list has the order of the member names: this one would be last.
        new = [self._payer() for _i in range(2)]
        self._run()
        first, second = self._messages()
        self.assertNotIn("New:", first.email_content)
        lines = second.email_content.split("<li>")[1:]
        for line in lines[:2]:
            self.assertIn("New:", line)
            self.assertTrue(any(member.name in line for member in new), line)
        self.assertEqual(second.email_content.count("New:"), 2)
        self.assertTrue(any(member.name in lines[2] for member in old), lines[2])

    def test_new_problems_that_are_not_named_are_counted(self):
        self._payer()
        self._run()
        for _i in range(mgmt.LISTED_IN_ALERT + 2):
            self._payer()
        self._run()
        self.assertIn("and 3 more (2 new)", self._messages()[1].email_content)

    def test_a_repeated_message_is_one_staff_alert_event(self):
        def events():
            return frappe.get_all(
                "Staff Alert Event",
                filters={"notification_key": "sepa_monitoring_alert"},
                fields=["name", "attempts", "outcome", "action_status"],
            )

        before = {event.name for event in events()}
        self._payer()
        self._run()
        self._payer()
        self._run()
        (event,) = [event for event in events() if event.name not in before]
        self.addCleanup(frappe.db.delete, "Staff Alert Event", {"name": event.name})
        self.assertEqual((event.attempts, event.outcome, event.action_status), (2, "Delivered", "Open"))

    def test_the_bell_opens_the_message_itself(self):
        self._payer()
        self._run()
        log = frappe.get_last_doc("Notification Log", {"for_user": self.staff})
        # The bell opens document_type + document_name, or its own name when there is no document_name
        self.assertEqual((log.document_type, log.document_name), ("Notification Log", None))

    def test_the_job_looks_at_all_members(self):
        """The page can be limited to some members; the job never is."""
        self._payer()
        with patch.object(diagnostics, "_mandate_diagnostics_member_scope_sql", return_value="AND 1=0"):
            self.assertEqual(get_mandate_issues()["summary"]["total_issues"], 0, "fixture")
            self.assertGreaterEqual(self._run()["critical_issues"], 1)

    def test_a_new_problem_is_sent_and_a_solved_one_is_not(self):
        first, second = self._payer(), self._payer()
        self._run()
        self._mandate(first)
        self.assertFalse(self._run()["alert_sent"])
        third = self._payer()
        self.assertTrue(self._run()["alert_sent"])
        _old, message = self._messages()
        for member, expected in ((first, False), (second, True), (third, True)):
            self.assertEqual(member.name in message.email_content, expected, member.name)

    def test_a_problem_that_comes_back_within_the_week_is_sent_again(self):
        member = self._payer()
        self._payer()
        self._run()
        mandate = self._mandate(member)
        self._run()
        frappe.db.set_value("SEPA Mandate", mandate.name, {"status": "Cancelled", "is_active": 0})
        self.assertTrue(self._run()["alert_sent"])

    def test_nothing_is_remembered_when_nobody_was_told(self):
        self.expectErrorLog("SEPA Mandate Sync")
        self._payer()
        with patch.object(mgmt, "notify_administrators", return_value={"success": False}):
            self.assertFalse(self._run()["alert_sent"])
        self.assertTrue(self._run()["alert_sent"])

    def test_the_other_serious_problems_are_in_the_same_message(self):
        member = self._payer()
        self._mandate(member)
        frappe.db.delete("Member SEPA Mandate Link", {"parent": member.name})
        self._payer()
        results = self._run()
        self.assertGreaterEqual(results["high_severity_issues"], 1)
        (message,) = self._messages()
        self.assertIn("SEPA Payment Method Without Mandate", message.email_content)
        self.assertIn("Missing Child Table Entries", message.email_content)

    def test_a_member_name_cannot_put_markup_in_the_message(self):
        member = self._payer()
        name = "<b onclick=alert(1)>x</b>"
        frappe.db.set_value("Member", member.name, "full_name", name)
        self._run()
        (message,) = self._messages()
        self.assertNotIn(name, message.email_content)
        self.assertIn(escape_html(name), message.email_content)

    def test_a_lock_error_ends_the_job(self):
        self._payer()
        for error in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            with self.subTest(error=error.__name__):
                with patch.object(mgmt, "notify_administrators", side_effect=error("injected")):
                    with self.assertRaises(error):
                        mgmt.periodic_sepa_mandate_child_table_sync()
        self.assertTrue(self._run()["alert_sent"], "the alert was lost with the transaction")


class TestTheDailyCheckIsForStaff4858(MemberOwnershipProbeMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        key = frappe.cache.make_key(mgmt.REPORTED_ISSUES_KEY)
        frappe.cache.delete(key)
        self.addCleanup(frappe.cache.delete, key)

    def test_a_board_member_is_refused(self):
        user, _member = self._board_member_linked_user("DailyCheckBoard")
        with self.set_user(user):
            with self.assertRaisesRegex(frappe.PermissionError, "not permitted to view SEPA mandate diagnostics"):
                mgmt.periodic_sepa_mandate_child_table_sync()

    def test_staff_can_run_it(self):
        with self.set_user(self._staff_user("DailyCheckStaff", role="Verenigingen Staff")):
            result = mgmt.periodic_sepa_mandate_child_table_sync()
        self.assertTrue(result["success"], result)

    def test_the_scheduler_can_run_it(self):
        method = "verenigingen.verenigingen_payments.api.sepa_mandate_management.periodic_sepa_mandate_child_table_sync"
        self.assertIn(method, frappe.get_hooks("scheduler_events")["daily"])
        with self.set_user("Administrator"):  # the user of scheduled jobs
            result = frappe.get_attr(method)()
        self.assertTrue(result["success"], result)


class TestWhoNeedsAMandate4858(_MandateChecks4858):
    """The list is for members whose dues cannot be collected."""

    def _with_status(self, status):
        member = self._payer()
        frappe.db.set_value("Member", member.name, "status", status)
        return member

    def test_a_member_with_dues_to_pay_is_listed(self):
        self.assertTrue(self._listed(self._payer()))

    def test_people_who_have_left_are_not_listed(self):
        for status in ("Quit", "Banned", "Deceased"):
            with self.subTest(status=status):
                self.assertFalse(self._listed(self._with_status(status)))

    def test_a_suspended_member_still_pays_and_is_listed(self):
        self.assertTrue(self._listed(self._with_status("Suspended")))

    def test_a_member_with_nothing_to_pay_is_not_listed(self):
        for label, dues in {
            "no dues": {"rate": None},
            "free": {"rate": 0},
            "stopped": {"status": "Cancelled"},
            "paused": {"status": "Paused"},
            "no invoices": {"auto_generate": 0},
            "template": {"is_template": 1},
        }.items():
            with self.subTest(label):
                self.assertFalse(self._listed(self._payer(**dues)))

    def _submitted_invoice_row(self, member, schedule, outstanding, docstatus=1):
        """Only the fields the check reads."""
        invoice = frappe.new_doc("Sales Invoice")
        invoice.update(
            {
                "name": f"TEST-4858-{frappe.generate_hash(length=8)}",
                "member": member.name,
                "membership_dues_schedule_display": schedule,
                "docstatus": docstatus,
                "outstanding_amount": outstanding,
            }
        )
        invoice.db_insert()

    def test_an_open_dues_invoice_is_something_to_pay(self):
        for outstanding, docstatus, listed in ((25, 1, True), (0, 1, False), (25, 0, False), (25, 2, False)):
            with self.subTest(outstanding=outstanding, docstatus=docstatus):
                member = self._payer(rate=None)
                schedule = self._dues(member.name, status="Paused")
                self._submitted_invoice_row(member, schedule, outstanding, docstatus)
                self.assertEqual(self._listed(member), listed)

    def test_an_open_invoice_for_something_else_does_not_count(self):
        member = self._payer(rate=None)
        self._submitted_invoice_row(member, None, 25)
        self.assertFalse(self._listed(member))


class TestFixReportsWhatItDid4858(_MandateChecks4858):
    def test_a_failed_refresh_is_not_a_success(self):
        member = self._payer()
        failed = {"success": False, "error": "it broke"}
        with patch.object(sepa_mixin.SEPAMandateMixin, "refresh_sepa_mandates_table", return_value=failed):
            result = fix_member_mandate_issues(member.name)
            bulk = bulk_fix_mandate_issues(member_ids=[member.name])
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "it broke")
        self.assertEqual((bulk["success"], bulk["failed"]), (0, 1))

    def test_two_real_mandates_for_the_dues_are_not_reported_as_fixed(self):
        member = self._payer()
        self._mandate(member)
        second = self._mandate(member, iban=OTHER_IBAN, status="Draft")
        frappe.db.set_value("SEPA Mandate", second.name, {"status": "Active", "is_active": 1})
        result = fix_member_mandate_issues(member.name)
        self.assertFalse(result["success"])
        self.assertIn("Multiple Current Mandates", result["error"])

    def _spoiled(self, category):
        """A member with one problem that Fix can repair."""
        member = self._payer()
        self._mandate(member)
        link = {"parent": member.name}
        if category == "missing_child_table_entries":
            frappe.db.delete("Member SEPA Mandate Link", link)
        elif category == "orphaned_child_table_entries":
            frappe.db.set_value("Member SEPA Mandate Link", link, "sepa_mandate", "gone-4858")
        else:
            frappe.db.set_value("Member SEPA Mandate Link", link, "status", "Draft")
        self.assertTrue(self._listed(member, category), "fixture")
        return member

    REPAIRABLE = {
        "missing_child_table_entries": "Missing Child Table Entries",
        "orphaned_child_table_entries": "Orphaned Child Table Entries",
        "outdated_child_table_data": "Outdated Child Table Data",
    }

    def test_the_problems_it_can_repair_are_repaired(self):
        for category in self.REPAIRABLE:
            with self.subTest(category):
                member = self._spoiled(category)
                self.assertTrue(fix_member_mandate_issues(member.name)["success"])
                self.assertFalse(self._listed(member, category))

    def test_a_repair_that_changed_nothing_is_not_a_success(self):
        for category, title in self.REPAIRABLE.items():
            with self.subTest(category):
                member = self._spoiled(category)
                with patch.object(
                    sepa_mixin.SEPAMandateMixin, "refresh_sepa_mandates_table", return_value={"success": True}
                ):
                    result = fix_member_mandate_issues(member.name)
                self.assertFalse(result["success"])
                self.assertIn(title, result["error"])

    def test_the_problem_of_another_member_does_not_make_it_fail(self):
        self._spoiled("missing_child_table_entries")
        member = self._spoiled("outdated_child_table_data")
        self.assertTrue(fix_member_mandate_issues(member.name)["success"])

    def test_a_missing_mandate_does_not_make_another_repair_fail(self):
        member = self._payer()
        self._mandate(member, used_for_memberships=0, used_for_donations=1)
        frappe.db.delete("Member SEPA Mandate Link", {"parent": member.name})
        self.assertTrue(fix_member_mandate_issues(member.name)["success"])


class TestOneLinkPerMandate4858(_MandateChecks4858):
    def _links(self, member):
        return frappe.get_all(
            "Member SEPA Mandate Link",
            filters={"parent": member.name, "parenttype": "Member"},
            fields=["sepa_mandate", "mandate_reference", "status", "is_current"],
        )

    def _create(self, member):
        results = mgmt.create_missing_sepa_mandates(dry_run=False, member_name=member.name)["results"]
        self.assertEqual((results["created"], results["errors"]), (1, []))
        return frappe.get_doc("SEPA Mandate", {"member": member.name})

    def test_a_new_mandate_is_linked_once(self):
        member = self._payer()
        mandate = self._create(member)
        (link,) = self._links(member)
        self.assertEqual(
            (link.sepa_mandate, link.mandate_reference, link.status, link.is_current),
            (mandate.name, mandate.mandate_id, "Active", 1),
        )
        self.assertFalse(self._listed(member, "multiple_current_mandates"))

    def test_it_is_still_linked_when_the_mandate_did_not_link_itself(self):
        member = self._payer()
        with patch(
            "verenigingen.verenigingen_payments.services.sepa_mandate_member_integration_service."
            "sepa_mandate_member_integration_service.update_member_mandate_relationship",
            return_value={"success": True, "errors": []},
        ):
            mandate = self._create(member)
        self.assertEqual([link.sepa_mandate for link in self._links(member)], [mandate.name])

    def test_an_older_double_line_is_removed_by_fix(self):
        member = self._payer()
        mandate = self._create(member)
        member.reload()
        member.append("sepa_mandates", {"sepa_mandate": mandate.name, "sepa_mandate_doctype": "SEPA Mandate"})
        member.save()
        self.assertEqual(len(self._links(member)), 2, "fixture")
        self.assertTrue(fix_member_mandate_issues(member.name)["success"])
        self.assertEqual(len(self._links(member)), 1)
