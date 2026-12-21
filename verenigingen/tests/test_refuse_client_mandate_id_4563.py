"""#4563: a caller-supplied ``mandate_id`` is REFUSED on the two whitelisted create endpoints.

Maintainer ruling (2026-12-19): the #4031 allocator is the only source of mandate ids.
`create_and_link_mandate_enhanced` and `create_mandate_api` used to accept a client id
(uniqueness-checked, no format check). Both now refuse a non-empty id with the SAME message,
after the member-ownership check, and create nothing. An empty/blank/omitted id stays the
normal case and gets an allocator id.
"""

import frappe

from verenigingen.api.member.sepa_api import create_and_link_mandate_enhanced
from verenigingen.services.payment.sepa_mandate_manager import create_mandate_api
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin

IBAN = "NL91ABNA0417164300"


def _error_text(result):
    """The refusal message of either endpoint's native failure shape."""
    if "error" in result and isinstance(result["error"], dict):
        return result["error"].get("message", "")
    return str(result.get("error", ""))


class TestRefuseClientMandateId4563(MemberOwnershipProbeMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.tag = frappe.generate_hash(length=6).upper()
        self.chosen = f"X-CHOSEN-{self.tag}"
        self.member = self.create_test_member(first_name="Refuse", last_name="Chosen")
        self.staff = self._staff_user()

    def _legacy(self, **kw):
        args = dict(member=self.member.name, iban=IBAN, account_holder_name="Refuse Chosen")
        args.update(kw)
        return create_and_link_mandate_enhanced(**args)

    def _api(self, **kw):
        args = dict(member=self.member.name, iban=IBAN, account_holder_name="Refuse Chosen")
        args.update(kw)
        return create_mandate_api(**args)

    def _rows_with_chosen_id(self):
        return frappe.get_all("SEPA Mandate", filters={"mandate_id": self.chosen}, pluck="name") + (
            frappe.get_all("SEPA Mandate", filters={"name": self.chosen}, pluck="name")
        )

    def _assert_refused(self, result):
        self.assertFalse(result.get("success"), result)
        self.assertIn("allocator", _error_text(result).lower(), result)
        self.assertEqual(self._rows_with_chosen_id(), [])
        self.assertFalse(frappe.db.exists("SEPA Mandate", {"member": self.member.name}))

    def test_legacy_endpoint_refuses_a_supplied_id(self):
        with self.set_user(self.staff):
            self._assert_refused(self._legacy(mandate_id=self.chosen))

    def test_api_endpoint_refuses_a_supplied_id(self):
        with self.set_user(self.staff):
            self._assert_refused(self._api(mandate_id=self.chosen))

    def test_both_endpoints_refuse_with_the_same_message(self):
        with self.set_user(self.staff):
            legacy = _error_text(self._legacy(mandate_id=self.chosen))
            api = _error_text(self._api(mandate_id=self.chosen))
        self.assertTrue(legacy)
        self.assertEqual(legacy, api)

    def test_api_ownership_check_still_comes_first(self):
        """A foreign caller gets the ownership refusal, not the mandate-id one (#1328 oracle)."""
        attacker, _m = self._plain_member_linked_user("RefuseChosenAttacker")
        with self.set_user(attacker):
            with self._bypass_tier_gate():
                with self.assertRaises(frappe.PermissionError):
                    self._api(mandate_id=self.chosen)

    def test_control_no_id_succeeds_with_an_allocator_id_on_both(self):
        with self.set_user(self.staff):
            api = self._api()
        self.assertTrue(api.get("success"), api)
        api_row = frappe.get_all("SEPA Mandate", filters={"member": self.member.name}, fields=["name", "mandate_id"])
        self.assertEqual(len(api_row), 1)
        self.assertNotEqual(api_row[0].mandate_id, self.chosen)
        self.track_doc("SEPA Mandate", api_row[0].name)

        with self.set_user(self.staff):
            legacy = self._legacy(mandate_id="  ", iban="NL20INGB0001234567")
        self.assertTrue(legacy.get("success"), legacy)
        self.track_doc("SEPA Mandate", legacy["mandate_name"])
        self.assertTrue(legacy["mandate_id"])
        self.assertNotEqual(legacy["mandate_id"], api_row[0].mandate_id)
