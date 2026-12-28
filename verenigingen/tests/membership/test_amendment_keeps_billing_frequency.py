"""Regression tests for #1937.

An amendment that replaces a member's Membership Dues Schedule used to take the
replacement's ``billing_frequency`` from the Membership Type (its template, else its
``billing_period``), so a member billed on a cadence that differs from their Type's
silently changed cadence. Maintainer ruling (2026-11-11): the replacement KEEPS the old
schedule's frequency unless the amendment explicitly requests one
(``replacement_billing_frequency``; empty = keep).

Fixture shape (the #1773 case): the Type's template is Monthly while the member is
submitted, so the member's schedule is Monthly; the template is then edited to Annual.
The member is now billed Monthly under a Type whose template says Annual.

Real flow throughout: amendment insert -> approve_amendment (when it lands in Pending
Approval) -> apply_amendment. Probe shortcut: the template edit after the schedule exists
stands in for "the member's schedule frequency differs from the Type's".
"""

import frappe
from frappe.utils import add_days, add_months, getdate, today

from verenigingen.repositories.dues_schedule_repository import DuesScheduleRepository
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.clock_race import assert_written_today
from verenigingen.tests.utils.schedule_frequency_fixture import ScheduleFrequencyFixtureMixin
from verenigingen.utils.status_transition_guard import AMENDMENT_FORCE_APPLY, server_context


