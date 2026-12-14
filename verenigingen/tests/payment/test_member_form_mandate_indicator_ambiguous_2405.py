"""#2405 item 1: `sepa_api.get_active_sepa_mandate` feeds the member-form indicator in
`sepa-utils.js`. With two Active same-purpose, same-IBAN mandates it returned the newest
as "the" mandate (`mandates[0]`), so the form showed "SEPA Mandate: <newest>" while
collection refuses to debit either. Returning None is not safe either: the JS reads a
falsy answer as "no mandate" and offers "Create SEPA Mandate". So the endpoint now
carries an explicit `mandate_ambiguous` state (same key as #2289's
`check_sepa_mandate_status`).

Probe shortcut: the second Active mandate is forced with `frappe.db.set_value` (the
legacy/race write; `validate_single_active_mandate` blocks a normal save), as in
`test_dashboard_ambiguous_mandates`. The endpoint itself is called for real.
"""

import frappe

from verenigingen.api.member.sepa_api import get_active_sepa_mandate
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

SHARED_IBAN = "NL91ABNA0417164300"
OTHER_IBAN = "NL39RABO0300065264"
UNRELATED_IBAN = "NL02ABNA0123456789"


class TestMemberFormMandateIndicatorAmbiguous(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="Ambig", last_name="Indicator", status="Active")

    def _mandate(self, status="Active", iban=SHARED_IBAN):
        return self.create_test_sepa_mandate(
            member=self.member.name,
            iban=iban,
            status=status,
            used_for_memberships=1,
            used_for_donations=0,
        )

    def _two_active(self):
        first = self._mandate()
        second = self._mandate(status="Draft")
        frappe.db.set_value(
            "SEPA Mandate", second.name, {"status": "Active", "is_active": 1}, update_modified=False
        )
        self.assertEqual(
            frappe.db.count(
                "SEPA Mandate",
                {"member": self.member.name, "status": "Active", "is_active": 1},
            ),
            2,
            "fixture must really hold two Active same-IBAN membership mandates",
        )
        return first, second

    def _call(self, iban=SHARED_IBAN):
        result = get_active_sepa_mandate(self.member.name, iban=iban)
        return result.to_dict().get("data", result) if hasattr(result, "to_dict") else result

    def test_two_active_mandates_are_marked_ambiguous_not_returned_as_newest(self):
        first, second = self._two_active()

        data = self._call()

        self.assertTrue(data.get("mandate_ambiguous"))
        self.assertNotIn("mandate_id", data, "no mandate may be shown as 'the' mandate")
        self.assertNotIn("name", data)
        self.assertEqual(sorted(data["mandates"]), sorted([first.name, second.name]))

    def test_a_single_active_mandate_keeps_the_unchanged_shape(self):
        mandate = self._mandate()

        data = self._call()

        self.assertEqual(data["name"], mandate.name)
        self.assertEqual(data["mandate_id"], mandate.mandate_id)
        self.assertEqual(data["status"], "Active")
        self.assertEqual(data["iban"], mandate.iban)
        self.assertNotIn("mandate_ambiguous", data)

    def test_no_mandate_keeps_the_unchanged_none(self):
        self.assertIsNone(self._call())

    def _two_active_on_different_ibans(self, second_is_active=1):
        first = self._mandate(iban=SHARED_IBAN)
        second = self._mandate(status="Draft", iban=OTHER_IBAN)
        # Probe shortcut: db.set_value stands in for the legacy/race write.
        frappe.db.set_value(
            "SEPA Mandate",
            second.name,
            {"status": "Active", "is_active": second_is_active},
            update_modified=False,
        )
        return first, second

    def test_ambiguity_is_decided_without_the_form_iban(self):
        """The form always passes its IBAN; an IBAN-filtered ambiguity check misses
        two mandates on different IBANs, and an unrelated IBAN gets None, which the
        form reads as "no mandate" and offers Create (#607)."""
        first, second = self._two_active_on_different_ibans()

        for iban in (SHARED_IBAN, OTHER_IBAN, UNRELATED_IBAN, None):
            data = self._call(iban=iban)
            self.assertTrue(data and data.get("mandate_ambiguous"), f"iban={iban!r}: {data}")
            self.assertEqual(sorted(data["mandates"]), sorted([first.name, second.name]))

    def test_a_second_active_status_row_with_is_active_0_is_not_ambiguous(self):
        """Pins the canonical #2289 rule (get_active_sepa_mandate_choice filters is_active=1)."""
        first, _second = self._two_active_on_different_ibans(second_is_active=0)

        data = self._call(iban=SHARED_IBAN)

        self.assertNotIn("mandate_ambiguous", data)
        self.assertEqual(data["name"], first.name)

    def test_single_mandate_with_an_unrelated_form_iban_is_still_none(self):
        self._mandate()

        self.assertIsNone(self._call(iban=UNRELATED_IBAN))
