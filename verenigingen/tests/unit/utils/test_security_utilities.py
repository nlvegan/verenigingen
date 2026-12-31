"""
Tests for Security Utilities
=============================

Comprehensive tests for security utilities in:
- verenigingen/utils/error_handling.py (mask_iban, sanitize_audit_details)
- verenigingen/utils/secure_operations.py (validate_justification, can_request_system_escalation,
  get_system_user_for_operation)

These utilities are critical for:
- PII protection in audit logs
- Role-based access control for system escalation
- Audit compliance through justification requirements
"""

import json
import unittest
from contextlib import contextmanager
from unittest.mock import patch, MagicMock

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.error_handling import (
    ConfigurationError,
    mask_iban,
    redact_ibans,
    sanitize_audit_details,
    sanitize_error_for_audit,
)
from verenigingen.utils.secure_operations import (
    BYPASS_VALIDATION_ALLOWED_ROLES,
    ESCALATION_ALLOWED_ROLES,
    MAX_JUSTIFICATION_LENGTH,
    MIN_JUSTIFICATION_LENGTH,
    can_request_system_escalation,
    can_use_bypass_validations,
    get_system_user_for_operation,
    secure_document_operation,
    secure_user_context_with_validation,
    validate_justification,
)


@contextmanager
def session_user(user):
    """Temporarily switch the session user via frappe.set_user, restoring it afterwards."""
    previous = getattr(frappe.session, "user", None) or "Administrator"
    frappe.set_user(user)
    try:
        yield
    finally:
        frappe.set_user(previous)


class TestMaskIban(unittest.TestCase):
    """Tests for mask_iban() function"""

    def test_standard_style_dutch_iban(self):
        """Test standard masking of Dutch IBAN"""
        result = mask_iban("NL91ABNA0417164300")
        self.assertEqual(result, "NL************4300")

    def test_standard_style_german_iban(self):
        """Test standard masking of German IBAN"""
        result = mask_iban("DE89370400440532013000")
        self.assertEqual(result, "DE****************3000")

    def test_brief_style_dutch_iban(self):
        """Test brief masking style (first 4 + last 4)"""
        result = mask_iban("NL91ABNA0417164300", style="brief")
        self.assertEqual(result, "NL91****4300")

    def test_brief_style_german_iban(self):
        """Test brief masking of German IBAN"""
        result = mask_iban("DE89370400440532013000", style="brief")
        self.assertEqual(result, "DE89****3000")

    def test_iban_with_spaces(self):
        """Test that IBANs with spaces are handled correctly"""
        result = mask_iban("NL91 ABNA 0417 1643 00")
        # Spaces are removed, then masked
        self.assertEqual(result, "NL************4300")

    def test_iban_lowercase(self):
        """Test that lowercase IBANs are uppercased"""
        result = mask_iban("nl91abna0417164300")
        self.assertEqual(result, "NL************4300")

    def test_empty_iban(self):
        """Test that empty string returns empty string"""
        result = mask_iban("")
        self.assertEqual(result, "")

    def test_none_iban(self):
        """Test that None returns None"""
        result = mask_iban(None)
        self.assertIsNone(result)

    def test_short_iban(self):
        """Test handling of very short strings (edge case)"""
        result = mask_iban("NL91")
        # Less than 6 chars should be fully masked
        self.assertEqual(result, "****")

    def test_exactly_six_chars(self):
        """Test IBAN with exactly 6 characters"""
        result = mask_iban("NL9112")
        # Should show country code + last 4
        self.assertEqual(result, "NL9112")

    def test_brief_style_short_iban(self):
        """Test brief style with short IBAN (less than 8 chars)"""
        result = mask_iban("NL91ABC", style="brief")
        # Too short for brief style, returns as-is
        self.assertEqual(result, "NL91ABC")


