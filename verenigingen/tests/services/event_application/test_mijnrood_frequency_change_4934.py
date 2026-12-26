# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""Staff are told when MijnRood changes how often a member pays, also if the number stays the same (#4934).

Real "Changed" events with the changed fields that the polling service computes. MijnRood:
contribution_period 0 is monthly, 1 quarterly, 2 yearly. An amount is never converted.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, getdate

from verenigingen.mijnrood_sync.services.polling_service import get_polling_service
from verenigingen.tests.services.event_application.test_application_sync_service import MijnRoodApplicationCase

SCHEDULE = "Membership Dues Schedule"


class TestMijnRoodFrequencyChange4934(MijnRoodApplicationCase):
    def setUp(self):
        super().setUp()
        # Mock justified: Infrastructure - the sync commits, so a running worker would take the queued job and
        # hold a lock on the Member while the test deletes it
        queue = patch("frappe.enqueue")
        queue.start()
        self.addCleanup(queue.stop)
        # Mock justified: External Service - who gets the mail depends on the users of the site
        notify = patch(
            "verenigingen.utils.notification_helpers.notify_administrators", return_value={"success": True, "notifications_created": 1}
        )
        self.notify = notify.start()
        self.addCleanup(notify.stop)
        monthly = self.ensure_dues_schedule_template(
            f"Monthly 4934 {frappe.generate_hash(length=6)}",
            {
                "billing_frequency": "Monthly",
                "dues_rate": 30,
                "suggested_amount": 30,
                "minimum_amount": 5,
                "membership_type": self.membership_type.name,
                "contribution_mode": "Fixed",
            },
        )
        self._set_setting("csv_monthly_dues_schedule", monthly.name)
        application, _name = self._stage(contribution_period=0)
        event = self._approved_event(application)
        self.assertTrue(self._apply_sync_event(event)["success"])
        self.member = frappe.db.get_value("Member", {"email": self.email})
        self.row = frappe.parse_json(frappe.db.get_value("MijnRood Sync Event", event, "new_data"))
        self.assertEqual(self._billed_4934(), (30.0, "Monthly"))
        self.notify.reset_mock()

    def _schedule_4934(self):
        (name,) = frappe.get_all(
            SCHEDULE, {"member": self.member, "is_template": 0, "status": ["!=", "Cancelled"]}, pluck="name"
        )
        return frappe.get_doc(SCHEDULE, name)

    def _billed_4934(self):
        schedule = self._schedule_4934()
        return flt(schedule.dues_rate), schedule.billing_frequency

    def _next_invoice_4934(self):
        """(amount, months) of the next invoice that the member's schedule makes."""
        invoice = self._schedule_4934().generate_invoice()
        self.assertIsNotNone(invoice)
        self.track_doc("Sales Invoice", invoice.name)
        start = getdate(invoice.custom_coverage_start_date)
        after = getdate(add_days(invoice.custom_coverage_end_date, 1))
        return flt(invoice.grand_total), (after.year - start.year) * 12 + after.month - start.month

    def _change_4934(self, **fields):
        """MijnRood changes these fields. Returns (event, the messages staff got)."""
        old, self.row = self.row, {**self.row, **fields}
        changed = get_polling_service()._compute_changed_fields(old, self.row)
        event = self._sync_event("Changed", "admin_member", self.row, old_data=old, changed_fields=changed)
        return event, self._apply_4934(event)

    def _apply_4934(self, event):
        self.notify.reset_mock()
        result = self._apply_sync_event(event)
        self.assertTrue(result["success"], result)
        return [call.kwargs["message"] for call in self.notify.call_args_list]

    def _set_schedule_4934(self, amount, frequency):
        """What the message asks staff to do."""
        schedule = self._schedule_4934()
        schedule.update({"dues_rate": amount, "billing_frequency": frequency})
        schedule.save()

    def assert_told_4934(self, messages, *words):
        self.assertEqual(len(messages), 1, messages)
        for word in (*words, self._schedule_4934().name, "not changed", "by hand"):
            self.assertIn(word, messages[0])

    def test_only_the_frequency_changes(self):
        _event, messages = self._change_4934(contribution_period=2)
        self.assert_told_4934(messages, "frequency from Monthly to Annual", "30.00 (Annual)", "30.00 (Monthly)")
        self.assertEqual(self._billed_4934(), (30.0, "Monthly"))
        self.assertEqual(self._next_invoice_4934(), (30.0, 1))

        self._set_schedule_4934(30, "Annual")
        self.assertEqual(self._change_4934(city="Zeist")[1], [])
        self.assertEqual(self._next_invoice_4934(), (30.0, 12))

    def test_a_later_event_about_something_else_does_not_repeat_the_message(self):
        self._change_4934(contribution_period=2)
        _event, messages = self._change_4934(city="Zeist")
        self.assertEqual(messages, [], "the claim of 24 hours does not decide this: the text names the event")
        self.assertEqual(self._billed_4934(), (30.0, "Monthly"))

    def test_the_same_event_applied_again_is_told_once(self):
        event, messages = self._change_4934(contribution_period=2)
        self.assertEqual(len(messages), 1)
        frappe.db.set_value("MijnRood Sync Event", event, "status", "Approved")
        frappe.db.commit()
        self.assertEqual(self._apply_4934(event), [])

    def test_the_amount_and_the_frequency_change_together(self):
        _event, messages = self._change_4934(contribution_period=2, contribution_per_period_in_cents=36000)
        self.assert_told_4934(
            messages, "frequency from Monthly to Annual", "amount from 30.00 to 360.00", "360.00 (Annual)"
        )
        self.assertEqual(self._billed_4934(), (30.0, "Monthly"))
        self.assertEqual(self._change_4934(city="Zeist")[1], [])

    def test_an_empty_or_unknown_frequency(self):
        for value in (None, 99):
            with self.subTest(value):
                _event, messages = self._change_4934(contribution_period=value)
                self.assert_told_4934(messages, "frequency from Monthly to not known", "30.00 (Monthly)")
                _event, messages = self._change_4934(contribution_per_period_in_cents=4500 + (value or 0))
                self.assert_told_4934(messages, "amount from 30.00 to 4")
                self.assertEqual(self._billed_4934(), (30.0, "Monthly"))
                self.assertEqual(self._change_4934(city=f"Zeist {value}")[1], [])
                self._change_4934(contribution_period=0, contribution_per_period_in_cents=3000)

    def test_no_amount_any_more(self):
        _event, messages = self._change_4934(contribution_per_period_in_cents=0)
        self.assert_told_4934(messages, "amount from 30.00 to not known")
        self.assertEqual(self._billed_4934(), (30.0, "Monthly"))

    def test_it_changes_back_and_forth_on_one_day(self):
        self.assertEqual(len(self._change_4934(contribution_period=2)[1]), 1)
        self.assertEqual(self._change_4934(contribution_period=0)[1], [], "it is what the schedule bills")
        self.assertEqual(len(self._change_4934(contribution_period=2)[1]), 1, "a new change, a new message")

    def test_it_changes_back_after_staff_changed_the_schedule(self):
        self._change_4934(contribution_period=2)
        self._set_schedule_4934(30, "Annual")
        _event, messages = self._change_4934(contribution_period=0)
        self.assert_told_4934(messages, "frequency from Annual to Monthly", "30.00 (Annual)", "30.00 (Monthly)")
        self.assertEqual(self._billed_4934(), (30.0, "Annual"))

    def test_only_the_amount_changes(self):
        self.assertEqual(self._change_4934(contribution_per_period_in_cents=4500)[1], [])
        self.assertEqual(self._billed_4934(), (45.0, "Monthly"))

    def test_a_member_who_left_or_has_no_schedule_gives_no_message_about_dues(self):
        """There is no schedule to correct, or it ends with the member."""
        frappe.db.set_value(SCHEDULE, self._schedule_4934().name, "status", "Suspended")
        self.assertEqual(self._change_4934(contribution_per_period_in_cents=0)[1], [])

    def test_only_the_status_changes(self):
        """The status decides the type. Same number, same frequency: nothing to correct in the amount."""
        status = self.row["current_membership_status_id"]
        changed = [{"field": "current_membership_status_id", "old": 0, "new": status, "label": "Status"}]
        schedule = self._schedule_4934().name
        other_type = self.create_test_membership_type("Other 4934").name
        frappe.db.set_value(SCHEDULE, schedule, "membership_type", other_type)
        event = self._sync_event("Changed", "admin_member", self.row, old_data=self.row, changed_fields=changed)
        self.assertEqual(self._apply_4934(event), [])

        frappe.db.set_value(SCHEDULE, schedule, "membership_type", self.membership_type.name)
        self._change_4934(contribution_period=2)
        event = self._sync_event("Changed", "admin_member", self.row, old_data=self.row, changed_fields=changed)
        self.assert_told_4934(self._apply_4934(event), "Changed in MijnRood: status (event", "30.00 (Annual)")
