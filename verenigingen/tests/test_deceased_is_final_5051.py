"""#5051: somebody who left can be recorded as deceased, and Deceased is final.

Members leave and die through the REAL routes: request -> approve -> execute, the MijnRood sync, and the
CSV import's own member update. Declared shortcuts on rows: the first-year commitment is ended, and the
first leaving is dated a month back (a request cannot be executed in the past).

Run:
    bench --site test_site_6 run-tests --app verenigingen --module verenigingen.tests.test_deceased_is_final_5051
"""

import json
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from verenigingen.services.communication.email_service import get_email_service
from verenigingen.services.csv_import.member_import_service import get_member_import_service
from verenigingen.services.member.lifecycle.member_status_notification_service import (
    send_status_change_notification_job,
)
from verenigingen.email.email_group_sync import sync_email_groups_manually
from verenigingen.tests import test_terminated_members_4648 as base_4648
from verenigingen.verenigingen_payments.utils.sepa_notifications import SEPAMandateNotificationManager

REQUEST = "Membership Termination Request"


class LeavingBase5051(base_4648.TerminatedMembersBase4648):
    """Members with one open dues invoice who leave through the real flow, the invoice box not ticked."""

    def a_year_later_5051(self, who):
        """A member may only leave by choice after a year."""
        for name in frappe.get_all("Membership", filters={"member": who.member}, pluck="name"):
            frappe.db.set_value("Membership", name, "commitment_end_date", add_days(today(), -1))

    def leave_5051(self, who, termination_type="Voluntary", reaches="Quit", disciplinary=False):
        self.a_year_later_5051(who)
        with patch.dict(base_4648.TERMINATIONS_4648, {reaches: (termination_type, disciplinary)}):
            request = self.terminate_4648(who, reaches, cancel_outstanding_invoices=0)
        self.assertEqual(
            self.invoice_state_4648(who.invoice).docstatus, 1, "precondition: the invoice stays open"
        )
        self.mark(who.email)  # the termination's own mail
        return request

    def left_member_5051(self, prefix, termination_type="Voluntary", **kwargs):
        who = self.member_with_dues_invoice_4648(prefix)
        self.leave_5051(who, termination_type, **kwargs)
        return who

    def left_last_month_5051(self, prefix, **kwargs):
        who = self.left_member_5051(prefix, **kwargs)
        who.left_on = add_days(today(), -30)
        frappe.db.set_value(
            REQUEST, {"member": who.member},
            {"termination_date": who.left_on, "execution_date": f"{who.left_on} 12:00:00"},
        )
        frappe.db.set_value(
            "Member", who.member, {"member_end_date": who.left_on, "member_since": add_days(today(), -900)}
        )
        return who

    def approved_request_5051(self, who, termination_type, **values):
        request = frappe.get_doc(
            {
                "doctype": REQUEST,
                "member": who.member,
                "termination_type": termination_type,
                "termination_reason": "5051",
                "termination_date": today(),
                "cancel_outstanding_invoices": 0,
                **values,
            }
        ).insert()
        request.submit_for_approval()  # as the form does; for an ordinary type this is the approval
        request.reload()
        if request.status == "Pending":
            request.approve_request("approved", notes="5051")
            request.reload()
        self.assertEqual(request.status, "Approved")
        return request

    def execute_5051(self, request):
        with patch("frappe.db.begin"), patch("frappe.db.commit"):
            request.execute_termination()
        self.assertEqual(frappe.db.get_value(REQUEST, request.name, "status"), "Executed")
        return request

    def die_5051(self, who, **values):
        return self.execute_5051(self.approved_request_5051(who, "Deceased", **values))

    def assert_deceased_5051(self, who, left_on):
        for moment in ("at once", "after a later save"):
            row = frappe.db.get_value("Member", who.member, ["status", "member_end_date"], as_dict=True)
            self.assertEqual((row.status, str(row.member_end_date)), ("Deceased", str(left_on)), moment)
            frappe.get_doc("Member", who.member).save()


