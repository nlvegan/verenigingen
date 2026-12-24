"""#4802: a mandate signed for a donation is for donations, not for memberships.

``SEPA Mandate.used_for_memberships`` defaults to 1, so the gateway has to set both marks. Without that,
a member with an Active membership mandate could not donate by SEPA at all, and a member without one got a
donation mandate that dues collection would pick up.

Driven through the real donation form request (``frappe.handler.execute_cmd``) in the session of the member
or of a Guest. One stand-in: ``PaymentHook._get_sepa_config``, because availability depends on site payment
settings.
"""

import secrets
from unittest.mock import patch

import frappe
from frappe.handler import execute_cmd
from frappe.utils import today
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.api.member.sepa_api import setup_sepa_direct_debit
from verenigingen.services.payment import sepa_mandate_consent as consent_module
from verenigingen.services.payment.sepa_mandate_consent import hash_consent_text
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.portal_self_service_mixin import PortalSelfServiceTestMixin
from verenigingen.utils.validation.iban_validator import generate_test_iban, normalize_iban
from verenigingen.verenigingen.doctype.member.mixins.sepa_mixin import check_sepa_mandate_discrepancies
from verenigingen.verenigingen_payments.hooks import PaymentHook
from verenigingen.verenigingen_payments.utils.mandate_candidates import unambiguous_active_mandate

DUES_IBAN = generate_test_iban("RABO", "0123456789")
OLD_DUES_IBAN = generate_test_iban("INGB", "0987654321")
GIFT_IBAN = generate_test_iban("TEST", "0000000002")
NEW_IBAN = generate_test_iban("TEST", "0000000003")
MARKS = ["used_for_memberships", "used_for_donations", "used_for_other"]