class TestAmendmentKeepsBillingFrequency(ScheduleFrequencyFixtureMixin, VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.member = self._create_schedule_test_member("AmendFreq")
        self.membership = self._submit_membership_via_template(
            self.member, "Annual", "Monthly", start_date=today()
        )
        self.old_type = self.membership.membership_type
        self._set_type_template_frequency(self.old_type, "Annual")
        self.old_schedule = self._member_live_schedule()
        self.assertEqual(self.old_schedule.billing_frequency, "Monthly", "fixture: member billed Monthly")
        self.assertEqual(self._template_frequency(self.old_type), "Annual", "fixture: Type template Annual")

    # ------------------------------------------------------------------ helpers

    def _set_type_template_frequency(self, membership_type_name, frequency):
        template = frappe.db.get_value(
            "Membership Dues Schedule", {"is_template": 1, "membership_type": membership_type_name}
        )
        doc = frappe.get_doc("Membership Dues Schedule", template)
        doc.billing_frequency = frequency
        doc.save()

    def _template_frequency(self, membership_type_name):
        return frappe.db.get_value(
            "Membership Dues Schedule",
            {"is_template": 1, "membership_type": membership_type_name},
            "billing_frequency",
        )

    def _member_live_schedule(self):
        return frappe.get_doc(
            "Membership Dues Schedule",
            frappe.db.get_value(
                "Membership Dues Schedule",
                {"member": self.member.name, "status": "Active", "is_template": 0},
                "name",
            ),
        )

    def _other_type(self, billing_period="Quarterly", template_frequency="Quarterly"):
        mtype = self.create_test_membership_type(billing_period=billing_period)
        self._set_type_template_frequency(mtype.name, template_frequency)
        return mtype

    def _amend(self, **overrides):
        data = {
            "doctype": "Contribution Amendment Request",
            "membership": self.membership.name,
            "member": self.member.name,
            "amendment_type": "Fee Change",
            "requested_amount": float(self.old_schedule.dues_rate) + 7,
            "reason": "test amendment",
            "effective_date": today(),
        }
        data.update(overrides)
        # A new amendment has to name the frequency (#4933). Empty is still what older ones have.
        left_empty = data.get("requested_membership_type") and not data.get("replacement_billing_frequency")
        if left_empty:
            data["replacement_billing_frequency"] = self.old_schedule.billing_frequency
        amendment = frappe.get_doc(data)
        amendment.insert()
        self.track_doc("Contribution Amendment Request", amendment.name)
        if left_empty:
            amendment.db_set("replacement_billing_frequency", None)
        if amendment.status == "Pending Approval":
            amendment.approve_amendment("approved in test")
            amendment.reload()
        self.assertEqual(amendment.status, "Approved", "fixture: amendment approved through the real flow")
        with server_context(AMENDMENT_FORCE_APPLY):
            result = amendment.apply_amendment()
        self.assertEqual(result["status"], "success", result)
        amendment.reload()
        return amendment

    def _non_pure_fee_change(self, **overrides):
        other = self._other_type()
        return self._amend(
            amendment_type="Fee Change",
            requested_membership_type=other.name,
            **overrides,
        )

    def _type_change(self, **overrides):
        other = self._other_type()
        return self._amend(
            amendment_type="Membership Type Change",
            requested_membership_type=other.name,
            **overrides,
        ), other

    def _schedule_made_by(self, amendment):
        self.assertTrue(amendment.new_dues_schedule)
        return frappe.get_doc("Membership Dues Schedule", amendment.new_dues_schedule)

    # ------------------------------------------------------------------ the defect

    def test_non_pure_fee_change_replacement_keeps_the_members_frequency(self):
        amendment = self._non_pure_fee_change()
        replacement = self._schedule_made_by(amendment)
        self.assertNotEqual(replacement.name, self.old_schedule.name, "fixture: a replacement, not in place")
        self.assertEqual(
            frappe.db.get_value("Membership Dues Schedule", self.old_schedule.name, "status"), "Cancelled"
        )
        self.assertEqual(replacement.billing_frequency, "Monthly")

    def test_type_change_keeps_the_members_frequency(self):
        amendment, other = self._type_change()
        schedule = self._schedule_made_by(amendment)
        self.assertEqual(schedule.membership_type, other.name)
        self.assertEqual(schedule.billing_frequency, "Monthly")

    def test_type_change_with_no_live_schedule_falls_back_to_the_types_template(self):
        """No old schedule means nothing to keep: the requested Type's template decides."""
        self.assertTrue(DuesScheduleRepository().cancel_schedule(self.old_schedule.name, "test").success)
        other = self._other_type(billing_period="Quarterly", template_frequency="Quarterly")
        amendment = self._amend(amendment_type="Membership Type Change", requested_membership_type=other.name)
        self.assertEqual(self._schedule_made_by(amendment).billing_frequency, "Quarterly")

    def test_paused_schedule_is_replaced_and_its_frequency_kept(self):
        """The member's live schedule may be Paused; it is still the one being replaced."""
        self.old_schedule.status = "Paused"
        self.old_schedule.save()
        amendment = self._non_pure_fee_change()
        replacement = self._schedule_made_by(amendment)
        self.assertNotEqual(replacement.name, self.old_schedule.name)
        self.assertEqual(
            frappe.db.get_value("Membership Dues Schedule", self.old_schedule.name, "status"), "Cancelled"
        )
        self.assertEqual(replacement.billing_frequency, "Monthly")

    # ------------------------------------------------------------------ Mollie interval follows the schedule

    def _mollie_interval(self, amendment):
        """Interval the Mollie sync would put on the subscription (real parameter derivation;
        the client is never called)."""
        from verenigingen.verenigingen_payments.mollie.services.mollie_subscription_sync_service import (
            MollieSubscriptionSyncService,
        )

        membership = frappe.get_doc("Membership", self.membership.name)
        service = MollieSubscriptionSyncService(client=object())
        return service._get_subscription_parameters(amendment, membership)[1]

    def test_mollie_interval_follows_the_kept_schedule_frequency_on_a_type_change(self):
        # Target Type template is Quarterly ("3 months"); the member stays Monthly.
        amendment, other = self._type_change()
        self.assertEqual(self._template_frequency(other.name), "Quarterly")
        self.assertEqual(self._mollie_interval(amendment), "1 month")

    def test_mollie_interval_follows_an_explicit_replacement_frequency(self):
        amendment, _other = self._type_change(replacement_billing_frequency="Annual")
        self.assertEqual(self._mollie_interval(amendment), "12 months")

    # ------------------------------------------------------------------ #2507: a Paused schedule is still the member's own

    def _pause_live_schedule(self):
        """Probe shortcut: status set directly on the live schedule (the in-place type-change
        path leaves a Paused schedule Paused, #2507); the amendment itself runs the real flow."""
        schedule = self._member_live_schedule()
        schedule.status = "Paused"
        schedule.save()
        self.assertEqual(
            frappe.db.get_value("Membership Dues Schedule", schedule.name, "status"), "Paused"
        )
        return schedule

    def _paused_sync_service(self):
        from verenigingen.verenigingen_payments.mollie.services.mollie_subscription_sync_service import (
            MollieSubscriptionSyncService,
        )

        return MollieSubscriptionSyncService(client=object())

    def test_paused_member_fee_change_keeps_the_schedule_interval_2507(self):
        """Defensive coverage: the real flow cannot leave a Paused schedule at sync time for a
        Fee Change (a non-pure one replaces it with an Active schedule; a pure one is refused)."""
        # Annual, so the "1 month" fallback is visibly wrong.
        self.old_schedule.billing_frequency = "Annual"
        self.old_schedule.save()
        amendment = self._amend()
        self._pause_live_schedule()
        self.assertEqual(self._mollie_interval(amendment), "12 months")

    def test_paused_member_type_change_keeps_the_schedule_interval_2507(self):
        """Real order: pause through DuesScheduleLifecycleService.pause_schedule FIRST, then
        apply the real type change. The in-place path leaves the schedule Paused, with the new
        rate and the member's own frequency (Monthly, not the target template's Quarterly)."""
        from verenigingen.services.billing.dues_schedule_lifecycle_service import (
            DuesScheduleLifecycleService,
        )

        DuesScheduleLifecycleService().pause_schedule(self._member_live_schedule(), "test pause 2507")
        amendment, other = self._type_change()
        self.assertEqual(self._template_frequency(other.name), "Quarterly")
        schedule = frappe.get_doc("Membership Dues Schedule", self.old_schedule.name)
        self.assertEqual(schedule.status, "Paused", "fixture: real flow keeps the schedule Paused")
        self.assertEqual(schedule.membership_type, other.name)
        self.assertEqual(self._mollie_interval(amendment), "1 month")

    def test_member_holding_active_and_paused_schedules_gets_the_active_one_2507(self):
        """Wrong fix: returning get_active_or_paused_schedule alone picks the Paused row
        (get_value orders creation DESC, so the Paused row is made the NEWER one).

        Probe shortcut: the doctype refuses a second live schedule per member (a Paused one
        counts as live since #4015), so the pair is built by pausing the original (real service),
        inserting a copy with flags.from_amendment (the validator bypass), then swapping the
        two statuses with db.set_value. Neither real amendment path creates Active + Paused
        (the in-place update saves the same row; the replacement path cancels the old row
        first), so the pair only exists as a pre-#4015 legacy row or via that bypass. The
        control that a plain insert is refused, with this message, is
        test_live_schedule_predicate_4015.test_validator_refuses_second_active_next_to_paused."""
        from verenigingen.services.billing.dues_schedule_lifecycle_service import (
            DuesScheduleLifecycleService,
        )

        DuesScheduleLifecycleService().pause_schedule(self._member_live_schedule(), "test pause 2507")
        other = frappe.copy_doc(self.old_schedule)
        other.schedule_name = f"{self.old_schedule.schedule_name}-second-2507"
        other.status = "Active"
        other.billing_frequency = "Annual"
        other.dues_rate = float(self.old_schedule.dues_rate) + 11
        other.flags.from_amendment = True
        other.insert()
        self.track_doc("Membership Dues Schedule", other.name)
        frappe.db.set_value("Membership Dues Schedule", self.old_schedule.name, "status", "Active")
        frappe.db.set_value("Membership Dues Schedule", other.name, "status", "Paused")
        self.assertEqual(
            frappe.db.get_value("Membership Dues Schedule", other.name, "billing_frequency"), "Annual"
        )
        found = self._paused_sync_service()._get_membership_dues_schedule(self.member.name)
        self.assertEqual(found.name, self.old_schedule.name)
        self.assertEqual(found.status, "Active")

    def test_paused_member_interval_change_takes_the_amount_from_the_schedule_2507(self):
        """Defensive coverage: Billing Interval Change is unimplemented/refused in the real flow."""
        schedule = self._pause_live_schedule()
        # Stand-in input doc: only the two fields the Billing Interval Change branch reads.
        amendment = frappe._dict(amendment_type="Billing Interval Change", new_billing_interval="Annual")
        amount, interval = self._paused_sync_service()._get_subscription_parameters(
            amendment, frappe.get_doc("Membership", self.membership.name)
        )
        self.assertEqual(interval, "12 months")
        self.assertEqual(float(amount), float(schedule.dues_rate))
        self.assertGreater(float(amount), 0)

    def test_paused_member_amount_verification_retry_uses_the_schedule_2507(self):
        schedule = self._pause_live_schedule()
        rate = float(schedule.dues_rate)

        class _Sub:
            id = "sub_x"
            customer_id = "cst_x"
            status = "active"
            amount = {"value": f"{rate:.2f}", "currency": "EUR"}
            interval = "1 month"
            next_payment_date = None
            description = ""
            metadata = {}
            webhook_url = None
            mandate_id = None

        class _Client:
            def get_subscription(self, customer_id, subscription_id):
                return _Sub()

        from verenigingen.verenigingen_payments.mollie.services.mollie_subscription_sync_service import (
            MollieSubscriptionSyncService,
        )

        service = MollieSubscriptionSyncService(client=_Client())
        member = frappe.get_doc("Member", self.member.name)
        member.mollie_customer_id = "cst_x"
        # Stale expected amount forces the retry branch, which re-reads the schedule.
        result = service._verify_subscription_amount(
            member, frappe.get_doc("Membership", self.membership.name), "sub_x", rate + 5
        )
        self.assertTrue(result["verified"], result)

    # ------------------------------------------------------------------ explicit request

    def test_requested_frequency_is_used_on_a_replacement(self):
        amendment = self._non_pure_fee_change(replacement_billing_frequency="Semi-Annual")
        self.assertEqual(self._schedule_made_by(amendment).billing_frequency, "Semi-Annual")

    def test_requested_frequency_is_used_on_a_type_change(self):
        amendment, _other = self._type_change(replacement_billing_frequency="Annual")
        self.assertEqual(self._schedule_made_by(amendment).billing_frequency, "Annual")

    def test_empty_requested_frequency_means_keep_not_monthly(self):
        """The member is billed Annual here, so a 'blank means Monthly' fallback would show."""
        self.old_schedule.billing_frequency = "Annual"
        self.old_schedule.save()
        amendment = self._non_pure_fee_change(replacement_billing_frequency="")
        self.assertEqual(self._schedule_made_by(amendment).billing_frequency, "Annual")

    def test_requested_frequency_on_a_pure_fee_change_is_refused(self):
        with self.assertRaises(frappe.ValidationError) as ctx:
            frappe.get_doc(
                {
                    "doctype": "Contribution Amendment Request",
                    "membership": self.membership.name,
                    "member": self.member.name,
                    "amendment_type": "Fee Change",
                    "requested_amount": float(self.old_schedule.dues_rate) + 7,
                    "replacement_billing_frequency": "Annual",
                    "reason": "pure",
                    "effective_date": today(),
                }
            ).insert()
        self.assertIn("only applies to a membership type change, or a fee change", str(ctx.exception))

    # ------------------------------------------------------------------ controls

    def test_pure_fee_change_updates_in_place_and_keeps_frequency(self):
        amendment = self._amend()
        self.assertEqual(amendment.new_dues_schedule, self.old_schedule.name)
        schedule = self._member_live_schedule()
        self.assertEqual(schedule.name, self.old_schedule.name)
        self.assertEqual(schedule.billing_frequency, "Monthly")
        self.assertEqual(float(schedule.dues_rate), float(self.old_schedule.dues_rate) + 7)

    def test_replacement_carries_amount_type_template_and_running_period_anchor(self):
        amount = float(self.old_schedule.dues_rate) + 11
        amendment = self._non_pure_fee_change(requested_amount=amount, effective_date=today())
        replacement = self._schedule_made_by(amendment)
        self.assertEqual(float(replacement.dues_rate), amount)
        self.assertEqual(replacement.contribution_mode, "Fixed")
        self.assertEqual(replacement.membership_type, self.old_type)
        self.assertEqual(replacement.membership, self.membership.name)
        self.assertEqual(replacement.status, "Active")
        assert_written_today(self, replacement.next_invoice_date)

        # Next invoice discharges ONE full running period from the anchor (not calendar-bound).
        invoice = replacement.generate_invoice(force=True)
        self.assertIsNotNone(invoice, "fixture: the replacement can bill")
        self.track_doc("Sales Invoice", invoice.name)
        start = getdate(invoice.custom_coverage_start_date)
        end = getdate(invoice.custom_coverage_end_date)
        assert_written_today(self, start)
        self.assertEqual(end, add_days(add_months(start, 1), -1), "Monthly running period from the anchor")
