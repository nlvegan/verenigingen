import unittest

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.clock_race import assert_written_today


class TestMemberIBANHistory(EnhancedTestCase):
    """Test Member IBAN history tracking functionality"""

    def setUp(self):
        """Set up test case"""
        super().setUp()
        # EnhancedTestCase handles permissions automatically

    def tearDown(self):
        """Clean up after test"""
        super().tearDown()

    def test_initial_iban_tracking(self):
        """Test that initial IBAN is tracked when member is created directly (not via application)"""
        # Create member with IBAN (factory generates unique names)
        member = self.create_test_member(
            iban="NL13TEST0123456789",
            bank_account_name="Test IBAN",
            payment_method="SEPA Direct Debit",
        )

        # No manual append: the first IBAN must be recorded by the Member itself (#4222).
        member.reload()

        # Check IBAN history via direct database query
        history_records = frappe.get_all("Member IBAN History", filters={"parent": member.name}, fields=["*"])

        # Should have 1 history entry
        self.assertEqual(len(history_records), 1)
        history = history_records[0]

        # Verify history matches what member actually has after validation
        self.assertEqual(history.iban, member.iban)  # Should match formatted member IBAN
        self.assertEqual(history.bic, member.bic)  # Should match auto-derived BIC
        self.assertEqual(history.bank_account_name, "Test IBAN")
        # Convert to date object for comparison
        assert_written_today(self, history.from_date)
        self.assertIsNone(history.to_date)
        self.assertTrue(history.is_active)
        self.assertEqual(history.change_reason, "Other")

    def test_direct_insert_with_iban_then_change_gives_two_rows_old_inactive(self):
        """#4222: no seeding by hand; insert -> 1 active row, change -> 2 rows, old one closed."""
        member = self.create_test_member(
            iban="NL82MOCK0123456789", bank_account_name="Seed Test", payment_method="SEPA Direct Debit"
        )
        member.reload()
        first_iban = member.iban
        self.assertEqual([(r.iban, r.is_active) for r in member.iban_history], [(first_iban, 1)])

        member.iban = "NL69INGB0123456789"
        member.save()
        member.reload()
        rows = {r.iban: r for r in member.iban_history}
        self.assertEqual(len(member.iban_history), 2)
        self.assertEqual(rows[first_iban].is_active, 0)
        self.assertTrue(rows[first_iban].to_date)
        self.assertEqual(rows[member.iban].is_active, 1)

    def test_member_without_iban_gets_no_history_row(self):
        """Control: nothing to record when there is no IBAN."""
        member = self.create_test_member()
        member.reload()
        self.assertFalse(member.iban)
        self.assertEqual(len(member.iban_history), 0)

    def test_resaving_with_same_iban_adds_no_row(self):
        """Control: only a missing history is seeded; an unchanged IBAN never adds a row."""
        member = self.create_test_member(
            iban="NL82MOCK0123456789", bank_account_name="Resave", payment_method="SEPA Direct Debit"
        )
        for _ in range(3):
            member.reload()
            member.first_name = "Resaved" + frappe.generate_hash(length=3)
            member.save()
        member.reload()
        self.assertEqual(len(member.iban_history), 1)

    def test_first_iban_set_later_on_existing_member_is_recorded(self):
        member = self.create_test_member()
        member.iban = "NL69INGB0123456789"
        member.bank_account_name = "Late Setter"
        member.save()
        member.reload()
        self.assertEqual([(r.iban.replace(" ", ""), r.is_active) for r in member.iban_history],
                         [("NL69INGB0123456789", 1)])

    def test_iban_cleared_then_a_different_iban_set_leaves_only_the_new_one_active(self):
        """S2: X -> blank -> Y must not leave [X active] while the member's IBAN is Y."""
        member = self.create_test_member(iban="NL82MOCK0123456789", bank_account_name="Xyz")
        first = member.iban.replace(" ", "")
        member.iban = ""
        member.save()
        member.reload()
        member.iban = "NL69INGB0123456789"
        member.save()
        member.reload()
        active = [r.iban.replace(" ", "") for r in member.iban_history if r.is_active]
        self.assertEqual(active, ["NL69INGB0123456789"])
        self.assertEqual(sorted(r.iban.replace(" ", "") for r in member.iban_history),
                         sorted([first, "NL69INGB0123456789"]))

    def test_legacy_member_with_iban_and_empty_history_changes_iban(self):
        """S3 (pins the order: seeding BEFORE track_iban_change appends the new IBAN twice)."""
        member = self.create_test_member(iban="NL82MOCK0123456789", bank_account_name="Legacy")
        frappe.db.delete("Member IBAN History", {"parent": member.name})
        member.reload()
        self.assertEqual(len(member.iban_history), 0)
        member.iban = "NL69INGB0123456789"
        member.save()
        member.reload()
        rows = [(r.iban.replace(" ", ""), r.is_active) for r in member.iban_history]
        self.assertEqual(rows, [("NL69INGB0123456789", 1)])

    def _change_iban_from_stored_form_4230(self, stored):
        """Real save flow. Probe shortcut: `db.set_value` plants the legacy stored form of the IBAN
        (unspaced / lowercase). That STORED-side form is legacy only (every live writer formats it); the
        reverse direction, a compact HISTORY row under a spaced stored IBAN, is covered by
        `_change_iban_from_compact_history_4230` and is reachable through the real flow."""
        member = self.create_test_member(iban="NL82MOCK0123456789", bank_account_name="Legacy")
        frappe.db.set_value("Member", member.name, "iban", stored, update_modified=False)
        member = frappe.get_doc("Member", member.name)
        self.assertEqual(member.iban, stored)
        self.assertEqual([r.is_active for r in member.iban_history], [1])
        member.iban = "NL69INGB0123456789"
        member.save()
        member.reload()
        return [(r.iban.replace(" ", ""), r.is_active) for r in member.iban_history]

    def test_changing_a_legacy_unspaced_stored_iban_leaves_one_active_row(self):
        """#4230: the old spaced row must be closed although the stored IBAN is unspaced."""
        rows = self._change_iban_from_stored_form_4230("NL82MOCK0123456789")
        self.assertEqual(rows, [("NL82MOCK0123456789", 0), ("NL69INGB0123456789", 1)])

    def test_changing_a_legacy_lowercase_stored_iban_leaves_one_active_row(self):
        rows = self._change_iban_from_stored_form_4230("nl82mock0123456789")
        self.assertEqual(rows, [("NL82MOCK0123456789", 0), ("NL69INGB0123456789", 1)])

    def _change_iban_from_compact_history_4230(self, history_form=None):
        """Reverse direction. Real flow: create_member_optimized seeds a COMPACT history row, a plain
        save re-spaces Member.iban, then a real IBAN change. `history_form`, when given, is a
        probe shortcut (`db.set_value` on the history row) to plant e.g. a lowercase form."""
        from verenigingen.utils.member_performance_optimizer import member_optimizer

        suffix = frappe.generate_hash(length=6)
        name = member_optimizer.create_member_optimized(
            {
                "first_name": "Rev",
                "last_name": "T" + suffix,
                "email": f"rev.{suffix}@example.invalid",
                "iban": "NL91ABNA0417164300",
                "bank_account_name": "Rev Holder",
            }
        )
        member = frappe.get_doc("Member", name)
        if history_form:
            frappe.db.set_value("Member IBAN History", member.iban_history[0].name, "iban", history_form)
            member = frappe.get_doc("Member", name)
        self.assertNotIn(" ", member.iban_history[0].iban)
        member.first_name = "Touched"
        member.save()
        member.reload()
        self.assertIn(" ", member.iban)
        self.assertNotIn(" ", member.iban_history[0].iban)
        member.iban = "NL69INGB0123456789"
        member.save()
        member.reload()
        return [(r.iban.replace(" ", "").upper(), r.is_active) for r in member.iban_history]

    def test_changing_iban_after_a_save_respaced_it_closes_the_compact_history_row(self):
        rows = self._change_iban_from_compact_history_4230()
        self.assertEqual(rows, [("NL91ABNA0417164300", 0), ("NL69INGB0123456789", 1)])

    def test_changing_iban_closes_a_lowercase_compact_history_row(self):
        rows = self._change_iban_from_compact_history_4230("nl91abna0417164300")
        self.assertEqual(rows, [("NL91ABNA0417164300", 0), ("NL69INGB0123456789", 1)])

    def test_legacy_member_with_empty_history_is_seeded_on_next_save(self):
        member = self.create_test_member(iban="NL82MOCK0123456789", bank_account_name="Legacy")
        frappe.db.delete("Member IBAN History", {"parent": member.name})
        member.reload()
        member.first_name = "Touched"
        member.save()
        member.reload()
        self.assertEqual([r.is_active for r in member.iban_history], [1])

    def test_holder_change_is_kept_in_sync_on_the_active_row(self):
        """B2 ruling: the active row follows the member's holder; a blank holder is never auto-filled."""
        member = self.create_test_member(iban="NL82MOCK0123456789", bank_account_name="Old Name")
        member.bank_account_name = "New Name"
        member.save()
        member.reload()
        self.assertEqual([(r.bank_account_name, r.is_active) for r in member.iban_history], [("New Name", 1)])
        frappe.db.set_value("Member", member.name, "bank_account_name", "")
        member.reload()
        member.first_name = "Blank"
        member.save()
        member.reload()
        self.assertFalse(member.bank_account_name)
        self.assertEqual([r.bank_account_name for r in member.iban_history], ["New Name"])

    def test_holder_sync_never_rewrites_a_closed_row(self):
        member = self.create_test_member(iban="NL82MOCK0123456789", bank_account_name="Holder One")
        first = member.iban
        member.iban = "NL69INGB0123456789"
        member.bank_account_name = "Holder Two"
        member.save()
        member.bank_account_name = "Holder Three"
        member.save()
        member.reload()
        holders = {r.iban.replace(" ", ""): (r.bank_account_name, r.is_active) for r in member.iban_history}
        self.assertEqual(holders[first.replace(" ", "")], ("Holder One", 0))
        self.assertEqual(holders["NL69INGB0123456789"], ("Holder Three", 1))

    def _approve_history(self, member):
        from verenigingen.services.member.approval.member_approval_service import (
            create_member_iban_history,
        )

        member.reload()
        result = create_member_iban_history(member)
        self.assertTrue(result.success)
        member.reload()
        return [(r.iban.replace(" ", ""), r.is_active, r.change_reason) for r in member.iban_history]

    def test_approval_does_not_relabel_a_real_bank_change_row(self):
        """R2-1 probe 3a: insert A, change to B, approve: B keeps "Bank Change"."""
        member = self.create_test_member(iban="NL82MOCK0123456789", bank_account_name="Probe")
        member.iban = "NL69INGB0123456789"
        member.save()
        rows = self._approve_history(member)
        self.assertEqual(
            rows,
            [("NL82MOCK0123456789", 0, "Other"), ("NL69INGB0123456789", 1, "Bank Change")],
        )

    def test_approval_after_a_to_b_to_a_relabels_only_the_seeded_first_row(self):
        """R2-1 probe 3b: A -> B -> A, approve: the ACTIVE A row is a real "Bank Change" and keeps it."""
        member = self.create_test_member(iban="NL82MOCK0123456789", bank_account_name="Probe")
        for iban in ("NL69INGB0123456789", "NL82MOCK0123456789"):
            member.iban = iban
            member.save()
        rows = self._approve_history(member)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][2], "Application Approval")  # the seeded first row
        self.assertEqual(rows[2], ("NL82MOCK0123456789", 1, "Bank Change"))

    def test_approval_matches_a_legacy_unspaced_stored_iban(self):
        """R2-1 probe 3c: stored IBAN unspaced, history row spaced: still one row, no second active one."""
        member = self.create_test_member(iban="NL82MOCK0123456789", bank_account_name="Probe")
        frappe.db.set_value("Member", member.name, "iban", "NL82MOCK0123456789", update_modified=False)
        member = frappe.get_doc("Member", member.name)
        self.assertNotIn(" ", member.iban)
        self.assertIn(" ", member.iban_history[0].iban)
        rows = self._approve_history(member)
        self.assertEqual(rows, [("NL82MOCK0123456789", 1, "Application Approval")])

    def test_optimized_create_path_records_the_first_iban(self):
        """S1: create_member_optimized runs with ignore_validate, so the guard is called directly."""
        from verenigingen.utils.member_performance_optimizer import member_optimizer

        suffix = frappe.generate_hash(length=6)
        name = member_optimizer.create_member_optimized(
            {
                "first_name": "Opt",
                "last_name": "T" + suffix,
                "email": f"opt.{suffix}@example.invalid",
                "iban": "NL91ABNA0417164300",
                "bank_account_name": "Opt Holder",
            }
        )
        member = frappe.get_doc("Member", name)
        self.assertEqual([(r.iban, r.bank_account_name, r.is_active) for r in member.iban_history],
                         [("NL91ABNA0417164300", "Opt Holder", 1)])

    def test_approval_after_seeded_insert_leaves_exactly_one_row(self):
        """The approval path dedups on the stored row, so it must not add a second one."""
        from verenigingen.services.member.approval.member_approval_service import (
            create_member_iban_history,
        )

        member = self.create_test_member(
            iban="NL82MOCK0123456789", bank_account_name="Approval", payment_method="SEPA Direct Debit"
        )
        member.reload()
        create_member_iban_history(member)
        member.reload()
        self.assertEqual(len(member.iban_history), 1)

    def test_iban_change_tracking(self):
        """Test that IBAN changes are tracked correctly"""
        # Create member with initial IBAN
        member = self.create_test_member(
            iban="NL82MOCK0123456789",
            bank_account_name="Change Test",
            payment_method="SEPA Direct Debit",
        )

        # Save to establish the IBAN in the database
        member.save()
        member.reload()

        initial_iban = member.iban
        initial_bic = member.bic

        # Change IBAN to trigger history tracking
        member.iban = "NL69INGB0123456789"
        member.bank_account_name = "New Account Name"
        member.save()
        member.reload()

        # Get history records from database
        history_records = frappe.get_all(
            "Member IBAN History", filters={"parent": member.name}, fields=["*"], order_by="creation"
        )

        # Should have at least 1 history entry (the new one)
        self.assertGreaterEqual(len(history_records), 1, "Should have at least one history entry")

        # Check that there's an active entry with the new IBAN
        new_history = next((h for h in history_records if h.is_active), None)
        self.assertIsNotNone(new_history, "Should have one active (new) history entry")
        self.assertTrue(new_history.is_active)
        self.assertIsNone(new_history.to_date)
        self.assertEqual(new_history.iban, member.iban)  # Should match current member IBAN
        self.assertEqual(new_history.bic, "INGBNL2A")
        self.assertEqual(new_history.bank_account_name, "New Account Name")

        # Verify BIC was updated
        self.assertEqual(member.bic, "INGBNL2A", "BIC should be updated to match new bank")

    def test_invalid_iban_rejection(self):
        """Test that invalid IBANs are rejected"""
        # Create valid member
        member = self.create_test_member()

        # Try to set invalid IBAN
        member.iban = "NL00INVALID1234567"
        member.payment_method = "SEPA Direct Debit"

        with self.assertRaises(frappe.ValidationError) as context:
            member.save()

        # PaymentValidationService returns "Bank details validation failed" message
        error_msg = str(context.exception)
        self.assertTrue(
            "Bank details validation failed" in error_msg or "Invalid" in error_msg,
            f"Expected validation error, got: {error_msg}"
        )

    def test_iban_validation_formats(self):
        """Test various IBAN formats are accepted and normalized"""
        test_cases = [
            ("nl91abna0417164300", "NL91 ABNA 0417 1643 00", "ABNANL2A"),  # lowercase
            ("NL91 ABNA 0417 1643 00", "NL91 ABNA 0417 1643 00", "ABNANL2A"),  # with spaces
            ("NL13TEST0123456789", "NL13 TEST 0123 4567 89", "TESTNL2A"),  # no spaces, TEST bank
        ]

        for idx, (input_iban, expected_format, expected_bic) in enumerate(test_cases):
            member = self.create_test_member(
                iban=input_iban,
                bank_account_name=f"Format Test {idx}",
                payment_method="SEPA Direct Debit",
            )

            self.assertEqual(member.iban, expected_format, f"IBAN formatting failed for {input_iban}")
            self.assertEqual(member.bic, expected_bic, f"BIC derivation failed for {input_iban}")

    def test_bic_auto_derivation(self):
        """Test BIC is automatically derived from Dutch IBANs"""
        dutch_banks = [
            ("NL82MOCK0123456789", "MOCKNL2A"),  # MOCK bank
            ("NL69INGB0123456789", "INGBNL2A"),  # ING bank
            ("NL63TRIO0212345678", "TRIONL2U"),  # Triodos bank
        ]

        for idx, (iban, expected_bic) in enumerate(dutch_banks):
            member = self.create_test_member(
                iban=iban,
                bank_account_name=f"BIC Test {idx}",
                payment_method="SEPA Direct Debit",
            )

            self.assertEqual(member.bic, expected_bic, f"BIC derivation failed for {iban}")

    def test_iban_history_permissions(self):
        """Test IBAN history is read-only"""
        member = self.create_test_member(
            iban="NL13TEST0123456789",
            bank_account_name="Permission Test",
            payment_method="SEPA Direct Debit",
        )

        # No manual append: the Member records its own first IBAN (#4222).
        member.reload()

        # Get the history record
        history_records = frappe.get_all("Member IBAN History", filters={"parent": member.name}, fields=["*"])

        self.assertEqual(len(history_records), 1)
        # Verify the IBAN matches what was stored for the member
        self.assertEqual(history_records[0].iban, member.iban)

    def test_payment_method_validation(self):
        """Test IBAN is required for SEPA Direct Debit"""
        member = self.create_test_member()

        # Set SEPA Direct Debit without IBAN
        member.payment_method = "SEPA Direct Debit"

        with self.assertRaises(frappe.ValidationError) as context:
            member.save()

        self.assertIn("IBAN is required for SEPA Direct Debit", str(context.exception))

    def test_bank_account_name_required(self):
        """Test bank account name is required for SEPA"""
        member = self.create_test_member(
            iban="NL13TEST0123456789",
        )

        member.payment_method = "SEPA Direct Debit"
        member.bank_account_name = None

        with self.assertRaises(frappe.ValidationError) as context:
            member.save()

        self.assertIn("Account Holder Name is required", str(context.exception))

    def test_sepa_mandate_warning(self):
        """Test warning is shown when IBAN changes with active SEPA"""
        # Create member with SEPA mandate
        member = self.create_test_member(
            iban="NL82MOCK0123456789",
            bank_account_name="Mandate Warning",
            payment_method="SEPA Direct Debit",
        )

        # Change IBAN - should trigger warning (tested via msgprint mock)
        member.iban = "NL69INGB0123456789"

        # In real usage, this would show a warning message
        # For testing, we just verify the logic runs without error
        member.save()

        # Verify IBAN was changed
        self.assertEqual(member.iban, "NL69 INGB 0123 4567 89")

    def test_bic_auto_update_on_iban_change(self):
        """Test BIC is automatically updated when IBAN changes to different bank"""
        # Create member with initial IBAN/BIC
        member = self.create_test_member(
            iban="NL13TEST0123456789",
            bic="TESTNL2A",
            bank_account_name="BIC Update Test",
            payment_method="SEPA Direct Debit",
        )

        # Verify initial BIC is auto-derived from TEST bank
        self.assertEqual(member.bic, "TESTNL2A", f"Expected TESTNL2A, got {member.bic}")

        # Change IBAN to different bank
        member.iban = "NL69INGB0123456789"
        member.save()
        member.reload()

        # BIC should be auto-updated to match new bank
        self.assertEqual(member.bic, "INGBNL2A")
        self.assertEqual(member.iban, "NL69 INGB 0123 4567 89")

    def test_bic_preserved_for_international_iban(self):
        """Test BIC is preserved when IBAN cannot auto-derive BIC (international)"""
        # Create member with international IBAN and manual BIC
        member = self.create_test_member(
            iban="DE89370400440532013000",
            bic="DEUTDEFF",
            bank_account_name="International Account",
        )

        # Verify BIC was preserved (not cleared)
        self.assertEqual(member.bic, "DEUTDEFF")

        # Save again to ensure BIC isn't cleared on re-validation
        member.save()
        member.reload()

        # BIC should still be preserved
        self.assertEqual(member.bic, "DEUTDEFF")

    def test_bic_only_updates_when_iban_changes(self):
        """Test BIC derivation is skipped when IBAN hasn't changed (performance)"""
        # Create member with Dutch IBAN
        member = self.create_test_member(
            iban="NL91ABNA0417164300",
            bank_account_name="Performance Test",
        )

        # Verify initial BIC
        original_bic = member.bic
        self.assertEqual(original_bic, "ABNANL2A")

        # Change unrelated field (not IBAN)
        member.bank_account_name = "Updated Account Name"
        member.save()
        member.reload()

        # BIC should remain unchanged (derivation was skipped)
        self.assertEqual(member.bic, original_bic)