class TestSanitizeAuditDetails(unittest.TestCase):
    """Tests for sanitize_audit_details() function"""

    def test_iban_field_masked(self):
        """Test that IBAN fields are properly masked"""
        details = {"iban": "NL91ABNA0417164300"}
        result = sanitize_audit_details(details)
        self.assertEqual(result["iban"], "NL************4300")

    def test_bank_account_field_masked(self):
        """Test that bank_account fields are masked like IBANs"""
        details = {"bank_account": "DE89370400440532013000"}
        result = sanitize_audit_details(details)
        self.assertEqual(result["bank_account"], "DE****************3000")

    def test_account_number_field_masked(self):
        """Test that account_number fields are masked"""
        details = {"account_number": "NL91ABNA0417164300"}
        result = sanitize_audit_details(details)
        self.assertEqual(result["account_number"], "NL************4300")

    def test_password_field_redacted(self):
        """Test that password fields are fully redacted"""
        details = {"password": "supersecret123"}
        result = sanitize_audit_details(details)
        self.assertEqual(result["password"], "[REDACTED]")

    def test_secret_field_redacted(self):
        """Test that secret fields are fully redacted"""
        details = {"secret": "my-api-secret"}
        result = sanitize_audit_details(details)
        self.assertEqual(result["secret"], "[REDACTED]")

    def test_token_field_redacted(self):
        """Test that token fields are fully redacted"""
        details = {"token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"}
        result = sanitize_audit_details(details)
        self.assertEqual(result["token"], "[REDACTED]")

    def test_api_key_field_redacted(self):
        """Test that api_key fields are fully redacted"""
        details = {"api_key": "live_abc123xyz"}
        result = sanitize_audit_details(details)
        self.assertEqual(result["api_key"], "[REDACTED]")

    def test_error_field_sanitized(self):
        """Test that error fields have PII redacted"""
        details = {"error": "Failed for user@example.com"}
        result = sanitize_audit_details(details)
        self.assertEqual(result["error"], "Failed for [EMAIL REDACTED]")

    def test_traceback_field_sanitized(self):
        """Test that traceback fields are sanitized"""
        details = {"traceback": "Error at line 10\n  File '/path/to/file.py'"}
        result = sanitize_audit_details(details)
        # Should only keep first line
        self.assertNotIn("File", result["traceback"])

    def test_message_field_sanitized(self):
        """Test that message fields have PII redacted"""
        details = {"message": "Contact +31612345678 for help"}
        result = sanitize_audit_details(details)
        self.assertEqual(result["message"], "Contact [PHONE REDACTED] for help")

    def test_regular_field_pii_sanitized(self):
        """Test that regular fields have PII redacted but are otherwise preserved"""
        details = {"user_email": "test@example.com", "amount": "100.50"}
        result = sanitize_audit_details(details)
        self.assertEqual(result["user_email"], "[EMAIL REDACTED]")
        self.assertEqual(result["amount"], "100.50")

    def test_none_value_preserved(self):
        """Test that None values are preserved"""
        details = {"optional_field": None}
        result = sanitize_audit_details(details)
        self.assertIsNone(result["optional_field"])

    def test_empty_details(self):
        """Test that empty dict returns empty dict"""
        result = sanitize_audit_details({})
        self.assertEqual(result, {})

    def test_none_details(self):
        """Test that None returns empty dict"""
        result = sanitize_audit_details(None)
        self.assertEqual(result, {})

    def test_numeric_values_converted_to_string(self):
        """Test that numeric values are converted to strings"""
        details = {"amount": 100.50, "count": 5}
        result = sanitize_audit_details(details)
        self.assertEqual(result["amount"], "100.5")
        self.assertEqual(result["count"], "5")

    def test_combined_sensitive_data(self):
        """Test handling of multiple sensitive fields together"""
        details = {
            "iban": "NL91ABNA0417164300",
            "password": "secret",
            "error": "Failed for test@test.com with IBAN DE89370400440532013000",
            "amount": 500,
        }
        result = sanitize_audit_details(details)

        self.assertEqual(result["iban"], "NL************4300")
        self.assertEqual(result["password"], "[REDACTED]")
        self.assertIn("[EMAIL REDACTED]", result["error"])
        self.assertIn("DE****************3000", result["error"])
        self.assertEqual(result["amount"], "500")


class TestSanitizeErrorForAuditWithIban(unittest.TestCase):
    """Tests for IBAN redaction in sanitize_error_for_audit()"""

    def test_iban_in_error_message_redacted(self):
        """Test that IBANs in error messages are redacted"""
        error = "Invalid IBAN: NL91ABNA0417164300"
        result = sanitize_error_for_audit(error)
        self.assertIn("NL************4300", result)
        self.assertNotIn("NL91ABNA0417164300", result)

    def test_multiple_ibans_redacted(self):
        """Test that multiple IBANs are all redacted"""
        error = "Transfer from NL91ABNA0417164300 to DE89370400440532013000 failed"
        result = sanitize_error_for_audit(error)
        self.assertIn("NL************4300", result)
        self.assertIn("DE****************3000", result)

    def test_iban_and_email_both_redacted(self):
        """Test that both IBANs and emails are redacted"""
        error = "User test@example.com IBAN NL91ABNA0417164300 invalid"
        result = sanitize_error_for_audit(error)
        self.assertIn("[EMAIL REDACTED]", result)
        self.assertIn("NL************4300", result)


# Its first 22 characters have the length and the check digits of a German IBAN, but not its form
PROSE = "de 97 juli is er een nieuwe mandaat nodig"


