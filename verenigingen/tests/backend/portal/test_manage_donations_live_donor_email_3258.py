"""#3258: the member-session cancel/update ownership check follows the #2183 rule.

``manage_donations.cancel_recurring_donation`` / ``update_recurring_donation`` used to compare the
``Donation.donor_email`` fetch_from SNAPSHOT to ``member.email``, case-sensitively and unstripped. The
maintainer ruled (2026-11-25) that ownership is the LIVE ``Donor.donor_email``, stripped and
lower-cased, the one rule ``reference_ownership._donation_owner_email`` already implements.

Probe shortcuts, stated: the owner's address change is driven by the real writer for the Donor
(``Donor.save``) but ``Member.email`` is moved with ``db_set`` (no member email-change flow was run).
Callers are real Member users with no Administrator access.
"""

import re

import frappe
from frappe.database.database import Database
from frappe.utils import today

from verenigingen.templates.pages.manage_donations import (
    cancel_recurring_donation,
    update_recurring_donation,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

_ENDPOINTS = {
    "cancel": (cancel_recurring_donation, {}),
    "update": (update_recurring_donation, {"new_amount": 31.0}),
}


class TestManageDonationsLiveDonorEmail3258(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._form_dict = frappe.form_dict
        self._dev_mode = frappe.conf.get("developer_mode")
        frappe.conf["developer_mode"] = 1  # the security framework gates on it; CI has it off
        tag = frappe.generate_hash()[:8]
        self.old_email = f"own3258-{tag}@example.com"
        self.owner_member = self.create_test_member(
            first_name="Own", last_name="Three", email=self.old_email, birth_date="1990-01-01"
        )
        self.old_email = self.owner_member.email
        self.owner_user = self._user_3258(self.old_email)
        self.owner_member.db_set("user", self.owner_user)
        self.donor = self.create_test_donor(donor_email=self.old_email)
        self.donation = self._donation_3258()
        self.stranger_member = self.create_test_member(
            first_name="Str", last_name="Anger", email=f"str3258-{tag}@example.com", birth_date="1991-01-01"
        )
        self.stranger_user = self._user_3258(self.stranger_member.email)
        self.stranger_member.db_set("user", self.stranger_user)

    def tearDown(self):
        frappe.form_dict = self._form_dict
        if self._dev_mode is None:
            frappe.conf.pop("developer_mode", None)
        else:
            frappe.conf["developer_mode"] = self._dev_mode
        super().tearDown()

    def _user_3258(self, email):
        if not frappe.db.exists("User", email):
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": email,
                    "first_name": "Probe",
                    "send_welcome_email": 0,
                    "roles": [{"role": "Verenigingen Member"}],
                }
            ).insert()
        return email

    def _donation_3258(self):
        doc = frappe.get_doc(
            {
                "doctype": "Donation",
                "donor": self.donor.name,
                "donation_date": today(),
                "amount": 25.0,
                "mode_of_payment": "Credit Card",
                "status": "Recurring",
                "recurring_frequency": "Monthly",
                "donation_purpose_type": "General",
                "paid": 0,
            }
        )
        doc.insert()
        return doc

    def _change_owner_address_3258(self):
        """The donor moves to a new address: Donor.save (real writer) + the member's own email."""
        self.new_email = f"new3258-{frappe.generate_hash()[:8]}@example.com"
        self.donor.reload()
        self.donor.donor_email = self.new_email
        self.donor.flags.ignore_customer_sync = True
        self.donor.save()
        self.owner_member.db_set("email", self.new_email)
        self.assertEqual(
            frappe.db.get_value("Donation", self.donation.name, "donor_email"),
            self.old_email,
            "precondition: the Donation snapshot must still hold the OLD address",
        )

    def _make_stranger_hold_old_address_3258(self):
        self.stranger_member.db_set("email", self.old_email)

    def _call_3258(self, user, endpoint, donation_id):
        fn, extra = _ENDPOINTS[endpoint]
        with self.as_user(user):
            frappe.form_dict = frappe._dict({"donation_id": donation_id, **extra})
            try:
                return fn()
            finally:
                frappe.form_dict = frappe._dict()

    def _error_log_names_3258(self):
        return {r[0] for r in frappe.db.sql("select name from `tabError Log`")}

    def _observe_3258(self, user, endpoint, donation_id):
        """Everything a caller (or the response envelope) could compare, per call."""
        counter = {"n": 0}
        real_sql = Database.sql

        def counting(db, *a, **kw):
            counter["n"] += 1
            return real_sql(db, *a, **kw)

        before_logs = self._error_log_names_3258()
        mark = len(frappe.local.message_log)
        raised = None
        result = None
        from unittest.mock import patch

        with patch.object(Database, "sql", counting):
            try:
                result = self._call_3258(user, endpoint, donation_id)
            except Exception as e:  # noqa: BLE001 - the exception type/message IS the observation
                raised = (type(e).__name__, str(e))
        # __frappe_exc_id is a per-raise random id, not a channel a caller can compare.
        messages = [
            re.sub(r"'__frappe_exc_id': '[0-9a-f]+'", "'__frappe_exc_id': <ID>", str(m))
            for m in frappe.local.message_log[mark:]
        ]
        del frappe.local.message_log[mark:]
        new_logs = self._error_log_names_3258() - before_logs
        return {
            "raised": raised,
            "result": result,
            "messages": messages,
            "error_logs": len(new_logs),
            "queries": counter["n"],
        }

    # ----- the refusal is not an existence oracle ---------------------------------

    def test_unknown_and_not_owned_donation_are_refused_identically(self):
        unknown = "DON-NOPE-3258"
        for endpoint in _ENDPOINTS:
            with self.subTest(endpoint=endpoint):
                self._observe_3258(self.stranger_user, endpoint, unknown)  # warm caches
                self._observe_3258(self.stranger_user, endpoint, self.donation.name)
                a = self._observe_3258(self.stranger_user, endpoint, unknown)
                b = self._observe_3258(self.stranger_user, endpoint, self.donation.name)
                self.assertIsNotNone(a["raised"], "a stranger must be refused")
                self.assertEqual(a, b)
                self.assertIn("only", a["raised"][1])

    def test_a_refused_stranger_changes_nothing(self):
        for endpoint in _ENDPOINTS:
            self._observe_3258(self.stranger_user, endpoint, self.donation.name)
        self.donation.reload()
        self.assertEqual(self.donation.amount, 25.0)
        self.assertFalse(self.donation.recurring_cancelled_date)

    # ----- the live-Donor rule ------------------------------------------------------

    def test_owner_whose_donor_email_changed_can_still_act(self):
        """CONTROL: the snapshot is stale, the live Donor email matches the member."""
        self._change_owner_address_3258()
        res = self._observe_3258(self.owner_user, "update", self.donation.name)
        self.assertIsNone(res["raised"], f"the owner must not be locked out: {res}")
        self.assertEqual(res["result"].get("status"), "success", res)
        self.donation.reload()
        self.assertEqual(self.donation.amount, 31.0)
        res = self._observe_3258(self.owner_user, "cancel", self.donation.name)
        self.assertIsNone(res["raised"], f"the owner must not be locked out: {res}")

    def test_member_holding_the_old_address_cannot_act(self):
        """A member who inherits the donor's abandoned address matched the snapshot; not any more."""
        # One donation per endpoint, created BEFORE the address change so each snapshot is the OLD
        # address (a donation made after the change would snapshot the new one and the old-address
        # holder could never match it). Separate rows: a cancel that wrongly succeeds would
        # otherwise make the update refuse for an unrelated reason (already cancelled).
        donations = {endpoint: self._donation_3258() for endpoint in _ENDPOINTS}
        self._change_owner_address_3258()
        self._make_stranger_hold_old_address_3258()
        for endpoint, donation in donations.items():
            with self.subTest(endpoint=endpoint):
                self.assertEqual(
                    frappe.db.get_value("Donation", donation.name, "donor_email"),
                    self.old_email,
                    "precondition: the snapshot must hold the address the stranger now holds",
                )
                res = self._observe_3258(self.stranger_user, endpoint, donation.name)
                self.assertIsNotNone(res["raised"], f"the old-address holder must be refused: {res}")
                donation.reload()
                self.assertEqual(donation.amount, 25.0)
                self.assertFalse(donation.recurring_cancelled_date)

    def test_case_and_padding_of_the_member_email_do_not_lock_the_owner_out(self):
        self.owner_member.db_set("email", f"  {self.old_email.upper()} ")
        res = self._observe_3258(self.owner_user, "update", self.donation.name)
        self.assertIsNone(res["raised"], f"normalisation must apply to the member side: {res}")

    def test_blank_emails_never_match(self):
        """'' == '' must not grant ownership: a member with no email vs a Donor with none."""
        self.owner_member.db_set("email", "")
        for donation_id in (self.donation.name, "DON-NOPE-3258"):
            with self.subTest(donation_id=donation_id):
                res = self._observe_3258(self.owner_user, "update", donation_id)
                # The ownership refusal specifically: an unknown id has no owner email ("") and
                # must not "match" the blank member email and fall through to a DoesNotExist.
                self.assertEqual(res["raised"], ("ValidationError", "You can only update your own donations"))
