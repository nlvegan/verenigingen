"""#3252: SEPAGateway._create_sepa_mandate cancels the member's Active donation mandate
BEFORE inserting the replacement (deliberate, #584). A failed insert must not leave the
member with no Active mandate.

Real Member, Donor, Donation and SEPA Mandate rows; the real gateway method. The fault is
real, not injected: an IBAN with a wrong checksum is rejected by SEPAMandate.validate_iban
at insert time. Run as Administrator (staff), so secure_document_operation reaches the
insert rather than refusing the caller first. Consent is supplied the way the form does
(#2423), since the gateway refuses to build a mandate without it. The one stand-in is the
deadlock test, which patches save_as_system_user to raise QueryDeadlockError (a real 1213
needs two contending connections).
"""

from unittest.mock import patch

import frappe

from verenigingen.services.payment import sepa_mandate_consent as consent_module
from verenigingen.services.payment.sepa_mandate_consent import hash_consent_text
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.validation.iban_validator import generate_test_iban
from verenigingen.verenigingen_payments.utils import payment_gateways as pg

BAD_IBAN = "NL00RABO0000000000"


class TestCreateSepaMandateCancelInsertSavepoint(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(birth_date="1990-01-01")
        self.donor = self.create_test_donor(donor_name="Savepoint Donor", member=self.member.name)
        self.donation = self.create_test_donation(
            donor=self.donor.name, amount=15.0, mode_of_payment="SEPA Direct Debit", paid=0
        )
        self.old = self._active_mandate(used_for_donations=1, used_for_memberships=0)

    def _active_mandate(self, **purposes):
        doc = frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "member": self.member.name,
                "account_holder_name": "Old Holder",
                "iban": generate_test_iban("TEST"),
                "sign_date": frappe.utils.today(),
                "status": "Active",
                "is_active": 1,
                "mandate_type": "RCUR",
                **purposes,
            }
        )
        doc.insert()
        return doc

    def _status(self, name):
        return frappe.db.get_value("SEPA Mandate", name, "status")

    def _create(self, iban):
        return pg.SEPAGateway()._create_sepa_mandate(
            self.donation,
            iban,
            {
                "donor_iban": iban,
                "donor_name": "Savepoint Donor",
                "sepa_consent": True,
                "sepa_consent_text_hash": hash_consent_text(consent_module.get_mandate_consent_text()),
            },
        )

    def test_failed_insert_leaves_the_previous_mandate_active(self):
        self.expectErrorLog("SEPA Gateway Error")
        self.assertEqual(self._status(self.old.name), "Active")
        self.assertIsNone(self._create(BAD_IBAN))
        self.assertEqual(self._status(self.old.name), "Active")
        active = frappe.get_all(
            "SEPA Mandate", filters={"member": self.member.name, "status": "Active"}, pluck="name"
        )
        self.assertEqual(active, [self.old.name])

    def test_successful_insert_still_supersedes_the_previous_mandate(self):
        created = self._create(generate_test_iban("TEST"))
        self.assertTrue(created)
        self.assertEqual(self._status(self.old.name), "Cancelled")
        self.assertEqual(self._status(created.name), "Active")
        self.assertTrue(frappe.db.get_value("SEPA Mandate", created.name, "used_for_donations"))

    def test_membership_only_mandate_is_untouched_by_a_failed_donation_insert(self):
        self.expectErrorLog("SEPA Gateway Error")
        frappe.db.set_value("SEPA Mandate", self.old.name, "status", "Cancelled")
        membership = self._active_mandate(used_for_memberships=1, used_for_donations=0)
        self._create(BAD_IBAN)
        self.assertEqual(self._status(membership.name), "Active")

    def test_a_deadlock_during_the_insert_propagates_and_is_not_masked(self):
        err = frappe.QueryDeadlockError("Deadlock found when trying to get lock")
        with patch.object(pg, "save_as_system_user", side_effect=err):
            with self.assertRaises(frappe.QueryDeadlockError):
                self._create(generate_test_iban("TEST"))
