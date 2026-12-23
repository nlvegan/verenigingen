# Copyright (c) 2025, Verenigingen
# For license information, please see license.txt

"""
Unit Tests for MemberValidationService

Tests the member validation orchestration service to ensure:
- All validations are executed
- Core field validations work correctly
- Duration updates are conditional
- Payment validations are called
- Member ID and fee validations are called
- Status sync is conditional
- Application status clearing works correctly

Extracted from Member.validate() method.
"""

import unittest
from unittest.mock import MagicMock, patch


class TestMemberValidationServiceExecute(unittest.TestCase):
    """Test execute_validation() method"""

    def setUp(self):
        super().setUp()
        from verenigingen.services.member.validation.member_validation_service import (
            get_member_validation_service,
        )
        self.service = get_member_validation_service()

    def test_executes_all_validations(self):
        """Test that all validation operations are executed"""
        mock_member = MagicMock()
        mock_member.name = "MEM-001"
        mock_member.is_new.return_value = False
        mock_member.status = "Active"
        mock_member.application_status = None
        mock_member.flags = MagicMock()
        mock_member.flags.ignore_status_validation = False

        # _validate_unique_user_link is patched for the same reason as the four below: this
        # is an ORCHESTRATION test over a MagicMock member, and that step queries the
        # database. Unpatched, `mock_member.get("user")` is a truthy MagicMock and the guard
        # hands it to frappe.db.get_value as a filter value. Its actual behaviour is covered
        # against real documents in doctype/member/test_member.py (#269).
        with patch.object(self.service, "_validate_unique_user_link", return_value=None):
            with patch.object(self.service, "_validate_core_fields", return_value={"success": True}):
                with patch.object(self.service, "_validate_payment_fields", return_value={"success": True}):
                    with patch.object(
                        self.service, "_validate_member_id_and_fees", return_value={"success": True}
                    ):
                        with patch.object(
                            self.service, "_sync_status_fields_if_needed", return_value={"success": True}
                        ):
                            result = self.service.execute_validation(mock_member)

        # All validations should be in the result. execute_validation returns an
        # OperationResult whose .data holds the per-validation results dict.
        validations = result.data
        self.assertIn("core_fields", validations)
        self.assertIn("duration", validations)
        self.assertIn("payment", validations)
        self.assertIn("member_id", validations)
        self.assertIn("status_sync", validations)


class TestMemberValidationServiceDuration(unittest.TestCase):
    """Test _update_duration_if_needed() method"""

    def setUp(self):
        super().setUp()
        from verenigingen.services.member.validation.member_validation_service import (
            get_member_validation_service,
        )
        self.service = get_member_validation_service()

    def test_updates_when_force_flag_set(self):
        """Test that duration is updated when _force_duration_update flag is set"""
        mock_member = MagicMock()
        mock_member.name = "MEM-001"
        mock_member._force_duration_update = True
        mock_member.is_new.return_value = False

        result = self.service._update_duration_if_needed(mock_member)

        self.assertTrue(result["success"])
        self.assertTrue(result["updated"])
        mock_member.calculate_cumulative_membership_duration.assert_called_once()

    def test_updates_for_new_members(self):
        """Test that duration is updated for new members"""
        mock_member = MagicMock()
        mock_member.name = "MEM-001"
        mock_member._force_duration_update = False
        mock_member.is_new.return_value = True

        result = self.service._update_duration_if_needed(mock_member)

        self.assertTrue(result["success"])
        self.assertTrue(result["updated"])
        mock_member.calculate_cumulative_membership_duration.assert_called_once()

    def test_skips_when_not_needed(self):
        """Test that duration is skipped when not needed"""
        mock_member = MagicMock()
        mock_member.name = "MEM-001"
        mock_member._force_duration_update = False
        mock_member.is_new.return_value = False

        result = self.service._update_duration_if_needed(mock_member)

        self.assertTrue(result["success"])
        self.assertFalse(result["updated"])
        self.assertEqual(result["reason"], "not_needed")
        mock_member.calculate_cumulative_membership_duration.assert_not_called()


class TestMemberValidationServicePayment(unittest.TestCase):
    """Test _validate_payment_fields() method"""

    def setUp(self):
        super().setUp()
        from verenigingen.services.member.validation.member_validation_service import (
            get_member_validation_service,
        )
        self.service = get_member_validation_service()

    def test_calls_payment_validations(self):
        """Test that payment validation methods are called"""
        mock_member = MagicMock()
        mock_member.name = "MEM-001"

        result = self.service._validate_payment_fields(mock_member)

        self.assertTrue(result["success"])
        mock_member.set_payment_reference.assert_called_once()
        mock_member.validate_bank_details.assert_called_once()

    def test_skips_payment_validations_during_a_termination_status_write(self):
        """The termination's own status write is not a payment edit (#4681)."""
        from verenigingen.utils.status_transition_guard import status_flow

        mock_member = MagicMock()
        mock_member.name = "MEM-001"

        with status_flow("member_termination"):
            result = self.service._validate_payment_fields(mock_member)

        self.assertTrue(result["skipped"])
        mock_member.validate_bank_details.assert_not_called()

    def test_a_document_attribute_does_not_skip_payment_validations(self):
        """The skip is not driven by anything on the document, which a request can fill (#4681)."""
        mock_member = MagicMock()
        mock_member.name = "MEM-001"
        mock_member._termination_in_progress = True

        result = self.service._validate_payment_fields(mock_member)

        self.assertNotIn("skipped", result)
        mock_member.validate_bank_details.assert_called_once()


class TestMemberValidationServiceStatusSync(unittest.TestCase):
    """Test _sync_status_fields_if_needed() method"""

    def setUp(self):
        super().setUp()
        from verenigingen.services.member.validation.member_validation_service import (
            get_member_validation_service,
        )
        self.service = get_member_validation_service()

    @patch("verenigingen.services.member.core.member_status_service.sync_member_status_fields")
    def test_syncs_when_flag_not_set(self, mock_sync):
        """Test that status is synced when ignore flag is not set"""
        mock_member = MagicMock()
        mock_member.name = "MEM-001"
        mock_member.flags = MagicMock()
        mock_member.flags.ignore_status_validation = False

        result = self.service._sync_status_fields_if_needed(mock_member)

        self.assertTrue(result["success"])
        self.assertTrue(result["synced"])
        mock_sync.assert_called_once_with(mock_member)

    def test_skips_when_flag_set(self):
        """Test that status sync is skipped when ignore flag is set"""
        mock_member = MagicMock()
        mock_member.name = "MEM-001"
        mock_member.flags = MagicMock()
        mock_member.flags.ignore_status_validation = True

        result = self.service._sync_status_fields_if_needed(mock_member)

        self.assertTrue(result["success"])
        self.assertTrue(result["skipped"])
        self.assertEqual(result["reason"], "ignore_status_validation")


class TestMemberValidationServiceMemberIdAndFees(unittest.TestCase):
    """Test _validate_member_id_and_fees() method"""

    def setUp(self):
        super().setUp()
        from verenigingen.services.member.validation.member_validation_service import (
            get_member_validation_service,
        )
        self.service = get_member_validation_service()

    def test_validates_member_id_and_fees(self):
        """Test that member ID and fee validation method completes and calls fee handler"""
        mock_member = MagicMock()
        mock_member.name = "MEM-001"
        # Simulate a new local document that won't trigger ID change validation
        mock_member.get.return_value = True  # __islocal = True

        result = self.service._validate_member_id_and_fees(mock_member)

        self.assertTrue(result["success"])
        mock_member.handle_fee_override_changes.assert_called_once()


if __name__ == "__main__":
    unittest.main()