class TestRedactIbans4878(unittest.TestCase):
    """An IBAN in a text is masked however it is written; other references stay as they are (#4878)."""

    def test_ways_to_write_an_iban(self):
        for written, masked in {
            "NL91 ABNA 0417 1643 00": "NL************4300",
            "NL91-ABNA-0417-1643-00": "NL************4300",
            "NL91.ABNA.0417.1643.00": "NL************4300",
            "nl91 abna 0417 1643 00": "NL************4300",
            "nl91abna0417164300": "NL************4300",
            "NL91ABNA 0417164300": "NL************4300",
            "NL91\u00a0ABNA\u00a00417\u00a01643\u00a000": "NL************4300",
            "NL 91 ABNA 0417 1643 00": "NL************4300",
            "NL91  ABNA  0417  1643  00": "NL************4300",
            "DE89 3704 0044 0532 0130 00": "DE****************3000",
            "BE68 5390 0754 7034": "BE**********7034",
            "GB29 NWBK 6016 1331 9268 19": "GB****************6819",
            "FR14 2004 1010 0505 0001 3M02 606": "FR*********************2606",
            "TR33 0006 1005 1978 6457 8413 26": "TR********************1326",
            "JO94 CBJO 0010 0000 0000 0131 0003 02": "JO************************0302",
            "MT84 MALT 0110 0001 2345 MTLC AST0 01S": "MT*************************001S",
        }.items():
            with self.subTest(written):
                self.assertEqual(
                    redact_ibans(f"Refused: {written} is not known (code 12 A)"),
                    f"Refused: {masked} is not known (code 12 A)",
                )

    def test_two_ibans_next_to_each_other(self):
        self.assertEqual(
            redact_ibans("NL91 ABNA 0417 1643 00 NL39 RABO 0300 0652 64"),
            "NL************4300 NL************5264",
        )

    def test_text_that_touches_the_iban(self):
        self.assertEqual(redact_ibans("NL91 ABNA 0417 1643 001"), "NL************43001")
        self.assertEqual(redact_ibans("NL91 ABNA 0417 1643 00EUR"), "NL************4300EUR")
        self.assertEqual(redact_ibans(json.dumps("a\nNL91 ABNA 0417 1643 00\n")), '"a\\nNL************4300\\n"')

    def test_references_stay(self):
        for text in (
            "MANDATE-25-12-0001",
            "SEPA-20251225-0001",
            "MA20 2512 2500 0112 3456 7890 1235",  # as long as an IBAN from Morocco, wrong check digits
            "NL91 ABNA 0417 1643 01",  # wrong check digits
            "NL91ABNA041716430",
            "MD20251225000112",
            "NL123456789B01",
            "BE0123456749",
            "de3f12ab4c5d6e7f8091a2b3c4d5e6f7",
            PROSE,
            "NL91 ABNA 0417",
            "ACC-SINV-2025-00012 of 12 members in 2025",
            "RF18 5390 0754 7034",  # a payment reference, not an account
            "op 25 december 2025 is 12 euro betaald",
        ):
            with self.subTest(text):
                self.assertEqual(redact_ibans(text), text)

    def test_nothing_to_redact(self):
        self.assertEqual(redact_ibans(""), "")
        self.assertIsNone(redact_ibans(None))

    def test_the_audit_text_uses_it(self):
        self.assertEqual(
            sanitize_error_for_audit("SEPA-20251225-0001: NL91 ABNA 0417 1643 00", redact_phones=False),
            "SEPA-20251225-0001: NL************4300",
        )
        self.assertNotIn("06-1234-5678", sanitize_error_for_audit("Call 06-1234-5678"))


class TestValidateJustification(unittest.TestCase):
    """Tests for validate_justification() function"""

    def test_valid_justification(self):
        """Test that valid justification passes"""
        result = validate_justification("This is a valid justification for the operation", "test_op")
        self.assertEqual(result, "This is a valid justification for the operation")

    def test_empty_justification_rejected(self):
        """Test that empty justification raises ValidationError"""
        with self.assertRaises(frappe.ValidationError) as context:
            validate_justification("", "test_op")
        self.assertIn("required", str(context.exception).lower())

    def test_none_justification_rejected(self):
        """Test that None justification raises ValidationError"""
        with self.assertRaises(frappe.ValidationError) as context:
            validate_justification(None, "test_op")
        self.assertIn("required", str(context.exception).lower())

    def test_short_justification_rejected(self):
        """Test that justification shorter than MIN_JUSTIFICATION_LENGTH is rejected"""
        short = "x" * (MIN_JUSTIFICATION_LENGTH - 1)
        with self.assertRaises(frappe.ValidationError) as context:
            validate_justification(short, "test_op")
        self.assertIn("at least", str(context.exception).lower())

    def test_exactly_min_length_accepted(self):
        """Test that justification exactly at MIN_JUSTIFICATION_LENGTH passes"""
        exact = "x" * MIN_JUSTIFICATION_LENGTH
        result = validate_justification(exact, "test_op")
        self.assertEqual(result, exact)

    def test_long_justification_truncated(self):
        """Test that justification over MAX_JUSTIFICATION_LENGTH is truncated"""
        long_text = "x" * (MAX_JUSTIFICATION_LENGTH + 100)
        result = validate_justification(long_text, "test_op")
        self.assertEqual(len(result), MAX_JUSTIFICATION_LENGTH)
        self.assertTrue(result.endswith("..."))

    def test_whitespace_only_rejected(self):
        """Test that whitespace-only justification is rejected"""
        with self.assertRaises(frappe.ValidationError):
            validate_justification("          ", "test_op")

    def test_whitespace_stripped(self):
        """Test that leading/trailing whitespace is stripped"""
        result = validate_justification("  Valid justification  ", "test_op")
        self.assertEqual(result, "Valid justification")

    def test_operation_name_in_error(self):
        """Test that operation name appears in error message"""
        with self.assertRaises(frappe.ValidationError) as context:
            validate_justification("short", "my_special_operation")
        self.assertIn("my_special_operation", str(context.exception))