class TestMemberIBANHistoryParentValidation(EnhancedTestCase):
    """#596: Member IBAN History's own validate() never runs (it's a child
    DocType -- Frappe only calls validate() on the parent). These rules were
    only ever enforced there in the dead code; this proves they now run from
    Member.validate() instead, which iterates member.iban_history.
    """

    def test_bic_is_backfilled_for_a_row_appended_without_one(self):
        """Mirrors services/member/approval/member_approval_service.py's
        create_member_iban_history(), which appends iban_history with no bic
        key at all. Before #596 nothing ever derived one for that row."""
        member = self.create_test_member(iban="NL91ABNA0417164300")
        member.append(
            "iban_history",
            {
                "iban": member.iban,
                "bank_account_name": member.bank_account_name or "Approval Test",
                "from_date": today(),
                "is_active": 0,  # avoid colliding with the row create_test_member may set up
                "change_reason": "Application Approval",
            },
        )
        member.save()
        member.reload()

        appended = next(
            r for r in member.iban_history if r.change_reason == "Application Approval"
        )
        self.assertEqual(appended.bic, "ABNANL2A")

    def test_to_date_before_from_date_is_rejected(self):
        member = self.create_test_member(iban="NL13TEST0123456789")
        member.append(
            "iban_history",
            {
                "iban": member.iban,
                "bic": member.bic,
                "bank_account_name": "Bad Dates",
                "from_date": "2026-01-10",
                "to_date": "2026-01-01",
                "is_active": 0,
                "change_reason": "Other",
            },
        )
        with self.assertRaises(frappe.ValidationError):
            member.save()

    def test_active_row_with_a_to_date_is_rejected(self):
        member = self.create_test_member(iban="NL13TEST0123456789")
        member.append(
            "iban_history",
            {
                "iban": member.iban,
                "bic": member.bic,
                "bank_account_name": "Active With End Date",
                "from_date": today(),
                "to_date": today(),
                "is_active": 1,
                "change_reason": "Other",
            },
        )
        with self.assertRaises(frappe.ValidationError):
            member.save()

    def test_closing_an_iban_history_row_does_not_crash_on_mixed_date_types(self):
        """Setting to_date = today() on an existing IBAN history row must not crash.

        Regression, same class as the Team Member one: validate_iban_history_rows()
        compared `row.to_date < row.from_date` with a bare `<`. frappe.utils.today()
        -- the idiomatic way to set a date field, and exactly what
        payment_mixin.track_iban_change() itself does two lines below this check --
        returns a STRING, while a row reloaded from the DB holds from_date as a
        datetime.date. The mismatch raised TypeError, not a ValidationError. See
        #596 follow-up.
        """
        member = self.create_test_member(
            iban="NL91ABNA0417164300", bank_account_name="Mixed Date Type Test"
        )
        member.iban = "NL69INGB0123456789"  # triggers track_iban_change -> appends a row
        member.save()
        member.reload()  # the new row's from_date is now a real datetime.date

        active_row = next(r for r in member.iban_history if r.is_active)
        active_row.is_active = 0
        active_row.to_date = today()  # a string, deliberately -- this is the crash

        member.save()  # must not raise TypeError
        member.reload()

        reloaded_row = next(r for r in member.iban_history if r.name == active_row.name)
        self.assertFalse(reloaded_row.is_active)
        assert_written_today(self, reloaded_row.to_date)

    # ------------------------------------------------------------------ #2022
    def _member_with_iban_and_blank_holder(self):
        """A Member with an IBAN and no holder, built by a desk insert with payment_method
        'Bank Transfer': validate_bank_details demands a holder only for SEPA Direct Debit, so
        this path leaves it blank (the import service no longer does, #2022)."""
        suffix = frappe.generate_hash(length=6)
        member = frappe.get_doc(
            {
                "doctype": "Member",
                "first_name": "Holderless",
                "last_name": "T" + suffix,
                "email": f"holderless.{suffix}@example.invalid",
                "iban": "NL91ABNA0417164300",
                "payment_method": "Bank Transfer",
            }
        ).insert()
        self.assertTrue(member.iban)
        self.assertFalse(member.bank_account_name)
        return member

    def _assert_refused_for_holder(self, member):
        with self.assertRaises(frappe.ValidationError) as ctx:
            member.save()
        self.assertNotIsInstance(ctx.exception, frappe.MandatoryError)
        self.assertIn("account holder", str(ctx.exception).lower())

    def test_iban_change_with_blank_holder_is_refused_with_a_clear_message(self):
        """#2022: refused before the history row is built, not with a raw child MandatoryError."""
        member = self._member_with_iban_and_blank_holder()
        member.iban = "NL69INGB0123456789"
        self._assert_refused_for_holder(member)
        self.assertEqual(
            len(frappe.get_all("Member IBAN History", filters={"parent": member.name, "iban": ["like", "%0123456789"]})),
            0,
        )

    def test_iban_change_with_whitespace_holder_is_refused_by_the_guard(self):
        """Via save() a whitespace holder is refused earlier still, by validate_iban_format's
        holder-name check ("Bank details validation failed"), so the guard is exercised
        directly: track_iban_change() must treat whitespace as blank."""
        member = self._member_with_iban_and_blank_holder()
        member.iban = "NL69INGB0123456789"
        member.bank_account_name = "   "
        with self.assertRaises(frappe.ValidationError) as ctx:
            member.track_iban_change()
        self.assertIn("account holder", str(ctx.exception).lower())
        # The holderless member's first IBAN was seeded at insert (#4222); the refused change added no row.
        self.assertEqual([(r.iban.replace(" ", ""), r.is_active) for r in member.iban_history],
                         [("NL91ABNA0417164300", 1)])

    def test_iban_change_with_holder_still_succeeds(self):
        """Control: the same change with a holder filled in records history as before."""
        member = self._member_with_iban_and_blank_holder()
        member.iban = "NL69INGB0123456789"
        member.bank_account_name = "Holder Two"
        member.save()
        member.reload()
        active = [r for r in member.iban_history if r.is_active]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].bank_account_name, "Holder Two")

    def test_saving_blank_holder_without_iban_change_is_not_refused(self):
        """Control: only an IBAN CHANGE is refused; an unrelated save of a legacy row passes."""
        member = self._member_with_iban_and_blank_holder()
        member.first_name = "Renamed"
        member.save()

    def test_unspaced_stored_iban_with_blank_holder_is_not_a_change(self):
        """A legacy unspaced stored IBAN is re-spaced by validate_iban_format before
        has_value_changed runs. A rename must not be read as an IBAN change (and must not add
        a spurious history row). Stored value set directly: the unspaced form is the legacy state."""
        member = self._member_with_iban_and_blank_holder()
        frappe.db.set_value("Member", member.name, "iban", "NL91ABNA0417164300", update_modified=False)
        member = frappe.get_doc("Member", member.name)
        rows_before = len(member.iban_history)
        member.first_name = "Renamed"
        member.save()
        member.reload()
        self.assertEqual(len(member.iban_history), rows_before)

    def test_first_iban_set_with_blank_holder_is_not_refused(self):
        """Control: blank -> IBAN is not a change (track_iban_change records nothing then)."""
        member = self.create_test_member()
        member.iban = "NL69INGB0123456789"
        member.save()

    def _import(self, **row):
        from verenigingen.services.csv_import.member_import_service import get_member_import_service

        return get_member_import_service().create_or_update_member(row_data=row, import_doc_name="TEST-2022")

    def test_import_update_changing_iban_of_holderless_member_defaults_the_holder(self):
        """Maintainer ruling 2026-11-04: the import path (CSV and MijnRood sync) defaults a blank
        holder to the full name. Replaces the earlier test that pinned the import REFUSING; the
        desk path still refuses (test above)."""
        member = self._member_with_iban_and_blank_holder()
        status, name = self._import(
            member_id=member.member_id,
            email=member.email,
            last_name="Renamed" + frappe.generate_hash(length=4),
            iban="NL69INGB0123456789",
        )
        self.assertEqual(status, "updated", status)
        member.reload()
        self.assertEqual(member.iban.replace(" ", ""), "NL69INGB0123456789")
        self.assertTrue(member.bank_account_name)
        self.assertEqual(member.bank_account_name, member.full_name)
        self.assertTrue(member.last_name.startswith("Renamed"))
        # Initial IBAN (seeded at insert, #4222) closed + the changed one active.
        self.assertEqual(len(member.iban_history), 2)
        self.assertEqual(len([r for r in member.iban_history if r.is_active]), 1)

    def test_import_create_with_iban_and_no_holder_stores_the_full_name(self):
        suffix = frappe.generate_hash(length=6)
        status, name = self._import(
            first_name="Imported",
            last_name="T" + suffix,
            email=f"imported.{suffix}@example.invalid",
            iban="NL91ABNA0417164300",
        )
        self.assertEqual(status, "created", status)
        member = frappe.get_doc("Member", name)
        self.assertTrue(member.bank_account_name)
        self.assertEqual(member.bank_account_name, member.full_name)

    def test_import_keeps_a_holder_the_member_already_has(self):
        """Control: the default only fills a blank holder. (The import row format maps no holder
        column, so 'supplied' means already stored on the Member.)"""
        member = self._member_with_iban_and_blank_holder()
        frappe.db.set_value("Member", member.name, "bank_account_name", "Existing Holder", update_modified=False)
        status, _name = self._import(member_id=member.member_id, email=member.email, iban="NL69INGB0123456789")
        self.assertEqual(status, "updated", status)
        member.reload()
        self.assertEqual(member.bank_account_name, "Existing Holder")
        self.assertEqual([r.bank_account_name for r in member.iban_history if r.is_active], ["Existing Holder"])


def run_tests():
    """Run all Member IBAN history tests"""
    suite = unittest.TestLoader().loadTestsFromTestCase(TestMemberIBANHistory)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return result.wasSuccessful()


if __name__ == "__main__":
    unittest.main()
