"""
Tests for donation portal behavior - proper test class version

This tests the specific functions in manage_donations.py that interact with the donation portal:
- cancel_recurring_donation
- update_recurring_donation_amount

Converted from script-style test to proper unittest with Enhanced Test Factory.
"""

import frappe
# unittest.TestCase import removed - using EnhancedTestCase
from frappe.utils import today, now_datetime
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.clock_race import assert_written_today


class TestDonationPortalBehavior(EnhancedTestCase):
    """Test donation portal behavior using Enhanced Test Factory"""

    def setUp(self):
        """Set up test data using Enhanced Test Factory.

        The portal endpoints (manage_donations.update_recurring_donation /
        cancel_recurring_donation) authorise by matching the logged-in Member's
        email against the Donation's donor_email, and read their parameters from
        frappe.form_dict. So we need: a Member with a real User, a Donor whose
        email equals that Member's email, and a Recurring-status Donation linked
        to that Donor. The endpoints are then invoked as the Member's user with
        the parameters placed in form_dict (mirroring a real portal request).
        """
        super().setUp()

        # cancel_recurring_donation is gated to the DEVELOPMENT environment by the
        # API security framework (reads frappe.conf.developer_mode). A sibling test
        # in the same shard can leave that shared flag toggled off, making the gate
        # raise "Function not available in production environment". Force it on
        # (save/restore the raw key — frappe.conf is a frappe._dict).
        self._original_dev_mode = frappe.conf.get("developer_mode")
        frappe.conf["developer_mode"] = 1

        self.test_member = self.create_test_member(
            first_name="Test",
            last_name="Portal User",
            email=f"test-portal-{now_datetime().strftime('%H%M%S')}@example.com",
            birth_date="1990-01-01"
        )

        # Ensure the member has a usable login user matching its email so the
        # ownership lookup (get_current_user_member_name -> by email/user) works.
        self.member_email = self.test_member.email
        self.member_user = self._ensure_member_user(self.member_email)
        if self.test_member.user != self.member_user:
            self.test_member.db_set("user", self.member_user, update_modified=False)

        # Donation.donor links to Donor (not Member). Give the donor the same
        # email as the member so the portal ownership check passes.
        self.test_donor = self.create_test_donor(donor_email=self.member_email)
        # Portal ownership is the Donor -> Member link (#3288); the factory ignores a member kwarg.
        self.test_donor.db_set("member", self.test_member.name)

        # Recurring donation owned by this donor. "Recurring" is the only valid
        # recurring status in the Donation schema (One-time / Promised / Recurring).
        self.test_donation = self._create_recurring_donation(amount=25.0)

    def tearDown(self):
        if self._original_dev_mode is None:
            frappe.conf.pop("developer_mode", None)
        else:
            frappe.conf["developer_mode"] = self._original_dev_mode
        super().tearDown()

    # The portal endpoints are @self_service_api(FINANCIAL, implicit_allowed=True):
    # any authenticated user passes auth (LOW), and access to a specific donation
    # is gated by the endpoint's own donor_email == member.email ownership check.
    # So the owning user is a PLAIN member (no elevated role) — exactly what a real
    # portal user is. Running as a plain member is what proves the lockout is fixed.
    _MEMBER_ROLE = "Verenigingen Member"

    def _ensure_member_user(self, email):
        """Create (idempotently) an enabled plain-member User (no elevated role)."""
        if not frappe.db.exists("User", email):
            user = frappe.get_doc({
                "doctype": "User",
                "email": email,
                "first_name": "Portal",
                "send_welcome_email": 0,
                "enabled": 1,
                "roles": [{"role": self._MEMBER_ROLE}],
            })
            user.insert(ignore_permissions=True)
        else:
            user = frappe.get_doc("User", email)
            if self._MEMBER_ROLE not in [r.role for r in user.roles]:
                user.add_roles(self._MEMBER_ROLE)
        return email

    def _create_recurring_donation(self, amount, status="Recurring", donor=None):
        """Insert a Donation linked to a donor (the test donor unless given).

        `status` is the Donation *type* (One-time / Promised / Recurring), which is
        what the portal endpoints' "is this recurring?" guard reads.
        """
        donation = frappe.get_doc({
            "doctype": "Donation",
            "donor": donor or self.test_donor.name,
            # amount and mode_of_payment are mandatory on Donation
            "amount": amount,
            "mode_of_payment": "Credit Card",
            "company": frappe.get_list("Company", limit=1)[0].name,
            "status": status,
            "payment_method": "Credit Card",
            "donation_date": today(),
        })
        donation.insert(ignore_permissions=True)
        return donation

    def test_update_donation_amount_behavior(self):
        """update_recurring_donation updates the donation amount via the portal."""
        from verenigingen.templates.pages.manage_donations import update_recurring_donation

        self.assertEqual(self.test_donation.amount, 25.0)

        new_amount = 35.0
        current_user = frappe.session.user
        try:
            frappe.set_user(self.member_user)
            frappe.form_dict = frappe._dict(
                donation_id=self.test_donation.name, new_amount=new_amount
            )
            result = update_recurring_donation()
        finally:
            frappe.form_dict = frappe._dict()
            frappe.set_user(current_user)

        self.assertIsNotNone(result)
        self.assertEqual(result.get("status"), "success")

        self.test_donation.reload()
        self.assertEqual(self.test_donation.amount, new_amount)

    def test_update_rejects_foreign_donation(self):
        """The portal must refuse to update a donation owned by another donor."""
        from verenigingen.templates.pages.manage_donations import update_recurring_donation

        other_donor = self.create_test_donor(donor_email="someone-else@example.com")
        other_donation = frappe.get_doc({
            "doctype": "Donation",
            "donor": other_donor.name,
            "amount": 50.0,
            "mode_of_payment": "Credit Card",
            "company": frappe.get_list("Company", limit=1)[0].name,
            "status": "Recurring",
            "donation_date": today(),
        })
        other_donation.insert(ignore_permissions=True)

        current_user = frappe.session.user
        try:
            frappe.set_user(self.member_user)
            frappe.form_dict = frappe._dict(
                donation_id=other_donation.name, new_amount=99.0
            )
            with self.assertRaises(frappe.ValidationError):
                update_recurring_donation()
        finally:
            frappe.form_dict = frappe._dict()
            frappe.set_user(current_user)

        # Amount must be unchanged.
        other_donation.reload()
        self.assertEqual(other_donation.amount, 50.0)

    def test_recurring_donation_state_is_active(self):
        """A Recurring-status, non-Mollie donation is reported active."""
        from verenigingen.templates.pages.manage_donations import (
            RECURRING_STATE_ACTIVE,
            get_recurring_donation_state,
        )

        self.assertEqual(
            get_recurring_donation_state(self.test_donation.name), RECURRING_STATE_ACTIVE
        )

    def test_cancel_own_donation_happy_path(self):
        """A member cancels their own recurring donation via the portal.

        Cancellation is recorded via recurring_cancelled_date (the Donation status
        enum has no "Cancelled" value); status stays "Recurring" and
        get_recurring_donation_state() then reports the donation inactive.
        """
        from verenigingen.templates.pages.manage_donations import (
            RECURRING_STATE_ACTIVE,
            RECURRING_STATE_INACTIVE,
            cancel_recurring_donation,
            get_recurring_donation_state,
        )

        self.assertEqual(
            get_recurring_donation_state(self.test_donation.name), RECURRING_STATE_ACTIVE
        )

        current_user = frappe.session.user
        try:
            frappe.set_user(self.member_user)
            frappe.form_dict = frappe._dict(donation_id=self.test_donation.name)
            result = cancel_recurring_donation()
        finally:
            frappe.form_dict = frappe._dict()
            frappe.set_user(current_user)

        self.assertEqual(result.get("status"), "success")
        self.test_donation.reload()
        assert_written_today(self, self.test_donation.recurring_cancelled_date)
        # Status is unchanged (no invalid value) but the donation is now inactive.
        self.assertEqual(self.test_donation.status, "Recurring")
        self.assertEqual(
            get_recurring_donation_state(self.test_donation.name), RECURRING_STATE_INACTIVE
        )

    def test_cancel_rejects_foreign_donation(self):
        """The portal must refuse to cancel a donation owned by another donor."""
        from verenigingen.templates.pages.manage_donations import cancel_recurring_donation

        other_donor = self.create_test_donor(donor_email="not-the-member@example.com")
        foreign_donation = frappe.get_doc({
            "doctype": "Donation",
            "donor": other_donor.name,
            "amount": 40.0,
            "mode_of_payment": "Credit Card",
            "company": frappe.get_list("Company", limit=1)[0].name,
            "status": "Recurring",
            "donation_date": today(),
        })
        foreign_donation.insert(ignore_permissions=True)

        current_user = frappe.session.user
        try:
            frappe.set_user(self.member_user)
            frappe.form_dict = frappe._dict(donation_id=foreign_donation.name)
            with self.assertRaises(frappe.ValidationError):
                cancel_recurring_donation()
        finally:
            frappe.form_dict = frappe._dict()
            frappe.set_user(current_user)

        foreign_donation.reload()
        self.assertEqual(foreign_donation.status, "Recurring")

    # ------------------------------------------------------------------
    # A refusal must say WHICH guard refused.
    #
    # Both endpoints wrap their whole body in `except Exception`, which also
    # catches their OWN frappe.throw()s. Every specific, translated refusal was
    # therefore replaced by one catch-all sentence, so the distinct refusal
    # reasons were indistinguishable from outside the endpoint (#359).
    # ------------------------------------------------------------------

    #: Substring of the catch-all sentence each endpoint used to raise instead.
    GENERIC_CANCEL_TEXT = "An error occurred while cancelling"
    GENERIC_UPDATE_TEXT = "An error occurred while updating"

    def _refusal_message(self, endpoint, **form_data):
        """Call `endpoint` as the member user; return the message it refused with."""
        current_user = frappe.session.user
        try:
            frappe.set_user(self.member_user)
            frappe.form_dict = frappe._dict(**form_data)
            with self.assertRaises(frappe.ValidationError) as raised:
                endpoint()
        finally:
            frappe.form_dict = frappe._dict()
            frappe.set_user(current_user)
        return str(raised.exception)

    def test_cancel_refusals_name_their_own_reason(self):
        """Each cancel guard reports its own message, not one catch-all sentence."""
        from verenigingen.templates.pages.manage_donations import cancel_recurring_donation

        stranger = self.create_test_donor(donor_email="stranger-cancel@example.com")
        foreign = self._create_recurring_donation(30.0, donor=stranger.name)
        own_one_time = self._create_recurring_donation(30.0, status="One-time")

        missing_id = self._refusal_message(cancel_recurring_donation)
        not_mine = self._refusal_message(cancel_recurring_donation, donation_id=foreign.name)
        not_recurring = self._refusal_message(
            cancel_recurring_donation, donation_id=own_one_time.name
        )

        self.assertIn("Donation ID is required", missing_id)
        self.assertIn("You can only cancel your own donations", not_mine)
        self.assertIn("This is not a recurring donation", not_recurring)

        for message in (missing_id, not_mine, not_recurring):
            self.assertNotIn(self.GENERIC_CANCEL_TEXT, message)

        # Three guards, three distinguishable answers.
        self.assertEqual(len({missing_id, not_mine, not_recurring}), 3)

    def test_update_refusals_name_their_own_reason(self):
        """Each update guard reports its own message, not one catch-all sentence."""
        from verenigingen.templates.pages.manage_donations import update_recurring_donation

        stranger = self.create_test_donor(donor_email="stranger-update@example.com")
        foreign = self._create_recurring_donation(30.0, donor=stranger.name)
        own_one_time = self._create_recurring_donation(30.0, status="One-time")

        missing_id = self._refusal_message(update_recurring_donation, new_amount=10.0)
        bad_amount = self._refusal_message(
            update_recurring_donation, donation_id=self.test_donation.name, new_amount=0
        )
        not_mine = self._refusal_message(
            update_recurring_donation, donation_id=foreign.name, new_amount=10.0
        )
        not_recurring = self._refusal_message(
            update_recurring_donation, donation_id=own_one_time.name, new_amount=10.0
        )

        self.assertIn("Donation ID is required", missing_id)
        self.assertIn("Amount must be greater than zero", bad_amount)
        self.assertIn("You can only update your own donations", not_mine)
        self.assertIn("This is not a recurring donation", not_recurring)

        for message in (missing_id, bad_amount, not_mine, not_recurring):
            self.assertNotIn(self.GENERIC_UPDATE_TEXT, message)

        self.assertEqual(len({missing_id, bad_amount, not_mine, not_recurring}), 4)

    # ------------------------------------------------------------------
    # #1314: existence oracle. Both endpoints used to frappe.get_doc(donation_id)
    # BEFORE their ownership check, so an unknown donation_id raised a distinct
    # DoesNotExistError ("Donation X not found") while an existing-but-foreign id
    # raised the ownership ValidationError -- #359's own re-raise clause
    # (`except (ValidationError, PermissionError): raise`) let BOTH reach the
    # caller distinguishably, because DoesNotExistError subclasses ValidationError.
    # An unauthorized (non-owner) caller must now get the IDENTICAL refusal for
    # both. There is no admin/staff bypass in either endpoint -- ownership is
    # required for every caller, including staff -- so there is no separate
    # "staff succeeds" shape to test here.
    # ------------------------------------------------------------------

    def test_cancel_unauthorized_caller_cannot_distinguish_unknown_from_foreign(self):
        from verenigingen.templates.pages.manage_donations import cancel_recurring_donation

        stranger = self.create_test_donor(donor_email="stranger-oracle-cancel@example.com")
        foreign = self._create_recurring_donation(30.0, donor=stranger.name)

        unknown = self._refusal_message(
            cancel_recurring_donation, donation_id="NONEXISTENT-DONATION-XYZ-1314"
        )
        not_mine = self._refusal_message(cancel_recurring_donation, donation_id=foreign.name)

        self.assertEqual(unknown, not_mine)
        self.assertIn("You can only cancel your own donations", unknown)

    def test_update_unauthorized_caller_cannot_distinguish_unknown_from_foreign(self):
        from verenigingen.templates.pages.manage_donations import update_recurring_donation

        stranger = self.create_test_donor(donor_email="stranger-oracle-update@example.com")
        foreign = self._create_recurring_donation(30.0, donor=stranger.name)

        unknown = self._refusal_message(
            update_recurring_donation, donation_id="NONEXISTENT-DONATION-XYZ-1314", new_amount=10.0
        )
        not_mine = self._refusal_message(
            update_recurring_donation, donation_id=foreign.name, new_amount=10.0
        )

        self.assertEqual(unknown, not_mine)
        self.assertIn("You can only update your own donations", unknown)