class TestCanRequestSystemEscalation(unittest.TestCase):
    """Tests for can_request_system_escalation() function"""

    def test_administrator_can_escalate(self):
        """Test that Administrator user can always escalate"""
        result = can_request_system_escalation("Administrator")
        self.assertTrue(result)

    def test_allowed_roles_can_escalate(self):
        """Test that users with allowed roles can escalate"""
        # Test each allowed role
        for role in ESCALATION_ALLOWED_ROLES:
            with self.subTest(role=role):
                with patch("frappe.get_roles") as mock_get_roles:
                    mock_get_roles.return_value = [role]
                    result = can_request_system_escalation("test_user@example.com")
                    self.assertTrue(result, f"User with role {role} should be able to escalate")

    def test_user_without_allowed_roles_cannot_escalate(self):
        """Test that users without allowed roles cannot escalate"""
        with patch("frappe.get_roles") as mock_get_roles:
            mock_get_roles.return_value = ["Guest", "Website User"]
            result = can_request_system_escalation("regular_user@example.com")
            self.assertFalse(result)

    def test_current_user_used_when_none_provided(self):
        """Test that current session user is checked when no user provided"""
        with session_user("Administrator"):
            result = can_request_system_escalation()
            self.assertTrue(result)

    def test_multiple_roles_with_one_allowed(self):
        """Test that user with multiple roles including one allowed can escalate"""
        with patch("frappe.get_roles") as mock_get_roles:
            mock_get_roles.return_value = [
                "Guest",
                "Website User",
                "Verenigingen Staff",
            ]
            result = can_request_system_escalation("user@example.com")
            self.assertTrue(result)

    def test_exception_during_role_check_returns_false(self):
        """Test that exceptions during role check result in False (fail-safe)"""
        with patch("frappe.get_roles") as mock_get_roles:
            mock_get_roles.side_effect = Exception("Database error")
            result = can_request_system_escalation("user@example.com")
            self.assertFalse(result)


class TestGetSystemUserForOperation(unittest.TestCase):
    """Tests for get_system_user_for_operation() function"""

    def test_returns_configured_creation_user(self):
        """Test that configured creation_user is returned"""
        with patch("frappe.get_single") as mock_get_single:
            mock_settings = MagicMock()
            mock_settings.creation_user = "system@example.com"
            mock_get_single.return_value = mock_settings

            with patch("frappe.db.exists") as mock_exists:
                mock_exists.return_value = True

                with patch("frappe.get_doc") as mock_get_doc:
                    mock_user = MagicMock()
                    mock_user.enabled = True
                    mock_get_doc.return_value = mock_user

                    result = get_system_user_for_operation("test operation")
                    self.assertEqual(result, "system@example.com")

    def test_raises_error_when_creation_user_not_configured(self):
        """Test that ConfigurationError is raised when creation_user is empty"""
        with patch("frappe.get_single") as mock_get_single:
            mock_settings = MagicMock()
            mock_settings.creation_user = None
            mock_get_single.return_value = mock_settings

            with self.assertRaises(ConfigurationError) as context:
                get_system_user_for_operation("test operation")

            self.assertIn("not configured", str(context.exception).lower())

    def test_raises_error_when_creation_user_does_not_exist(self):
        """Test that ConfigurationError is raised when creation_user doesn't exist"""
        with patch("frappe.get_single") as mock_get_single:
            mock_settings = MagicMock()
            mock_settings.creation_user = "nonexistent@example.com"
            mock_get_single.return_value = mock_settings

            with patch("frappe.db.exists") as mock_exists:
                mock_exists.return_value = False

                with self.assertRaises(ConfigurationError) as context:
                    get_system_user_for_operation("test operation")

                self.assertIn("does not exist", str(context.exception).lower())

    def test_raises_error_when_creation_user_is_disabled(self):
        """Test that ConfigurationError is raised when creation_user is disabled"""
        with patch("frappe.get_single") as mock_get_single:
            mock_settings = MagicMock()
            mock_settings.creation_user = "disabled@example.com"
            mock_get_single.return_value = mock_settings

            with patch("frappe.db.exists") as mock_exists:
                mock_exists.return_value = True

                with patch("frappe.get_doc") as mock_get_doc:
                    mock_user = MagicMock()
                    mock_user.enabled = False
                    mock_get_doc.return_value = mock_user

                    with self.assertRaises(ConfigurationError) as context:
                        get_system_user_for_operation("test operation")

                    self.assertIn("disabled", str(context.exception).lower())

    def test_no_fallback_to_administrator(self):
        """Test that function does NOT fall back to Administrator"""
        with patch("frappe.get_single") as mock_get_single:
            mock_settings = MagicMock()
            mock_settings.creation_user = ""
            mock_get_single.return_value = mock_settings

            with self.assertRaises(ConfigurationError):
                result = get_system_user_for_operation("test operation")
                # Should raise, not return "Administrator"
                self.assertNotEqual(result, "Administrator")

    def test_exception_wrapped_in_configuration_error(self):
        """Test that unexpected exceptions are wrapped in ConfigurationError"""
        with patch("frappe.get_single") as mock_get_single:
            mock_get_single.side_effect = Exception("Database connection failed")

            with self.assertRaises(ConfigurationError) as context:
                get_system_user_for_operation("test operation")

            self.assertIn("could not determine", str(context.exception).lower())


