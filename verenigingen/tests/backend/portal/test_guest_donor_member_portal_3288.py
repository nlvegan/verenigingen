"""
#3288: a guest's public-form gift must not land on a member-linked Donor, show on the member's
/manage_donations page, or be cancellable / editable by the member.

Everything runs through the real flows: ``templates.pages.donate.submit_donation`` as Guest, the
real ``get_context`` / ``cancel_recurring_donation`` / ``update_recurring_donation`` as the member's
user, and the real ``CompletePaymentService.create_recurring_donation_payment`` for the recurring
case. The ONLY stub is Mollie's HTTP client (``MollieClient.create_customer`` / ``create_payment``).

Probe shortcut, stated: the member's Donor is linked with ``db_set("member", ...)`` (the factory's
``create_test_donor`` ignores a ``member`` kwarg); production links it in
``MemberDonorIntegrationService``. The member's own recurring donation is inserted directly (it is
the "own gift" control, not the flow under test).

Run with:
    PYTHONPATH=<worktree> scripts/testing/run_without_credentials.sh test_site_8 \\
        verenigingen.tests.backend.portal.test_guest_donor_member_portal_3288
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.utils import now_datetime, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.donation_form_data import make_donation_form_data
from verenigingen.verenigingen_payments.mollie.core.client import MollieClient

_PORTAL = "verenigingen.templates.pages.manage_donations"


class GuestDonorMemberPortal3288(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._original_user = frappe.session.user
        self._original_form_dict = frappe.form_dict
        self._original_dev_mode = frappe.conf.get("developer_mode")
        # The self_service_api gate reads developer_mode; sibling tests may leave it off.
        frappe.conf["developer_mode"] = 1
        ts = now_datetime().strftime("%H%M%S%f")
        self.member = self.create_test_member(
            first_name="Guestclash",
            last_name="Member",
            email=f"gd3288-{ts}@example.com",
            birth_date="1990-01-01",
        )
        self.email = self.member.email
        self.user = self.email
        if not frappe.db.exists("User", self.user):
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": self.user,
                    "first_name": "Guestclash",
                    "send_welcome_email": 0,
                    "roles": [{"role": "Verenigingen Member"}],
                }
            ).insert(ignore_permissions=True)
        self.member.db_set("user", self.user)
        self.member_donor = self.create_test_donor(donor_email=self.email)
        self.member_donor.db_set("member", self.member.name)
        self.mollie_calls = []
        self._patch_mollie_http()

    def tearDown(self):
        frappe.set_user(self._original_user)
        frappe.form_dict = self._original_form_dict
        if self._original_dev_mode is None:
            frappe.conf.pop("developer_mode", None)
        else:
            frappe.conf["developer_mode"] = self._original_dev_mode
        super().tearDown()

    # -- helpers ---------------------------------------------------------

    def _patch_mollie_http(self):
        calls = self.mollie_calls

        def create_customer(_self, data):
            calls.append(("customer", data))
            return SimpleNamespace(id=f"cst_{frappe.generate_hash(length=10)}")

        def create_payment(_self, data):
            calls.append(("payment", data))
            return SimpleNamespace(
                id=f"tr_{frappe.generate_hash(length=10)}",
                checkout_url="https://mollie.example/checkout",
                amount={"value": f"{float(data['amount']['value']):.2f}", "currency": "EUR"},
            )

        for name, fake in (("create_customer", create_customer), ("create_payment", create_payment)):
            patcher = patch.object(MollieClient, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _submit_as_guest(self, email, as_user="Guest", **overrides):
        from verenigingen.templates.pages.donate import submit_donation

        form = make_donation_form_data(
            label="Guest Typist", payment_key="payment_method", donor_email=email, **overrides
        )
        frappe.set_user(as_user)
        try:
            return submit_donation(**form)
        finally:
            frappe.set_user(self._original_user)

    def _donor_of(self, result):
        return frappe.db.get_value("Donation", result["donation_id"], "donor")

    def _context_as_member(self):
        from verenigingen.templates.pages.manage_donations import get_context

        with self.as_user(self.user):
            ctx = frappe._dict()
            get_context(ctx)
        return ctx

    def _own_donation(self, *, status="One-time", amount=11.0, **extra):
        data = {
            "doctype": "Donation",
            "donor": self.member_donor.name,
            "donation_date": today(),
            "amount": amount,
            "mode_of_payment": "Credit Card",
            "status": status,
            "donation_purpose_type": "General",
            "paid": 0,
        }
        if status == "Recurring":
            data["recurring_frequency"] = "Monthly"
        data.update(extra)
        doc = frappe.get_doc(data)
        doc.insert()
        return doc

    def _call_as_member(self, endpoint, donation_id, **kw):
        module = frappe.get_module(_PORTAL)
        with self.as_user(self.user):
            frappe.form_dict = frappe._dict({"donation_id": donation_id, **kw})
            try:
                return getattr(module, endpoint)()
            finally:
                frappe.form_dict = frappe._dict()

    def _donors_with_email(self, email):
        return frappe.get_all("Donor", filters={"donor_email": email}, pluck="name")

    # -- (1) separate guest Donor, one per e-mail ---------------------------

    def test_guest_with_member_email_gets_a_separate_donor(self):
        result = self._submit_as_guest(self.email)
        self.assertTrue(result.get("success"), result)
        donor_name = self._donor_of(result)
        self.assertNotEqual(donor_name, self.member_donor.name)
        self.assertFalse(frappe.db.get_value("Donor", donor_name, "member"))

    def test_second_guest_donation_reuses_the_same_guest_donor(self):
        first = self._donor_of(self._submit_as_guest(self.email))
        second = self._donor_of(self._submit_as_guest(self.email))
        self.assertEqual(first, second)
        self.assertEqual(len(self._donors_with_email(self.email)), 2)  # member's + ONE guest

    def test_member_donor_row_is_not_written_by_a_guest_form(self):
        before = frappe.db.get_value("Donor", self.member_donor.name, ["phone", "modified"], as_dict=True)
        self.assertFalse(before.phone)
        self._submit_as_guest(self.email, donor_phone="+31612345678")
        after = frappe.db.get_value("Donor", self.member_donor.name, ["phone", "modified"], as_dict=True)
        self.assertFalse(after.phone)
        self.assertEqual(after.modified, before.modified)

    # -- (2) the member's page and its ownership checks key on Donor.member --

    def test_guest_gift_is_absent_from_the_member_portal_page(self):
        own = self._own_donation(amount=11.0, paid=1)
        guest = self._submit_as_guest(self.email, amount="17.00")
        ctx = self._context_as_member()
        listed = [d.name for d in ctx.recent_donations]
        self.assertIn(own.name, listed)
        self.assertNotIn(guest["donation_id"], listed)
        self.assertEqual(ctx.donation_summary["total_donations"], 1)
        self.assertEqual(ctx.donation_summary["total_donated"], 11.0)

    def test_member_cannot_cancel_or_update_a_guests_recurring_donation(self):
        guest = self._submit_as_guest(
            self.email, payment_method="Mollie", donation_status="Recurring", subscription_interval="1 month"
        )
        self.assertTrue(guest.get("success"), guest)
        donation_id = guest["donation_id"]
        # Probe shortcut, stated: the Mollie draft starts "Promised"; the paid webhook is what makes
        # it Recurring and writes the subscription id. Set exactly those two fields.
        frappe.db.set_value(
            "Donation", donation_id, {"status": "Recurring", "mollie_subscription_id": "sub_guest3288"}
        )
        listed = [d.name for d in self._context_as_member().recurring_donations]
        self.assertNotIn(donation_id, listed)
        with self.assertRaises(frappe.ValidationError) as cancel_ctx:
            self._call_as_member("cancel_recurring_donation", donation_id)
        self.assertIn("only cancel your own", str(cancel_ctx.exception))
        with self.assertRaises(frappe.ValidationError) as update_ctx:
            self._call_as_member("update_recurring_donation", donation_id, new_amount=1)
        self.assertIn("only update your own", str(update_ctx.exception))
        self.assertFalse(frappe.db.get_value("Donation", donation_id, "recurring_cancelled_date"))

    # -- (3) the recurring Mollie path --------------------------------------

    def test_guest_recurring_does_not_write_a_mollie_id_onto_the_member_donor(self):
        before = frappe.db.get_value("Donor", self.member_donor.name, "mollie_customer_id")
        result = self._submit_as_guest(
            self.email, payment_method="Mollie", donation_status="Recurring", subscription_interval="1 month"
        )
        self.assertTrue(result.get("success"), result)
        self.assertTrue([c for c in self.mollie_calls if c[0] == "customer"], "customer call never ran")
        self.assertEqual(
            frappe.db.get_value("Donor", self.member_donor.name, "mollie_customer_id"), before
        )

    # -- controls -----------------------------------------------------------

    def test_control_members_own_donations_still_show_and_cancel(self):
        own = self._own_donation(status="Recurring", amount=9.0)
        ctx = self._context_as_member()
        self.assertIn(own.name, [d.name for d in ctx.recurring_donations])
        self.assertEqual(ctx.donation_summary["active_recurring"], 1)
        result = self._call_as_member("cancel_recurring_donation", own.name)
        self.assertEqual(result["status"], "success")
        self.assertEqual(str(frappe.db.get_value("Donation", own.name, "recurring_cancelled_date")), today())

    def test_control_logged_in_member_giving_by_form_lands_on_own_donor(self):
        from verenigingen.templates.pages.donate import submit_donation

        form = make_donation_form_data(
            label="Own Gift", payment_key="payment_method", donor_email=self.email, amount="13.00"
        )
        frappe.set_user(self.user)
        try:
            result = submit_donation(**form)
        finally:
            frappe.set_user(self._original_user)
        self.assertTrue(result.get("success"), result)
        self.assertEqual(self._donor_of(result), self.member_donor.name)

    def test_control_non_member_guest_donor_is_matched_by_email_as_before(self):
        email = f"plain3288-{now_datetime().strftime('%H%M%S%f')}@example.com"
        plain = self.create_test_donor(donor_email=email)
        first = self._donor_of(self._submit_as_guest(email))
        second = self._donor_of(self._submit_as_guest(email))
        self.assertEqual(first, plain.name)
        self.assertEqual(second, plain.name)
        self.assertEqual(self._donors_with_email(email), [plain.name])

    def test_control_non_member_guest_without_donor_creates_exactly_one(self):
        email = f"fresh3288-{now_datetime().strftime('%H%M%S%f')}@example.com"
        self._submit_as_guest(email)
        self._submit_as_guest(email)
        self.assertEqual(len(self._donors_with_email(email)), 1)

    # -- no existence oracle ---------------------------------------------------

    def test_response_does_not_reveal_that_the_email_belongs_to_a_member(self):
        stranger = f"stranger3288-{now_datetime().strftime('%H%M%S%f')}@example.com"

        def probe(email):
            frappe.local.message_log = []
            errors_before = frappe.db.count("Error Log")
            result = self._submit_as_guest(email, amount="19.00")
            donation = frappe.get_doc("Donation", result["donation_id"])
            return {
                "success": result.get("success"),
                "keys": sorted(result),
                "payment_keys": sorted(result.get("payment_info") or {}),
                "message": result.get("message"),
                "message_log": len(frappe.local.message_log),
                "errors": frappe.db.count("Error Log") - errors_before,
                "status": donation.status,
                "docstatus": donation.docstatus,
            }

        self.assertEqual(probe(self.email), probe(stranger))

    # -- ruling 2: a logged-in member's unlinked Donor is adopted -----------------

    def test_logged_in_member_with_unlinked_donor_sees_history_after_a_gift(self):
        # Probe shortcut, stated: production Donors are unlinked by every flow but the Member-form
        # button, so the member's Donor is unlinked here with db_set.
        self.member_donor.db_set("member", None)
        old = self._own_donation(amount=11.0, paid=1)
        self.assertEqual(self._context_as_member().recent_donations, [])
        result = self._submit_as_guest(self.email, as_user=self.user, amount="13.00")
        self.assertTrue(result.get("success"), result)
        self.assertEqual(self._donor_of(result), self.member_donor.name)
        self.assertEqual(frappe.db.get_value("Donor", self.member_donor.name, "member"), self.member.name)
        listed = [d.name for d in self._context_as_member().recent_donations]
        self.assertIn(old.name, listed)
        self.assertIn(result["donation_id"], listed)

    def test_logged_in_member_without_a_donor_gets_a_new_linked_donor(self):
        # The member has NO Donor at all here: the existing one is unlinked and under another e-mail.
        self.member_donor.db_set("donor_email", f"elsewhere-{self.email}")
        self.member_donor.db_set("member", None)
        result = self._submit_as_guest(self.email, as_user=self.user)
        donor_name = self._donor_of(result)
        self.assertNotEqual(donor_name, self.member_donor.name)
        self.assertEqual(frappe.db.get_value("Donor", donor_name, "member"), self.member.name)

    def test_logged_in_user_who_is_not_that_member_gets_a_separate_unlinked_donor(self):
        # Kills "any logged-in non-Guest user may match member-linked Donors" (review mutant M3).
        other = f"notmember3288-{now_datetime().strftime('%H%M%S%f')}@example.com"
        frappe.get_doc(
            {"doctype": "User", "email": other, "first_name": "Other", "send_welcome_email": 0}
        ).insert()
        result = self._submit_as_guest(self.email, as_user=other)
        donor_name = self._donor_of(result)
        self.assertNotEqual(donor_name, self.member_donor.name)
        self.assertFalse(frappe.db.get_value("Donor", donor_name, "member"))
        self.assertTrue(frappe.db.get_value("Donor", self.member_donor.name, "member"))

    def test_control_two_non_member_donors_on_one_email_make_a_new_donor(self):
        # #1396: ambiguity among non-member Donors is not resolved by picking one (review mutant M4).
        email = f"twin3288-{now_datetime().strftime('%H%M%S%f')}@example.com"
        twins = {self.create_test_donor(donor_email=email).name, self.create_test_donor(donor_email=email).name}
        donor_name = self._donor_of(self._submit_as_guest(email))
        self.assertNotIn(donor_name, twins)

    # -- round 3: adoption edges (delta review A1 / two-linked-Donors / duplicate e-mail) ----

    def _second_member_with_unlinked_donor(self):
        ts = now_datetime().strftime("%H%M%S%f")
        other = self.create_test_member(
            first_name="Other", last_name="Member", email=f"y3288-{ts}@example.com", birth_date="1991-01-01"
        )
        return other, self.create_test_donor(donor_email=other.email)

    def test_member_typing_someone_elses_email_never_adopts_that_donor(self):
        # Kills A1 "adopt on ANY typed e-mail". Member X is logged in and types Y's e-mail.
        # X must have no linked Donor, or the one-linked-Donor guard would mask the mutant.
        self.member_donor.db_set("member", None)
        other, other_donor = self._second_member_with_unlinked_donor()
        self.assertFalse(frappe.db.get_value("Donor", other_donor.name, "member"))
        result = self._submit_as_guest(other.email, as_user=self.user)
        self.assertTrue(result.get("success"), result)
        self.assertFalse(frappe.db.get_value("Donor", other_donor.name, "member"))
        self.assertNotEqual(frappe.db.get_value("Donor", self._donor_of(result), "member"), self.member.name)

    def test_member_with_a_linked_donor_under_another_email_does_not_get_a_second_link(self):
        # Maintainer ruling 3 (2026-12-01): the gift goes to the member's EXISTING linked Donor,
        # not to the unlinked Donor carrying the typed e-mail, and that one is not adopted.
        self.member_donor.db_set("donor_email", f"elsewhere-{self.email}")
        stray = self.create_test_donor(donor_email=self.email)
        result = self._submit_as_guest(self.email, as_user=self.user)
        self.assertTrue(result.get("success"), result)
        self.assertEqual(self._donor_of(result), self.member_donor.name)
        self.assertFalse(frappe.db.get_value("Donor", stray.name, "member"))
        self.assertEqual(frappe.db.count("Donor", {"member": self.member.name}), 1)

    def test_member_with_a_linked_donor_under_another_email_gets_no_second_new_donor_link(self):
        # Ruling 3: no new Donor at all; the gift lands on the linked Donor and shows on the portal.
        self.member_donor.db_set("donor_email", f"elsewhere-{self.email}")
        donors_before = frappe.db.count("Donor")
        result = self._submit_as_guest(self.email, as_user=self.user)
        self.assertTrue(result.get("success"), result)
        self.assertEqual(self._donor_of(result), self.member_donor.name)
        self.assertEqual(frappe.db.count("Donor"), donors_before)
        self.assertEqual(frappe.db.count("Donor", {"member": self.member.name}), 1)
        listed = [d.name for d in self._context_as_member().recent_donations]
        self.assertIn(result["donation_id"], listed)

    def test_member_with_two_linked_donors_keeps_the_previous_behaviour(self):
        # Legacy data: more than one linked Donor is ambiguous, so nothing is routed or linked.
        self.member_donor.db_set("donor_email", f"elsewhere-{self.email}")
        second = self.create_test_donor(donor_email=f"second-{self.email}")
        second.db_set("member", self.member.name)
        result = self._submit_as_guest(self.email, as_user=self.user)
        self.assertTrue(result.get("success"), result)
        self.assertNotIn(self._donor_of(result), (self.member_donor.name, second.name))
        self.assertEqual(frappe.db.count("Donor", {"member": self.member.name}), 2)

    def test_member_typing_someone_elses_email_is_never_routed_to_own_linked_donor(self):
        # Kills "route even when the typed e-mail is not the caller's own".
        self.member_donor.db_set("donor_email", f"elsewhere-{self.email}")
        other, other_donor = self._second_member_with_unlinked_donor()
        result = self._submit_as_guest(other.email, as_user=self.user)
        self.assertTrue(result.get("success"), result)
        self.assertNotEqual(self._donor_of(result), self.member_donor.name)
        self.assertEqual(frappe.db.count("Donor", {"member": self.member.name}), 1)

    def test_guest_typing_the_email_of_a_member_with_a_linked_donor_elsewhere_is_not_routed(self):
        # Kills "route for any caller": a guest typing the member's e-mail never lands on the member's Donor.
        self.member_donor.db_set("donor_email", f"elsewhere-{self.email}")
        result = self._submit_as_guest(self.email)
        self.assertTrue(result.get("success"), result)
        self.assertNotEqual(self._donor_of(result), self.member_donor.name)
        self.assertFalse(frappe.db.get_value("Donor", self._donor_of(result), "member"))

    def test_adoption_is_skipped_when_another_member_shares_the_email(self):
        # Member insert forbids a duplicate e-mail, so the duplicate is made with a direct write.
        self.member_donor.db_set("member", None)
        twin = self.create_test_member(
            first_name="Twin", last_name="Member", email=f"twin-{self.email}", birth_date="1992-01-01"
        )
        twin.db_set("email", self.email)
        self._submit_as_guest(self.email, as_user=self.user)
        self.assertFalse(frappe.db.get_value("Donor", self.member_donor.name, "member"))
