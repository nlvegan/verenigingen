"""
#2300 (ruled 2026-12-04: refuse): ``link_donation_to_agreement`` must not let a caller
holding only the escalation role Verenigingen Staff link a donation. The persona that clears
the endpoint's CRITICAL gate while holding Staff (and no Donation write) is the role profile
"Verenigingen National Board Member" (a bare "Verenigingen Staff" profile is denied by the
gate, rule_7_deny, before the function body runs). ``secure_document_operation`` defaults to ``allow_system_user=True``,
which let a Staff caller (no write on Donation) save the Donation as the system user.
The Donation side must refuse BEFORE anything is written, and an unknown donation must be
indistinguishable from a forbidden one.

Usage:
    bench --site test_site_18 run-tests --app verenigingen \
        --module verenigingen.tests.api.test_link_donation_refuses_staff_2300
"""

from unittest import mock

import frappe

from verenigingen.api.periodic_donation_operations import link_donation_to_agreement
from verenigingen.setup.role_profile_setup import assign_role_profile_to_user
from verenigingen.tests.fixtures.dutch_validation_helpers import generate_valid_bsn
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.doctype.donation.donation import Donation


class TestLinkDonationRefusesStaff2300(VereningingenTestCase):
    def _fixture_pair(self):
        donor = self.create_test_donor(anbi_consent=1, bsn_citizen_service_number=generate_valid_bsn())
        agreement = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")
        donation = self.create_test_donation(donor=donor.name, amount=10.0, paid=1)
        return donation.name, agreement.name

    def _escalating_user(self):
        user = self.create_test_user(
            f"link2300-{frappe.generate_hash(length=6)}0@example.com", roles=["Employee"]
        ).name
        assign_role_profile_to_user(user, "Verenigingen National Board Member")
        return user

    def _call_as(self, user, donation, agreement):
        with self.set_user(user):
            self.expectErrorLog("Donation Linking Error")
            return link_donation_to_agreement(donation=donation, agreement=agreement)

    def test_staff_is_refused_and_nothing_is_written(self):
        donation, agreement = self._fixture_pair()
        user = self._escalating_user()
        with self.set_user(user):
            self.assertFalse(frappe.has_permission("Donation", "write"), "fixture: Staff cannot write")

        with mock.patch.object(Donation, "save", autospec=True, side_effect=Donation.save) as donation_save:
            result = self._call_as(user, donation, agreement)

        self.assertIs(result["success"], False, result)
        # The refusal must come BEFORE any write is attempted. The #2281 savepoint already
        # undoes a Donation save whose agreement half is refused, so the persisted state alone
        # cannot tell "never written" from "written then rolled back".
        donation_save.assert_not_called()
        self.assertIsNone(frappe.db.get_value("Donation", donation, "periodic_donation_agreement"))
        self.assertEqual(
            frappe.db.count("Periodic Donation Agreement Item", {"parent": agreement, "donation": donation}),
            0,
        )

    def test_control_a_caller_with_write_still_links_both_sides(self):
        donation, agreement = self._fixture_pair()
        user = self.create_test_user(
            f"link2300-{frappe.generate_hash(length=6)}1@example.com", roles=["Employee"]
        ).name
        assign_role_profile_to_user(user, "Verenigingen Administrator")
        with self.set_user(user):
            self.assertTrue(frappe.has_permission("Donation", "write"), "fixture: control can write")
            result = link_donation_to_agreement(donation=donation, agreement=agreement)

        self.assertIs(result["success"], True, result)
        self.assertEqual(
            frappe.db.get_value("Donation", donation, "periodic_donation_agreement"), agreement
        )
        self.assertEqual(
            frappe.db.count("Periodic Donation Agreement Item", {"parent": agreement, "donation": donation}),
            1,
        )

    def test_unknown_and_forbidden_donation_are_indistinguishable(self):
        donation, agreement = self._fixture_pair()
        user = self._escalating_user()
        unknown = f"DON-NOPE-{frappe.generate_hash(length=8)}"

        forbidden_result = self._call_as(user, donation, agreement)
        unknown_result = self._call_as(user, unknown, agreement)

        self.assertIs(forbidden_result["success"], False, forbidden_result)
        self.assertIs(unknown_result["success"], False, unknown_result)
        # Compare the refusal itself; the envelope also carries a per-call timestamp.
        self.assertEqual(forbidden_result["error"], unknown_result["error"])