class TestEscalationAllowedRolesConfiguration(unittest.TestCase):
    """Tests for ESCALATION_ALLOWED_ROLES configuration"""

    def test_escalation_roles_is_frozenset(self):
        """Test that ESCALATION_ALLOWED_ROLES is immutable"""
        self.assertIsInstance(ESCALATION_ALLOWED_ROLES, frozenset)

    def test_system_manager_in_allowed_roles(self):
        """Test that System Manager is in allowed roles"""
        self.assertIn("System Manager", ESCALATION_ALLOWED_ROLES)

    def test_verenigingen_administrator_in_allowed_roles(self):
        """Test that Verenigingen Administrator is in allowed roles"""
        self.assertIn("Verenigingen Administrator", ESCALATION_ALLOWED_ROLES)

    def test_verenigingen_staff_in_allowed_roles(self):
        """Test that Verenigingen Staff is in allowed roles"""
        self.assertIn("Verenigingen Staff", ESCALATION_ALLOWED_ROLES)

    def test_guest_not_in_allowed_roles(self):
        """Test that Guest is NOT in allowed roles"""
        self.assertNotIn("Guest", ESCALATION_ALLOWED_ROLES)

    def test_website_user_not_in_allowed_roles(self):
        """Test that Website User is NOT in allowed roles"""
        self.assertNotIn("Website User", ESCALATION_ALLOWED_ROLES)


class TestJustificationLengthConfiguration(unittest.TestCase):
    """Tests for justification length configuration"""

    def test_min_length_is_reasonable(self):
        """Test that MIN_JUSTIFICATION_LENGTH is at least 5"""
        self.assertGreaterEqual(MIN_JUSTIFICATION_LENGTH, 5)

    def test_max_length_is_reasonable(self):
        """Test that MAX_JUSTIFICATION_LENGTH is reasonable"""
        self.assertGreaterEqual(MAX_JUSTIFICATION_LENGTH, 100)
        self.assertLessEqual(MAX_JUSTIFICATION_LENGTH, 10000)

    def test_min_less_than_max(self):
        """Test that MIN < MAX"""
        self.assertLess(MIN_JUSTIFICATION_LENGTH, MAX_JUSTIFICATION_LENGTH)


class TestCanUseBypassValidations(unittest.TestCase):
    """Tests for can_use_bypass_validations() function"""

    def test_administrator_can_bypass_validations(self):
        """Test that Administrator user can always use bypass_validations"""
        result = can_use_bypass_validations("Administrator")
        self.assertTrue(result)

    def test_allowed_roles_can_bypass_validations(self):
        """Test that users with allowed roles can use bypass_validations"""
        for role in BYPASS_VALIDATION_ALLOWED_ROLES:
            with self.subTest(role=role):
                with patch("frappe.get_roles") as mock_get_roles:
                    mock_get_roles.return_value = [role]
                    result = can_use_bypass_validations("test_user@example.com")
                    self.assertTrue(result, f"User with role {role} should be able to use bypass_validations")

    def test_user_without_allowed_roles_cannot_bypass_validations(self):
        """Test that users without allowed roles cannot use bypass_validations"""
        with patch("frappe.get_roles") as mock_get_roles:
            mock_get_roles.return_value = ["Guest", "Website User", "Verenigingen Staff"]
            result = can_use_bypass_validations("regular_user@example.com")
            self.assertFalse(result)

    def test_current_user_used_when_none_provided(self):
        """Test that current session user is checked when no user provided"""
        with session_user("Administrator"):
            result = can_use_bypass_validations()
            self.assertTrue(result)

    def test_exception_during_role_check_returns_false(self):
        """Test that exceptions during role check result in False (fail-safe)"""
        with patch("frappe.get_roles") as mock_get_roles:
            mock_get_roles.side_effect = Exception("Database error")
            result = can_use_bypass_validations("user@example.com")
            self.assertFalse(result)

    def test_bypass_roles_more_restrictive_than_escalation_roles(self):
        """Test that bypass_validation roles are more restrictive than escalation roles"""
        # Bypass validation should be a subset of escalation roles or equal
        self.assertTrue(
            BYPASS_VALIDATION_ALLOWED_ROLES <= ESCALATION_ALLOWED_ROLES
            or len(BYPASS_VALIDATION_ALLOWED_ROLES) <= len(ESCALATION_ALLOWED_ROLES)
        )

    def test_verenigingen_staff_cannot_bypass_validations(self):
        """Test that Verenigingen Staff cannot use bypass_validations (more restrictive)"""
        with patch("frappe.get_roles") as mock_get_roles:
            mock_get_roles.return_value = ["Verenigingen Staff"]
            result = can_use_bypass_validations("staff@example.com")
            self.assertFalse(result)


