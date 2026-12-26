# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""MijnRood's amount is never billed at another frequency or for another type (#4908).

Real sync events through apply_event and the batch worker. MijnRood: contribution_period 0 is monthly,
2 is yearly. The site settings are the test's own and are restored.
"""

from unittest.mock import patch

import frappe
from frappe.utils import flt

from verenigingen.mijnrood_sync.services.event_application import dispatcher
from verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator import (
    get_related_records_orchestrator,
)
from verenigingen.tests.services.event_application.test_application_sync_service import (
    SUBMISSION,
    MijnRoodApplicationCase,
)

SCHEDULE = "Membership Dues Schedule"
EVENT = "MijnRood Sync Event"


class TestMijnRoodPricePerPeriod4908(MijnRoodApplicationCase):
    def setUp(self):
        super().setUp()
        self.membership_type.reload()
        template = frappe.get_doc(SCHEDULE, self.membership_type.dues_schedule_template)
        template.update({"billing_frequency": "Annual", "dues_rate": 120, "suggested_amount": 120})
        template.save()
        self._set_setting("csv_monthly_dues_schedule", None)
        # Mock justified: Infrastructure - the sync commits, so a running worker would take the queued job and
        # hold a lock on the Member while the test deletes it
        queue = patch("frappe.enqueue")
        queue.start()
        self.addCleanup(queue.stop)

    def _monthly_event_4908(self):
        """An application of 30 per month, approved at MijnRood; the only plan of the type is yearly."""
        application, name = self._stage(contribution_period=0)
        return self._approved_event(application), name

    def _schedule_4908(self, member):
        rows = frappe.get_all(
            SCHEDULE,
            {"member": member, "is_template": 0, "status": ["!=", "Cancelled"]},
            ["name", "dues_rate", "billing_frequency"],
        )
        self.assertEqual(len(rows), 1, rows)
        return flt(rows[0].dues_rate), rows[0].billing_frequency

    def assert_stopped_4908(self, event, application, standard="120"):
        row = frappe.db.get_value(EVENT, event, ["status", "error_message"], as_dict=True)
        self.assertEqual(row.status, "Approved", "the event can be applied again")
        for words in ("Mijn Rood", "30", "Monthly", standard, "Annual", self.membership_type.name):
            self.assertIn(words, row.error_message)
        self.assertTrue(row.error_message.endswith("Then apply this event again."), row.error_message)
        self.assertEqual(frappe.db.get_value(SUBMISSION, application, "status"), "Pending Review")
        self.assertEqual(self._members_of_email(), [])

    def test_the_run_goes_on_and_no_mail_is_sent(self):
        stopped, application = self._monthly_event_4908()
        first_email, self.email = self.email, self._fresh_applicant_email()
        good_application, _name = self._stage()
        good = self._approved_event(good_application)
        good_email = self.email

        # Mock justified: External Service - SMTP delivery and the browser's realtime channel
        with patch("frappe.sendmail") as mail, patch("frappe.publish_realtime") as progress:
            dispatcher._batch_apply_worker([stopped, good], "batch-4908")
            to_first = [c for c in mail.call_args_list if first_email in str(c)]

        self.assertEqual(frappe.db.get_value(EVENT, good, "status"), "Applied")
        self.assertEqual(self._schedule_4908(frappe.db.get_value("Member", {"email": good_email})), (30.0, "Annual"))
        errors = progress.call_args.args[1]["errors"]
        self.assertEqual(len(errors), 1)
        self.assertIn("Mijn Rood", errors[0])
        self.assertEqual(to_first, [])
        self.email = first_email
        self.assert_stopped_4908(stopped, application)

    def test_the_number_of_the_yearly_standard_per_month_is_a_choice(self):
        """120 a year is the standard; 120 a month is not."""
        application, _name = self._stage(contribution_period=0, contribution_per_period_in_cents=12000)
        event = self._approved_event(application)
        self._apply_sync_event(event)
        self.assertEqual(frappe.db.get_value(EVENT, event, "status"), "Approved")
        self.assertEqual(self._members_of_email(), [])

    def test_after_the_reviewer_filled_in_the_amount_a_new_run_finishes_it(self):
        event, application = self._monthly_event_4908()
        self._apply_sync_event(event)
        self.assert_stopped_4908(event, application)

        member = self._approve_as(application, agreed_amount="360")["member"]
        result = self._apply_sync_event(event)

        self.assertTrue(result["success"], result)
        self.assertEqual(frappe.db.get_value(EVENT, event, ["status", "error_message"]), ("Applied", None))
        self.assertEqual(self._schedule_4908(member), (360.0, "Annual"), "MijnRood's 30 does not replace it")

    def test_after_the_setting_is_corrected_a_new_run_finishes_it(self):
        event, application = self._monthly_event_4908()
        self._apply_sync_event(event)
        self.assert_stopped_4908(event, application)
        monthly = self.ensure_dues_schedule_template(
            f"Monthly 4908 {frappe.generate_hash(length=6)}",
            {
                "billing_frequency": "Monthly",
                "dues_rate": 10,
                "suggested_amount": 10,
                "minimum_amount": 5,
                "membership_type": self.membership_type.name,
                "contribution_mode": "Fixed",
            },
        )
        self._set_setting("csv_monthly_dues_schedule", monthly.name)

        result = self._apply_sync_event(event)

        self.assertTrue(result["success"], result)
        member = frappe.db.get_value("Member", {"email": self.email})
        self.assertEqual(self._schedule_4908(member), (30.0, "Monthly"))

    def test_a_setting_that_points_to_the_wrong_frequency_stops_too(self):
        self._set_setting("csv_monthly_dues_schedule", self._annual_template())
        application, name = self._stage(contribution_period=0)
        event = self._approved_event(application)
        self._apply_sync_event(event)
        self.assert_stopped_4908(event, name, standard="5")

    def test_only_another_template_goes_on(self):
        self._set_setting("csv_annual_dues_schedule", None)
        application, _name = self._stage()
        result = self._apply_sync_event(self._approved_event(application))
        self.assertTrue(result["success"], result)
        self.assertEqual(
            self._schedule_4908(frappe.db.get_value("Member", {"email": self.email})), (30.0, "Annual")
        )

    def _update_4908(self, member, **row):
        """MijnRood changes the amount from what the schedule bills to that of the row."""
        orchestrator = get_related_records_orchestrator()
        cents = [int(amount * 100) for amount in (self._schedule_4908(member)[0], row["dues_rate"])]
        change = {"field": "contribution_per_period_in_cents", "old": cents[0], "new": cents[1]}
        event = frappe._dict(name="test", event_type="Changed", changed_fields=frappe.as_json([change]))
        with patch.object(orchestrator, "alert_step_failed") as alert:
            orchestrator._ensure_membership_and_dues(member, row, event)
        return [call.args[:2] for call in alert.call_args_list]

    def test_a_later_change_only_updates_the_amount_of_the_same_frequency_and_type(self):
        application, _name = self._stage()
        self._apply_sync_event(self._approved_event(application))
        member = frappe.db.get_value("Member", {"email": self.email})

        self.assertEqual(self._update_4908(member, dues_rate=40, payment_period="Jaarlijks"), [])
        self.assertEqual(self._schedule_4908(member), (40.0, "Annual"))
        self.assertEqual(
            self._update_4908(member, dues_rate=50, payment_period="Maandelijks"), [("dues_update", member)]
        )
        other = self.factory.ensure_membership_type(f"Other 4908 {frappe.generate_hash(length=6)}", {"amount": 25})
        self.assertEqual(
            self._update_4908(member, dues_rate=50, payment_period="Jaarlijks", membership_type=other.name),
            [("dues_update", member)],
        )
        self.assertEqual(self._schedule_4908(member), (40.0, "Annual"))