class TestRecordingADeath5051(LeavingBase5051):
    def test_staff_record_the_death_of_somebody_who_left(self):
        cases = {"Voluntary": ("Quit", False), "Expulsion": ("Banned", True)}
        for termination_type, (reaches, disciplinary) in cases.items():
            with self.subTest(termination_type):
                who = self.left_last_month_5051(
                    termination_type, termination_type=termination_type, reaches=reaches, disciplinary=disciplinary
                )
                self.die_5051(who)
                self.assert_deceased_5051(who, who.left_on)

    def test_nothing_but_a_death_can_be_requested_for_somebody_who_left(self):
        who = self.left_member_5051("Again")
        for termination_type in ("Voluntary", "Administrative"):
            with self.subTest(termination_type), self.assertRaises(frappe.ValidationError):
                self.approved_request_5051(who, termination_type)
        self.die_5051(who)
        with self.assertRaises(frappe.ValidationError):
            self.approved_request_5051(who, "Deceased")

    def test_the_sync_records_it(self):
        from verenigingen.mijnrood_sync.services.event_application.member_sync_service import (
            MijnRoodMemberSyncService,
        )

        for old_status in (1, 3):  # MijnRood still had "lid", or had "opgezegd"
            with self.subTest(old_status):
                who = self.left_last_month_5051(f"Sync{old_status}")
                number = frappe.db.get_value("Member", who.member, "member_id")
                event = frappe._dict(
                    name=f"5051-{old_status}", linked_member=who.member,
                    old_data=json.dumps({"id": number, "current_membership_status_id": old_status}),
                    new_data=json.dumps({"id": number, "current_membership_status_id": 5, "email": who.email}),
                    changed_fields=json.dumps(
                        [{"field": "current_membership_status_id", "old": old_status, "new": 5}]
                    ),
                )
                with patch("frappe.db.begin"), patch("frappe.db.commit"):
                    result = MijnRoodMemberSyncService().apply_changed_member(event)
                self.assertTrue(result["success"], result)
                self.assert_deceased_5051(who, who.left_on)
                request = frappe.db.get_value(
                    REQUEST, {"member": who.member, "termination_type": "Deceased"},
                    ["status", "cancel_outstanding_invoices as box"], as_dict=True,
                )
                self.assertEqual(request.status, "Executed", "a request ends what is still open")
                self.assertEqual(self.invoice_state_4648(who.invoice).docstatus, 2 if request.box else 1)

    def test_the_csv_import_records_it(self):
        who = self.left_last_month_5051("Csv")
        self.import_5051(who, "overleden")
        self.assert_deceased_5051(who, who.left_on)

    def import_5051(self, who, text):
        member = frappe.get_doc("Member", who.member)
        get_member_import_service().update_member_fields(member, {"membership_type": text}, "5051")
        member.save()

    def test_who_came_back_and_dies_leaves_on_the_day_of_the_death(self):
        who = self.left_last_month_5051("Back")
        # What an approved reapplication writes: active again, member since the return
        frappe.db.set_value("Member", who.member, {"status": "Active", "member_since": add_days(today(), -10)})
        frappe.get_doc("Member", who.member).save()
        self.assertEqual(frappe.db.get_value("Member", who.member, "status"), "Active")
        frappe.db.set_value("Member", who.member, "member_end_date", who.left_on)  # the old day is still there
        self.die_5051(who)
        self.assert_deceased_5051(who, today())


class TestDeceasedIsFinal5051(LeavingBase5051):
    def test_an_older_approved_request_does_not_undo_it(self):
        who = self.member_with_dues_invoice_4648("Older")
        self.a_year_later_5051(who)
        older = self.approved_request_5051(who, "Voluntary")
        self.die_5051(who, termination_date=today())
        older.reload()
        self.execute_5051(older)
        self.assert_deceased_5051(who, today())

    def test_a_member_who_was_set_back_to_quit_before_this_change_is_put_right(self):
        who = self.member_with_dues_invoice_4648("Before")
        self.a_year_later_5051(who)
        older = self.approved_request_5051(who, "Voluntary")
        self.die_5051(who)
        older.reload()
        self.execute_5051(older)
        frappe.db.set_value("Member", who.member, "status", "Quit")
        frappe.get_doc("Member", who.member).save()
        self.assert_deceased_5051(who, today())

    def test_a_second_death_request_does_not_move_the_day_they_left(self):
        who = self.left_last_month_5051("Two")
        requests = [self.approved_request_5051(who, "Deceased") for _i in range(2)]
        for request in requests:
            request.reload()
            self.execute_5051(request)
        self.assert_deceased_5051(who, who.left_on)

    def test_an_import_does_not_undo_it(self):
        who = self.left_last_month_5051("Imp")
        TestRecordingADeath5051.import_5051(self, who, "overleden")  # no request says so
        for text in ("opgezegd", "lid", "geroyeerd"):
            with self.subTest(text):
                TestRecordingADeath5051.import_5051(self, who, text)
                self.assert_deceased_5051(who, who.left_on)

    def test_administrator_can_correct_a_mistake(self):
        who = self.member_with_dues_invoice_4648("Mistake")
        request = self.die_5051(who)
        member = frappe.get_doc("Member", who.member)
        member.status = "Active"
        member.save()
        self.assertEqual(member.status, "Deceased", "the executed request still says so")
        request.reload()
        self.assertEqual(frappe.session.user, "Administrator")  # with #4996 part B nobody else can do this
        request.status = "Cancelled"
        request.execution_notes = "5051: recorded for the wrong person"
        request.save()
        member.reload()
        member.status = "Active"
        member.save()
        self.assertEqual(frappe.db.get_value("Member", who.member, "status"), "Active")