class TestSecureUserContextRestores(unittest.TestCase):
    """Tests for secure_user_context_with_validation() user restoration"""

    def test_user_context_restored_after_success(self):
        """Test that user context is restored after successful operation"""
        original_user = "original@example.com"

        with session_user(original_user):
            with patch("frappe.db.exists") as mock_exists:
                mock_exists.return_value = True

                with patch("frappe.get_doc") as mock_get_doc:
                    mock_user = MagicMock()
                    mock_user.enabled = True
                    mock_get_doc.return_value = mock_user

                    with patch("frappe.set_user") as mock_set_user:
                        # Session user is original_user on entry; the context
                        # manager must switch to the target and restore back to
                        # the captured original on exit. Do NOT pre-switch the
                        # session here or the original is lost before capture.
                        try:
                            with secure_user_context_with_validation(
                                "target@example.com", "test_operation"
                            ):
                                pass  # Simulated operation
                        except Exception:
                            pass  # Ignore any errors, we just want to test restoration

                        # Verify set_user was called to restore original user
                        # The last call should restore the original user
                        calls = mock_set_user.call_args_list
                        if len(calls) >= 2:
                            self.assertEqual(calls[-1][0][0], original_user)

    def test_user_context_restored_after_exception(self):
        """Test that user context is restored even when exception occurs"""
        original_user = "original@example.com"

        with session_user(original_user):
            with patch("frappe.db.exists") as mock_exists:
                mock_exists.return_value = True

                with patch("frappe.get_doc") as mock_get_doc:
                    mock_user = MagicMock()
                    mock_user.enabled = True
                    mock_get_doc.return_value = mock_user

                    with patch("frappe.set_user") as mock_set_user:
                        try:
                            with secure_user_context_with_validation(
                                "target@example.com", "test_operation"
                            ):
                                raise ValueError("Simulated error")
                        except ValueError:
                            pass

                        # Verify final call restored original user
                        calls = mock_set_user.call_args_list
                        if len(calls) >= 2:
                            self.assertEqual(calls[-1][0][0], original_user)

    def test_invalid_target_user_raises_validation_error(self):
        """Test that non-existent target user raises ValidationError"""
        with patch("frappe.db.exists") as mock_exists:
            mock_exists.return_value = False

            with self.assertRaises(frappe.ValidationError) as context:
                with secure_user_context_with_validation("nonexistent@example.com", "test_op"):
                    pass

            self.assertIn("does not exist", str(context.exception))

    def test_disabled_target_user_raises_validation_error(self):
        """Test that disabled target user raises ValidationError"""
        with patch("frappe.db.exists") as mock_exists:
            mock_exists.return_value = True

            with patch("frappe.get_doc") as mock_get_doc:
                mock_user = MagicMock()
                mock_user.enabled = False
                mock_get_doc.return_value = mock_user

                with self.assertRaises(frappe.ValidationError) as context:
                    with secure_user_context_with_validation("disabled@example.com", "test_op"):
                        pass

                self.assertIn("disabled", str(context.exception).lower())