class TestDonationMandatePurpose4802(PortalSelfServiceTestMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(birth_date="1990-01-01")
        self.user = self._link_member_to_user(self.member)
        self.holder = f"Purpose Donor {frappe.generate_hash(length=6)}"
        patcher = patch.object(PaymentHook, "_get_sepa_config", return_value={"available": True})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _linked_donor_4802(self):
        return self.create_test_donor(
            donor_name=self.holder, donor_email=self.user.name, member=self.member.name
        )

    def _mandate_4802(self, memberships, donations, iban=GIFT_IBAN):
        doc = frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "member": self.member.name,
                "account_holder_name": self.holder,
                "iban": iban,
                "sign_date": today(),
                "status": "Active",
                "is_active": 1,
                "mandate_type": "RCUR",
                "used_for_memberships": memberships,
                "used_for_donations": donations,
            }
        )
        doc.insert()
        return doc

    def _donate_4802(self, user, email):
        """Post the donation form; return the mandate its donation is linked to."""
        previous = {key: getattr(frappe.local, key, None) for key in ("request", "request_ip")}
        ip = f"10.{secrets.randbelow(256)}.{secrets.randbelow(256)}.{1 + secrets.randbelow(254)}"
        frappe.local.request_ip = ip
        frappe.local.request = Request(
            EnvironBuilder(method="POST", environ_overrides={"REMOTE_ADDR": ip}).get_environ()
        )
        form = frappe._dict(
            donor_name=self.holder,
            donor_email=email,
            amount=15,
            payment_method="SEPA Direct Debit",
            donor_iban=NEW_IBAN,
            **self._consent_4802("sepa_consent", "sepa_consent_text_hash"),
        )
        try:
            with self._as_user(user):
                frappe.local.form_dict = form  # after the switch: set_user empties it
                result = execute_cmd("verenigingen.templates.pages.donate.submit_donation")
        finally:
            for key, value in previous.items():
                setattr(frappe.local, key, value)
        self.assertTrue(result["success"], result)
        name = frappe.db.get_value("Donation", result["donation_id"], "sepa_mandate")
        self.assertTrue(name, "the donation has no mandate")
        return frappe.db.get_value("SEPA Mandate", name, ["name", "status", "member", "iban", *MARKS], as_dict=True)

    def _consent_4802(self, flag, text_hash):
        return {flag: True, text_hash: hash_consent_text(consent_module.get_mandate_consent_text())}

    def _assert_donations_only(self, mandate):
        self.assertEqual({mark: mandate[mark] for mark in MARKS}, dict(zip(MARKS, (0, 1, 0))))

    def _status_4802(self, name):
        return frappe.db.get_value("SEPA Mandate", name, "status")

    def _collected_under(self, purpose):
        choice = unambiguous_active_mandate(self.member.name, "Test 4802", purpose=purpose)
        return choice.mandate.name if choice else None

    def test_a_member_with_both_mandates_can_donate(self):
        """The reported case: the donation mandate is replaced, the membership mandate is left alone."""
        self._linked_donor_4802()
        membership = self._mandate_4802(memberships=1, donations=0, iban=DUES_IBAN)
        donation = self._mandate_4802(memberships=0, donations=1)
        new = self._donate_4802(self.user.name, self.user.name)
        self._assert_donations_only(new)
        self.assertEqual((new.member, new.status), (self.member.name, "Active"))
        self.assertEqual(normalize_iban(new.iban), NEW_IBAN)
        self.assertEqual(self._status_4802(donation.name), "Cancelled")
        self.assertEqual(self._status_4802(membership.name), "Active")
        self.assertEqual(self._collected_under("used_for_memberships"), membership.name)
        self.assertEqual(self._collected_under("used_for_donations"), new.name)

    def test_a_member_with_only_a_membership_mandate_can_donate(self):
        self._linked_donor_4802()
        membership = self._mandate_4802(memberships=1, donations=0, iban=DUES_IBAN)
        new = self._donate_4802(self.user.name, self.user.name)
        self._assert_donations_only(new)
        self.assertEqual(self._collected_under("used_for_memberships"), membership.name)

    def test_dues_are_not_collected_on_a_donation_mandate(self):
        """A member who pays dues another way and donates by SEPA must not be debited for dues."""
        self._linked_donor_4802()
        new = self._donate_4802(self.user.name, self.user.name)
        self._assert_donations_only(new)
        self.assertEqual(new.member, self.member.name)
        self.assertIsNone(self._collected_under("used_for_memberships"))

    def test_a_donor_who_is_not_a_member_gets_a_donations_mandate(self):
        email = f"donor4802.{frappe.generate_hash(length=6)}@example.com"
        new = self._donate_4802("Guest", email)
        self._assert_donations_only(new)
        self.assertFalse(new.member)

    def test_setting_up_dues_afterwards_leaves_the_donation_mandate_alone(self):
        """The other way round, on the same account: the donation mandate must not pass for a membership one."""
        self._linked_donor_4802()
        donation = self._donate_4802(self.user.name, self.user.name)
        with self._as_user(self.user.name):
            result = setup_sepa_direct_debit(
                iban=NEW_IBAN,
                account_holder_name=self.holder,
                **self._consent_4802("consent", "consent_text_hash"),
            )
        self.assertTrue(result["success"], result)
        self.assertIn("mandate_name", result, "no membership mandate was created")
        marks = frappe.db.get_value("SEPA Mandate", result["mandate_name"], MARKS)
        self.assertEqual(tuple(marks), (1, 0, 0))
        self.assertEqual(self._collected_under("used_for_donations"), donation.name)

    def test_replacing_a_mandate_that_is_for_both_keeps_both(self):
        """A replacement must not end the dues silently (#584), so it keeps both marks.

        Most of these mandates were not chosen by anyone: before #4802 the donation form stored one for a
        member without a membership mandate. Staff can also tick both purposes. The dues move to the IBAN of
        the donation; that is the existing behaviour, pinned here and not judged.
        """
        self._linked_donor_4802()
        both = self._mandate_4802(memberships=1, donations=1)
        new = self._donate_4802(self.user.name, self.user.name)
        self.assertEqual((new.used_for_memberships, new.used_for_donations), (1, 1))
        self.assertEqual(normalize_iban(new.iban), NEW_IBAN)
        self.assertEqual(self._collected_under("used_for_memberships"), new.name)
        self.assertEqual(self._status_4802(both.name), "Cancelled")

    def test_a_second_donation_mandate_is_refused_naming_donations(self):
        self._mandate_4802(memberships=1, donations=0, iban=DUES_IBAN)
        existing = self._mandate_4802(memberships=0, donations=1)
        with self.assertRaises(frappe.ValidationError) as refused:
            self._mandate_4802(memberships=0, donations=1)
        self.assertIn(
            f"already has an active SEPA mandate for donations: {existing.mandate_id} (IBAN {existing.iban})",
            str(refused.exception),
        )

    # ---- the daily discrepancy job compares mandates with Member.iban ----

    def _pays_dues_by_sepa_4802(self, iban, account_name=None):
        member = frappe.get_doc("Member", self.member.name)
        member.payment_method = "SEPA Direct Debit"
        member.iban = iban
        member.bank_account_name = account_name or self.holder
        member.save()

    def _run_daily_job_4802(self):
        """The scheduled function itself; returns what it reported about this member, per list."""
        results = check_sepa_mandate_discrepancies()
        self.assertNotIn("error", results)
        return {
            key: [row for row in rows if row.get("member") == self.member.name]
            for key, rows in results.items()
            if isinstance(rows, list)
        }

    def test_the_daily_job_leaves_a_donation_from_another_account_alone(self):
        self._linked_donor_4802()
        self._pays_dues_by_sepa_4802(DUES_IBAN)
        membership = self._mandate_4802(memberships=1, donations=0, iban=DUES_IBAN)
        donation = self._donate_4802(self.user.name, self.user.name)
        reported = self._run_daily_job_4802()
        self.assertEqual(self._status_4802(donation.name), "Active")
        self.assertEqual(self._status_4802(membership.name), "Active")
        self.assertEqual({key: rows for key, rows in reported.items() if rows}, {})

    def test_the_daily_job_still_cancels_a_membership_mandate_on_an_old_iban(self):
        self._pays_dues_by_sepa_4802(DUES_IBAN)
        membership = self._mandate_4802(memberships=1, donations=0, iban=OLD_DUES_IBAN)
        donation = self._mandate_4802(memberships=0, donations=1)
        reported = self._run_daily_job_4802()
        self.assertEqual(self._status_4802(membership.name), "Cancelled")
        self.assertEqual(self._status_4802(donation.name), "Active")
        self.assertEqual([row["mandate_id"] for row in reported["auto_fixed"]], [membership.mandate_id])

    def test_the_daily_job_still_cancels_a_mandate_for_both_on_an_old_iban(self):
        self._pays_dues_by_sepa_4802(DUES_IBAN)
        both = self._mandate_4802(memberships=1, donations=1, iban=OLD_DUES_IBAN)
        self._run_daily_job_4802()
        self.assertEqual(self._status_4802(both.name), "Cancelled")

    def test_the_daily_job_still_reports_a_missing_membership_mandate(self):
        self._pays_dues_by_sepa_4802(DUES_IBAN)
        donation = self._mandate_4802(memberships=0, donations=1)
        reported = self._run_daily_job_4802()
        self.assertEqual(len(reported["missing_mandates"]), 1)
        self.assertEqual(self._status_4802(donation.name), "Active")

    def test_the_daily_job_still_checks_the_account_holder_of_a_donation_mandate(self):
        """A difference in punctuation only is corrected, as before; only the IBAN part is skipped."""
        self.holder = "OBrien"
        self._pays_dues_by_sepa_4802(DUES_IBAN, account_name="O'Brien")
        donation = self._mandate_4802(memberships=0, donations=1)
        self._run_daily_job_4802()
        self.assertEqual(
            frappe.db.get_value("SEPA Mandate", donation.name, ["status", "account_holder_name"]),
            ("Active", "O'Brien"),
        )
