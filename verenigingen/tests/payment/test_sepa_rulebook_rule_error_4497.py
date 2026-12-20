"""
#4497: a rulebook rule that RAISES must fail the file, not pass it.

``_validate_rule`` wrapped every rule in ``except Exception`` and logged to a bare
``frappe.logger().warning`` (written nowhere anyone reads). A rule that raised
therefore contributed no issue, and ``validate_sepa_xml`` reported the file compliant
for that rule.

The raising input is REAL pain.008: an empty ``<DtOfSgntr/>`` makes MND005
(``validate_mandate_age``) call ``datetime.fromisoformat(None)`` -> TypeError, which is
not the ``ValueError`` the rule handles. Everything goes through the public
``validate_sepa_xml`` entry point; no rule or business logic is patched.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.tests.payment.test_sepa_rulebook_validator import _build_xml
from verenigingen.verenigingen_payments.utils.sepa_rulebook_validator import SEPARulebookValidator


def _xml_with_empty_signature_date_4497():
    good = _build_xml()
    import re

    bad = re.sub(r"<DtOfSgntr>[^<]*</DtOfSgntr>", "<DtOfSgntr/>", good)
    assert bad != good
    return bad


def _mnd005(result):
    return [i for i in result["issues"] if i["rule_id"] == "MND005"]


class TestRuleThatRaisesFailsTheFile4497(FrappeTestCase):
    def test_a_rule_that_raises_yields_a_blocking_issue(self):
        result = SEPARulebookValidator().validate_sepa_xml(_xml_with_empty_signature_date_4497())
        issues = _mnd005(result)
        self.assertEqual(len(issues), 1, f"expected one MND005 issue, got {result['issues']}")
        self.assertEqual(issues[0]["severity"], "critical")
        self.assertIn("could not be evaluated", issues[0]["message"])
        self.assertIn("MND005", issues[0]["message"])
        self.assertFalse(result["is_compliant"], "a file with an unevaluable rule must not read compliant")

    def test_the_failure_is_recorded_in_the_error_log(self):
        before = frappe.db.count("Error Log", {"method": ["like", "%MND005%"]})
        SEPARulebookValidator().validate_sepa_xml(_xml_with_empty_signature_date_4497())
        after = frappe.db.count("Error Log", {"method": ["like", "%MND005%"]})
        self.assertEqual(after, before + 1)

    def test_control_clean_file_has_no_issues(self):
        result = SEPARulebookValidator().validate_sepa_xml(_build_xml())
        self.assertEqual(result["issues"], [])
        self.assertTrue(result["is_compliant"])

    def test_control_a_normally_failing_rule_keeps_its_own_issue(self):
        # A malformed (non-empty) date is the rule's own ValueError path, not a raise.
        bad = _build_xml(
            transactions=[
                {
                    "e2e_id": "E2E-0001",
                    "amount": "25.00",
                    "mandate_id": "MANDATE-0001",
                    "mandate_sign_date": "not-a-date",
                    "debtor_iban": "NL69INGB0123456789",
                    "debtor_name": "Jan de Tester",
                }
            ]
        )
        issues = _mnd005(SEPARulebookValidator().validate_sepa_xml(bad))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["message"], "Invalid mandate signature date format")

    def test_a_lock_error_is_not_turned_into_an_issue(self):
        # 1213/1205 must escape _validate_rule (#505 class). The validator's own extension
        # point: validator_function is resolved by name on the instance.
        validator = SEPARulebookValidator()

        def deadlock(rule, root, xml):
            raise frappe.QueryDeadlockError("deadlock")

        validator.validate_mandate_age = deadlock
        with self.assertRaises(frappe.QueryDeadlockError):
            validator.validate_sepa_xml(_build_xml())