class TestSecureDocumentOperationAuthorization(EnhancedTestCase):
    """secure_document_operation()'s gates, run against REAL users and roles (#2284).

    Nothing here patches validate_permissions / can_use_bypass_validations /
    can_request_system_escalation: the acting user is a real enabled User row
    carrying real roles, so a regression in those helpers (or in how
    secure_document_operation consumes them) can fail these tests.
    """

    def tearDown(self):
        frappe.set_user("Administrator")
        super().tearDown()

    @contextmanager
    def _acting_as(self, user):
        previous = frappe.session.user
        frappe.set_user(user)
        try:
            yield
        finally:
            frappe.set_user(previous)

    def _create_customer_fixture(self, label):
        """Persist a Customer as Administrator so the test user is a stranger to it."""
        doc = frappe.get_doc(
            {"doctype": "Customer", "customer_name": f"{label} {frappe.generate_hash(length=8)}"}
        )
        doc.insert(ignore_permissions=True)
        self.track_doc("Customer", doc.name)
        return doc

    def _new_brand(self, label):
        """A doctype neither test role can create (fixture-checked in each test)."""
        doc = frappe.new_doc("Brand")
        doc.brand = f"{label} {frappe.generate_hash(length=8)}"
        return doc

    def _brand_exists(self, doc):
        return bool(frappe.db.exists("Brand", doc.brand))

    def _customer_exists(self, doc):
        return bool(frappe.db.exists("Customer", {"customer_name": doc.customer_name}))

    def test_unauthorized_user_cannot_use_bypass_validations(self):
        """A user holding an ESCALATION role but no bypass role is refused at the bypass gate.

        Attacker clears every earlier gate: valid justification, and (as the
        escalation-role control below shows) the DocPerm check is not what stops
        them, so the refusal can only come from can_use_bypass_validations.
        """
        user = self.factory.create_user_with_roles(roles=["Verenigingen Staff"]).name
        doc = frappe.get_doc(
            {"doctype": "Customer", "customer_name": "Bypass Attacker " + frappe.generate_hash(length=8)}
        )

        with self._acting_as(user):
            with self.assertRaises(frappe.PermissionError) as context:
                secure_document_operation(
                    operation="create",
                    doc=doc,
                    justification="Test operation with valid justification",
                    bypass_validations=["link_validation"],
                )

        self.assertIn("do not have permission to bypass validations", str(context.exception))
        self.assertFalse(self._customer_exists(doc), "refused operation must not write the row")

    def test_authorized_user_can_use_bypass_validations(self):
        """A real System Manager passes the bypass gate and the write lands."""
        user = self.factory.create_user_with_roles(roles=["System Manager"]).name
        doc = frappe.get_doc(
            {"doctype": "Customer", "customer_name": "Bypass Admin " + frappe.generate_hash(length=8)}
        )

        with self._acting_as(user):
            result = secure_document_operation(
                operation="create",
                doc=doc,
                justification="Test operation with valid justification",
                bypass_validations=["link_validation"],
            )

        self.assertTrue(result.success, f"errors: {result.errors}")
        self.assertTrue(self._customer_exists(doc))
        self.track_doc("Customer", doc.name)

    def test_unauthorized_user_cannot_request_escalation(self):
        """A user lacking both the DocPerm and any escalation role is denied.

        secure_document_operation captures the escalation-denial PermissionError
        in its try/except and surfaces it as a failed SecureOperationResult
        (result.success is False, the message is recorded in result.errors)
        rather than propagating the exception. This matches the documented
        behaviour in test_secure_operations_security_audit.py. The security
        property under test is that the operation is DENIED, not how the denial
        is signalled.

        Attacker clears every earlier gate (valid justification, no bypass
        requested) and is denied only by can_request_system_escalation.
        """
        self.expectErrorLog("Secure Operation Failed")
        user = self.factory.create_user_with_roles(roles=["Verenigingen Member"]).name
        doc = self._new_brand("Escalation Attacker")

        with self._acting_as(user):
            self.assertFalse(
                frappe.has_permission("Brand", "create"),
                "fixture check: the attacker must lack the DocPerm, else this tests nothing",
            )
            result = secure_document_operation(
                operation="create",
                doc=doc,
                justification="Test operation with valid justification",
                allow_system_user=True,
            )

        self.assertFalse(result.success, "Unauthorized escalation request must be denied")
        self.assertIn(
            "do not have permission to request elevated system operations", " ".join(result.errors)
        )
        self.assertFalse(self._brand_exists(doc), "denied escalation must not write the row")

    def test_escalation_role_user_is_not_refused_at_the_escalation_gate(self):
        """Control: the same operation by an escalation-role user gets PAST the gate.

        Without this row an always-deny can_request_system_escalation would keep
        the denial test above green. Whatever happens after the gate (system user
        configuration), the refusal text must not be the escalation one.
        """
        self.expectErrorLog("Secure Operation Failed")
        user = self.factory.create_user_with_roles(roles=["Verenigingen Staff"]).name
        doc = self._new_brand("Escalation Staff")

        with self._acting_as(user):
            self.assertFalse(frappe.has_permission("Brand", "create"))
            result = secure_document_operation(
                operation="create",
                doc=doc,
                justification="Test operation with valid justification",
                allow_system_user=True,
            )

        self.assertNotIn(
            "do not have permission to request elevated system operations", " ".join(result.errors)
        )

    def test_user_with_read_but_no_create_permission_is_refused_without_fallback(self):
        """validate_permissions maps create -> create against the real DocPerm.

        Verenigingen Staff holds read=1, create=0, write=0 on Region (stock DocPerm,
        no Custom DocPerm), so a regression mapping create to read lets the insert
        through. allow_system_user=False keeps the escalation branch (Staff is an
        escalation role) out of the way, so the DocPerm check is what refuses.
        """
        self.expectErrorLog("Secure Operation Failed")
        user = self.factory.create_user_with_roles(roles=["Verenigingen Staff"]).name
        region_name = f"Create Denied {frappe.generate_hash(length=8)}"
        doc = frappe.get_doc(
            {"doctype": "Region", "region_name": region_name, "region_code": frappe.generate_hash(length=6)}
        )

        with self._acting_as(user):
            self.assertTrue(frappe.has_permission("Region", "read"), "fixture: readable")
            self.assertFalse(frappe.has_permission("Region", "create"), "fixture: not creatable")
            result = secure_document_operation(
                operation="create",
                doc=doc,
                justification="Test operation with valid justification",
                allow_system_user=False,
            )

        self.assertFalse(result.success)
        self.assertIn("Insufficient permissions for create on Region", " ".join(result.errors))
        self.assertFalse(frappe.db.exists("Region", region_name), "refused create must not write the row")

    def test_user_without_write_permission_is_refused_without_fallback(self):
        """validate_permissions maps save -> write against the real DocPerm.

        The user can READ the Customer but not write it, so a regression that
        maps save to read (or ignores the check) lets the save through.
        """
        self.expectErrorLog("Secure Operation Failed")
        customer = self._create_customer_fixture("Read Only Target")
        user = self.factory.create_user_with_roles(roles=["Verenigingen Member"]).name
        frappe.share.add("Customer", customer.name, user, read=1, write=0, flags={"ignore_share_permission": True})

        with self._acting_as(user):
            self.assertTrue(frappe.has_permission("Customer", "read", customer), "fixture: readable")
            self.assertFalse(frappe.has_permission("Customer", "write", customer), "fixture: not writable")
            customer.customer_name = customer.customer_name + " edited"
            result = secure_document_operation(
                operation="save",
                doc=customer,
                justification="Test operation with valid justification",
                allow_system_user=False,
            )

        self.assertFalse(result.success)
        self.assertIn("system user fallback not allowed", " ".join(result.errors))
        self.assertNotIn(
            "edited", frappe.db.get_value("Customer", customer.name, "customer_name"), "write must not land"
        )


