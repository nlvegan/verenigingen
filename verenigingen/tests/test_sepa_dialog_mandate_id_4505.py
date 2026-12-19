"""#4505: the desk "create SEPA mandate" dialog sends NO mandate id; the #4031 allocator assigns it.

Maintainer ruling (2026-12-18): `create_and_link_mandate_enhanced` (the endpoint behind the
dialog) accepts an empty `mandate_id`, and the id then comes from the one locked allocator
(`sepa_mandate_naming_pattern`), not from the client. It used to refuse an empty id with
"Mandate ID is required", which is why the dialog pre-filled a client-built retired-format id.

The tests drive the REAL endpoint. The expected id shape is DERIVED from the pattern the test
writes into the settings, never hardcoded.
"""

import re

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.services.sepa_mandate_identity_service import (
    sepa_mandate_identity_service,
)

SETTINGS = "Verenigingen Payments Settings"


def _shape_of_pattern_4505(pattern):
    """Regex for ids the allocator builds from `<literal prefix>.####` (counter of 4+ digits)."""
    prefix, hashes = pattern.rsplit(".", 1)
    assert set(hashes) == {"#"}, pattern
    return re.compile("^" + re.escape(prefix) + r"\d{%d,}$" % len(hashes))


class TestDialogMandateIdComesFromAllocator4505(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.tag = frappe.generate_hash(length=6).upper()
        # A prefix no other test or site data uses, so the shape cannot match by accident.
        self.pattern = f"DLG{self.tag}-.####"
        self._old_pattern = frappe.db.get_single_value(SETTINGS, "sepa_mandate_naming_pattern")
        frappe.db.set_value(SETTINGS, None, "sepa_mandate_naming_pattern", self.pattern, update_modified=False)
        frappe.clear_cache(doctype=SETTINGS)
        sepa_mandate_identity_service.clear_settings_cache()
        self.member = self.create_test_member(
            first_name="Dialog",
            last_name="Four505",
            email=f"dialog.4505.{frappe.generate_hash(length=8)}@example.com",
        )

    def tearDown(self):
        frappe.db.set_value(
            SETTINGS, None, "sepa_mandate_naming_pattern", self._old_pattern, update_modified=False
        )
        frappe.clear_cache(doctype=SETTINGS)
        sepa_mandate_identity_service.clear_settings_cache()
        super().tearDown()

    def _create_via_endpoint_4505(self, **overrides):
        from verenigingen.api.member.sepa_api import create_and_link_mandate_enhanced

        kwargs = dict(
            member=self.member.name,
            iban=self._get_test_iban(),
            account_holder_name="Dialog Four505",
            mandate_type="Recurring",
            used_for_memberships=1,
        )
        kwargs.update(overrides)
        return create_and_link_mandate_enhanced(**kwargs)

    def test_empty_mandate_id_is_assigned_by_the_allocator(self):
        result = self._create_via_endpoint_4505(mandate_id="")
        self.assertTrue(result.get("success"), result)
        self.track_doc("SEPA Mandate", result["mandate_name"])
        shape = _shape_of_pattern_4505(self.pattern)
        self.assertRegex(result["mandate_id"], shape)
        # The id in the response is the one stored on the row the member is linked to.
        row = frappe.db.get_value("SEPA Mandate", result["mandate_name"], ["mandate_id", "status"], as_dict=1)
        self.assertEqual(row.mandate_id, result["mandate_id"])
        self.assertEqual(row.status, "Active")

    def test_omitted_and_blank_ids_behave_like_empty(self):
        shape = _shape_of_pattern_4505(self.pattern)
        ids = []
        for blank in (None, "   "):
            result = self._create_via_endpoint_4505(mandate_id=blank)
            self.assertTrue(result.get("success"), (blank, result))
            self.track_doc("SEPA Mandate", result["mandate_name"])
            self.assertRegex(result["mandate_id"], shape)
            ids.append(result["mandate_id"])
        self.assertEqual(len(set(ids)), 2, ids)

    def test_two_empty_id_creations_continue_one_counter(self):
        first = self._create_via_endpoint_4505(mandate_id="")
        second = self._create_via_endpoint_4505(mandate_id="")
        for result in (first, second):
            self.assertTrue(result.get("success"), result)
            self.track_doc("SEPA Mandate", result["mandate_name"])
        counters = [int(r["mandate_id"].rsplit("-", 1)[1]) for r in (first, second)]
        self.assertEqual(counters[1], counters[0] + 1, counters)

    def test_control_a_supplied_id_is_still_honoured(self):
        supplied = f"SUPPLIED-{self.tag}"
        result = self._create_via_endpoint_4505(mandate_id=supplied)
        self.assertTrue(result.get("success"), result)
        self.track_doc("SEPA Mandate", result["mandate_name"])
        self.assertEqual(result["mandate_id"], supplied)

    def test_control_a_duplicate_supplied_id_is_still_refused(self):
        supplied = f"DUPLICATE-{self.tag}"
        first = self._create_via_endpoint_4505(mandate_id=supplied)
        self.assertTrue(first.get("success"), first)
        self.track_doc("SEPA Mandate", first["mandate_name"])
        other_iban = "NL20INGB0001234567"
        second = self._create_via_endpoint_4505(mandate_id=supplied, iban=other_iban)
        self.assertFalse(second.get("success"), second)
        self.assertIn("already exists", second.get("error", ""))

    def test_control_empty_id_does_not_skip_the_other_required_fields(self):
        no_iban = self._create_via_endpoint_4505(mandate_id="", iban="")
        self.assertFalse(no_iban.get("success"))
        self.assertIn("IBAN is required", no_iban.get("error", ""))
        no_holder = self._create_via_endpoint_4505(mandate_id="", account_holder_name="")
        self.assertFalse(no_holder.get("success"))
        self.assertIn("Account holder name is required", no_holder.get("error", ""))
