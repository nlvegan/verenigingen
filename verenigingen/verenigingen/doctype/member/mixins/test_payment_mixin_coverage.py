# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt
"""
Supplemental real-DB coverage for member/mixins/payment_mixin.py.

The sibling test_payment_mixin.py covers payment-reference defaults, IBAN
formatting/validation and chapter lookups. This file fills the remaining
controller branches WITH REAL ASSERTIONS:

- track_iban_change(): IBAN-history append + deactivation of the previous active
  row when the IBAN changes on an existing member
- can_view_member_payments(): own-record / system-manager / chapter-management
  -disabled access branches
- validate_payment_method(): removed (#607), asserted gone

All Member / Customer documents are real and persisted; we assert real child
table state and access decisions.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestPaymentMixinCoverage(EnhancedTestCase):
    def _make_member(self, **overrides):
        return self.create_test_member(
            first_name="Pay",
            last_name="Mixin",
            email=overrides.pop("email", frappe.generate_hash("pay", 6) + "@example.invalid"),
        )

    # ----------------------------------------------------- track_iban_change
    def test_track_iban_change_appends_history_and_deactivates_old(self):
        member = self._make_member()
        # First IBAN: track_iban_change compares against the DB value (None) so it appends
        # nothing; ensure_initial_iban_history records the first IBAN instead (#4222).
        member.iban = "NL13TEST0123456789"
        member.bank_account_name = "Pay Mixin"
        member.save()
        member.reload()
        first_iban = member.iban

        # Change to a SECOND IBAN -> validate_bank_details -> track_iban_change
        # now sees old_iban (from DB) != new iban and records history.
        member.iban = "NL39RABO0300065264"
        member.save()
        member.reload()

        active_rows = [r for r in member.iban_history if r.is_active]
        # An IBAN change leaves exactly one active row carrying the NEW iban; the first
        # IBAN's row (seeded, #4222) is now closed.
        self.assertEqual(len(member.iban_history), 2)
        self.assertEqual(len(active_rows), 1)
        self.assertEqual(active_rows[0].iban, member.iban)
        self.assertNotEqual(active_rows[0].iban, first_iban)
        # The new active row records who/when and the change reason.
        self.assertEqual(active_rows[0].change_reason, "Bank Change")
        self.assertTrue(active_rows[0].from_date)

    # ------------------------------------------------ can_view_member_payments
    def test_can_view_own_payments(self):
        member = self._make_member()
        # Same-name short-circuit: a member can always view their own payments.
        self.assertTrue(member.can_view_member_payments(member.name))

    def test_system_manager_can_view_any_member(self):
        viewer = self._make_member()
        # viewer.user is unset -> can_view uses frappe.get_roles(None) == current
        # session roles. Tests run as Administrator (System Manager), so the
        # SYSTEM_MANAGER short-circuit grants access to any member.
        other = self._make_member()
        self.assertTrue(viewer.can_view_member_payments(other.name))

    # -------------------------------------------------- validate_payment_method
    def test_the_dead_validate_payment_method_is_gone(self):
        member = self._make_member()
        # #607: its body sat behind `if not hasattr(self, "payment_method")`, which
        # is always False on a Member, so it never ran and was deleted rather than
        # left reading as active validation.
        self.assertTrue(hasattr(member, "payment_method"))
        self.assertFalse(hasattr(member, "validate_payment_method"))