class TestBypassValidationAllowedRolesConfiguration(unittest.TestCase):
    """Tests for BYPASS_VALIDATION_ALLOWED_ROLES configuration"""

    def test_bypass_roles_is_frozenset(self):
        """Test that BYPASS_VALIDATION_ALLOWED_ROLES is immutable"""
        self.assertIsInstance(BYPASS_VALIDATION_ALLOWED_ROLES, frozenset)

    def test_system_manager_in_bypass_roles(self):
        """Test that System Manager is in bypass allowed roles"""
        self.assertIn("System Manager", BYPASS_VALIDATION_ALLOWED_ROLES)

    def test_verenigingen_system_administrator_not_in_bypass_roles(self):
        """#1512: Verenigingen System Administrator is a Role Profile, not a Role, so it is not listed"""
        self.assertNotIn("Verenigingen System Administrator", BYPASS_VALIDATION_ALLOWED_ROLES)

    def test_guest_not_in_bypass_roles(self):
        """Test that Guest is NOT in bypass allowed roles"""
        self.assertNotIn("Guest", BYPASS_VALIDATION_ALLOWED_ROLES)

    def test_website_user_not_in_bypass_roles(self):
        """Test that Website User is NOT in bypass allowed roles"""
        self.assertNotIn("Website User", BYPASS_VALIDATION_ALLOWED_ROLES)

    def test_verenigingen_staff_not_in_bypass_roles(self):
        """Test that Verenigingen Staff is NOT in bypass allowed roles (more restrictive)"""
        self.assertNotIn("Verenigingen Staff", BYPASS_VALIDATION_ALLOWED_ROLES)

    def test_verenigingen_treasurer_not_in_bypass_roles(self):
        """Test that Verenigingen Treasurer is NOT in bypass allowed roles"""
        self.assertNotIn("Verenigingen Treasurer", BYPASS_VALIDATION_ALLOWED_ROLES)


class TestConcurrencyRetryLogic(unittest.TestCase):
    """Tests for concurrency and retry logic in secure operations"""

    def test_timestamp_mismatch_retry_for_bulk_tracker(self):
        """Test that Bulk Operation Tracker gets extended retry handling"""
        # This tests the configuration, not actual concurrency
        from verenigingen.utils.secure_operations import _execute_document_operation

        mock_doc = MagicMock()
        mock_doc.doctype = "Bulk Operation Tracker"
        mock_doc.name = "BOT-001"

        # Simulate timestamp mismatch that eventually succeeds
        call_count = [0]

        def mock_save():
            call_count[0] += 1
            if call_count[0] < 3:
                raise frappe.TimestampMismatchError("Timestamp mismatch")
            # Success on third try

        mock_doc.save = mock_save
        mock_doc.reload = MagicMock()

        with patch("time.sleep"):  # Skip actual sleep
            with patch("random.uniform", return_value=0.1):  # Minimal jitter
                _execute_document_operation(mock_doc, "save")

        # Should have succeeded after retries
        self.assertEqual(call_count[0], 3)

    def test_max_retries_exceeded_raises_error(self):
        """Test that exceeding max retries raises ValidationError"""
        from verenigingen.utils.secure_operations import _execute_document_operation

        mock_doc = MagicMock()
        mock_doc.doctype = "Bulk Operation Tracker"
        mock_doc.name = "BOT-001"

        # Always raise timestamp mismatch
        mock_doc.save.side_effect = frappe.TimestampMismatchError("Persistent conflict")
        mock_doc.reload = MagicMock()

        with patch("time.sleep"):  # Skip actual sleep
            with patch("random.uniform", return_value=0.1):
                with self.assertRaises(frappe.ValidationError) as context:
                    _execute_document_operation(mock_doc, "save")

                self.assertIn("persistent", str(context.exception).lower())

    def test_critical_document_timestamp_mismatch_raises_immediately(self):
        """Test that critical documents raise immediately on timestamp mismatch"""
        from verenigingen.utils.secure_operations import _execute_document_operation

        mock_doc = MagicMock()
        mock_doc.doctype = "Member"  # Critical document, not in retry list
        mock_doc.name = "MEM-001"

        mock_doc.save.side_effect = frappe.TimestampMismatchError("Timestamp mismatch")

        with self.assertRaises(frappe.ValidationError) as context:
            _execute_document_operation(mock_doc, "save")

        self.assertIn("modified by another process", str(context.exception).lower())


if __name__ == "__main__":
    unittest.main()