class TestWhatIsEnded5051(LeavingBase5051):
    def member_with_everything_5051(self, prefix):
        """A member with a user account, a volunteer record and a Mollie subscription."""
        who = self.member_with_dues_invoice_4648(prefix)
        who.user = self.create_test_user(f"user-{who.email}").name
        frappe.db.set_value(
            "Member", who.member, {"user": who.user, "mollie_subscription_id": "sub_5051", "mollie_customer_id": "cst_5051"}
        )
        who.volunteer = self.create_test_volunteer(member=who.member).name
        return who

    def left_with_everything_5051(self, prefix):
        who = self.member_with_everything_5051(prefix)
        self.leave_5051(who)
        return who

    def gets_the_volunteer_newsletter_5051(self, who):
        """Whether the daily sync has them in the group."""
        if not frappe.db.exists("Email Group", {"title": "All Volunteers"}):
            frappe.get_doc({"doctype": "Email Group", "title": "All Volunteers"}).insert()
        frappe.db.set_value("Member", who.member, "accepts_optional_communications", 1)
        with patch("frappe.db.commit"):
            sync_email_groups_manually()
        group = frappe.db.get_value("Email Group", {"title": "All Volunteers"})
        return bool(frappe.db.exists("Email Group Member", {"email_group": group, "email": who.email}))

    def notes_5051(self, who):
        """Every text to which a termination adds a line, and the rows that it writes."""
        return {
            "user": frappe.db.get_value("User", who.user, ["enabled", "bio"]),
            "volunteer": frappe.db.get_value("Volunteer", who.volunteer, ["status", "note"]),
            "customer": frappe.db.get_value("Customer", who.customer, "customer_details"),
            "invoice": frappe.db.get_value("Sales Invoice", who.invoice, ["docstatus", "remarks"]),
            "membership": frappe.db.get_value("Membership", {"member": who.member}, ["status", "modified"]),
            "schedule": frappe.db.get_value("Membership Dues Schedule", who.schedule, ["status", "modified"]),
            "mandate": frappe.db.get_value("SEPA Mandate", who.mandate, ["status", "notes"]),
        }

    def test_what_was_ended_is_not_ended_noted_or_mailed_twice(self):
        who = self.left_with_everything_5051("Once")
        before = self.notes_5051(who)
        self.assertEqual((before["user"][0], before["volunteer"][0], before["mandate"][0]), (0, "Inactive", "Cancelled"))
        self.assertIn("Member terminated", before["customer"])
        request = self.approved_request_5051(who, "Deceased")
        mails, todos = frappe.db.count("Email Queue"), frappe.db.count("ToDo")
        self.execute_5051(request)
        self.assertEqual(self.notes_5051(who), before)
        self.assertEqual((frappe.db.count("Email Queue"), frappe.db.count("ToDo")), (mails, todos))
        self.assertEqual(
            [details for action, details in self.audit_4648(request) if action.startswith("System Update")],
            ["Updated member status to Terminated", "Recalculated total membership duration"],
        )
        self.assertFalse(frappe.db.get_value(REQUEST, request.name, "mollie_cancellation_status"))

    def test_what_was_still_open_is_ended(self):
        who = self.left_with_everything_5051("Open")
        frappe.db.set_value("SEPA Mandate", who.mandate, {"status": "Active", "is_active": 1})
        frappe.db.set_value("User", who.user, "enabled", 1)
        frappe.db.set_value("Volunteer", who.volunteer, "status", "Active")
        frappe.db.set_value(REQUEST, {"member": who.member}, "mollie_cancellation_status", "Not Cancelled")
        request = self.die_5051(who, cancel_outstanding_invoices=1)
        self.assertEqual(self.mails_to_4648(who.email), 0)
        after = self.notes_5051(who)
        self.assertEqual(
            (after["mandate"][0], after["user"][0], after["volunteer"][0], after["invoice"][0]),
            ("Cancelled", 0, "Inactive", 2),
        )
        self.assertEqual(frappe.db.get_value(REQUEST, request.name, "mollie_cancellation_status"), "Pending")

    def test_no_member_mail_goes_to_somebody_who_has_died(self):
        """Through the one place that every mail passes; the control is a member who quit."""
        manager = SEPAMandateNotificationManager()
        for termination_type, mails in (("Administrative", 1), ("Deceased", 0)):
            who = self.member_with_everything_5051(f"Every{termination_type[:3]}")
            self.execute_5051(self.approved_request_5051(who, termination_type))
            mandate = frappe.get_doc("SEPA Mandate", who.mandate)
            mandate.expiry_date = add_days(today(), 10)
            payment = frappe.get_doc("Payment Entry", self.pay_4648(who.invoice))
            for what, send in {
                "payment received": lambda: manager.send_payment_success_notification(payment),
                "mandate expiring": lambda: manager.send_mandate_expiring_notification(mandate, 10),
            }.items():
                with self.subTest(f"{termination_type}: {what}"):
                    self.mark(who.email)
                    send()
                    self.assertEqual(self.mails_to_4648(who.email), mails)

    def test_an_address_that_somebody_else_uses_too_is_still_mailed(self):
        died, partner = (self.member_with_dues_invoice_4648(name) for name in ("Died", "Partner"))
        staff = self.member_with_dues_invoice_4648("OwnAddr")  # a colleague filled in their own address
        self.create_test_user(staff.email, roles=["Verenigingen Staff"])
        frappe.db.set_value("Member", partner.member, "email", died.email)
        for who in (died, staff):
            self.die_5051(who)
        for address in (died.email, staff.email):
            with self.subTest(address):
                self.mark(address)
                result = get_email_service().send_simple_email(recipients=address, subject="5051", message="5051")
                self.assertTrue(result.success, result)
                self.assertEqual(self.mails_to_4648(address), 1)
        frappe.db.set_value("Member", partner.member, "status", "Deceased")
        for spelling in (died.email, f"Their Name <{died.email.upper()}>"):  # nobody who lives uses it any more
            with self.subTest(spelling):
                queued = frappe.db.count("Email Queue")
                result = get_email_service().send_simple_email(recipients=[spelling], subject="5051", message="5051")
                self.assertTrue(result.data.get("skipped"), result.data)
                self.assertEqual(frappe.db.count("Email Queue"), queued)

    def test_the_mandate_mail_does_not_go_to_a_member_who_dies(self):
        for termination_type, mails in (("Administrative", 1), ("Deceased", 0)):  # the first is the control
            with self.subTest(termination_type):
                who = self.member_with_everything_5051(f"Mandate{termination_type[:3]}")
                self.mark(who.email)
                self.execute_5051(self.approved_request_5051(who, termination_type))
                self.assertEqual(frappe.db.get_value("SEPA Mandate", who.mandate, "status"), "Cancelled")
                self.assertEqual(self.mails_to_4648(who.email), mails)

    def test_staff_finish_a_death_that_came_with_the_import(self):
        """The import sets the status only; a request of type Deceased ends the rest, once."""
        who = self.member_with_everything_5051("Finish")
        self.a_year_later_5051(who)
        row = {"member_id": frappe.db.get_value("Member", who.member, "member_id"), "membership_type": "overleden"}
        with patch("frappe.db.begin"), patch("frappe.db.commit"):
            result = get_member_import_service().create_or_update_member(row, "5051")
        self.assertEqual(result, ("updated", who.member))
        self.assertEqual(
            frappe.db.get_value("Member", who.member, ["status", "member_end_date"]), ("Deceased", None)
        )
        before = self.notes_5051(who)
        self.assertEqual(
            (before["mandate"][0], before["user"][0], before["membership"][0], before["schedule"][0]),
            ("Active", 1, "Active", "Active"),
        )
        self.assertTrue(self.gets_the_volunteer_newsletter_5051(who), "the import alone does not end this")
        self.mark(who.email)
        self.mark(who.user)
        for termination_type in ("Voluntary", "Administrative"):
            with self.subTest(termination_type), self.assertRaises(frappe.ValidationError):
                self.approved_request_5051(who, termination_type)
        request = self.approved_request_5051(who, "Deceased")
        with self.assertRaises(frappe.ValidationError):  # one is running
            self.approved_request_5051(who, "Deceased")
        self.execute_5051(request)
        after = self.notes_5051(who)
        self.assertEqual(
            (after["mandate"][0], after["user"][0], after["membership"][0], after["schedule"][0], after["volunteer"][0]),
            ("Cancelled", 0, "Cancelled", "Cancelled", "Inactive"),
        )
        self.assertIn("Member terminated", after["customer"] or "", "noted, because no termination did so before")
        self.assertEqual((self.mails_to_4648(who.email), self.mails_to_4648(who.user)), (0, 0))
        self.assertFalse(self.gets_the_volunteer_newsletter_5051(who))
        self.assert_deceased_5051(who, today())
        with self.assertRaises(frappe.ValidationError):  # one is executed
            self.approved_request_5051(who, "Deceased")

    def test_the_status_mail_does_not_go_to_somebody_who_has_died(self):
        self.key("member_status_change", "Document-Field")
        self.key("member_terminated", "Document-Field")
        left, died = self.left_member_5051("MailLeft"), self.member_with_dues_invoice_4648("MailDied")
        self.die_5051(died)
        for who, status, mails in ((left, "Quit", 1), (died, "Deceased", 0)):
            with self.subTest(status):
                self.mark(who.email)
                send_status_change_notification_job(who.member, "Active", status)
                self.assertEqual(self.mails_to_4648(who.email), mails)
