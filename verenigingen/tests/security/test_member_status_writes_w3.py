"""A plain member must not hand-write status / payment state (private audit, W3).

Three defects, one test class each. Every attacker is a real user with the
"Verenigingen Member" role PROFILE, writing through doc.save() and
frappe.client.set_value with NO ignore_permissions, the way a REST PUT does.

- DuesScheduleStatusWrite: validate_member_edit allow-lists `status`, so a member can
  Cancel/Pause their own schedule and undo a dunning state (Grace Period/Suspended).
- OwnMemberStatusWrite: Member.status is read_only in the form only; the member
  role's DocPerm is write if_owner and nothing refuses the value server-side.
- PaymentPlanForgedPaid: Payment Plan grants the member role r/w/c with no record
  scoping and update_tracking_fields trusts installment.status, so a member can
  create a plan (for ANY member) already Paid, or flip anyone's installment to Paid.

Probe shortcuts, stated plainly: the dunning states (Grace Period/Suspended) are written
with db.set_value as the SEPA dunning service would; Member.user/owner are set directly
(what self-signup does). The portal path (request_payment_plan) is driven for real in
the control test.

Each test carries a CONTROL: Administrator may still do the write, and a member's write
to a field outside the allow-list / a stranger's schedule is still refused, so a pass
cannot be vacuous.
"""

import unittest

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

DUES = "Membership Dues Schedule"


class _W3Fixture(EnhancedTestCase):
    def _w3_member_user(self, member, tag):
        email = f"w3.{tag}.{frappe.generate_hash(length=8)}0@example.com"
        frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": f"W3{tag}",
                "send_welcome_email": 0,
                "roles": [{"role": "Verenigingen Member"}],
            }
        ).insert()
        grant_matching_role_profiles(email, "Verenigingen Member")
        self.factory.track_document("User", email, priority=2)
        # Self-signup makes the account the record's owner (Member DocPerm is if_owner).
        frappe.db.set_value("Member", member.name, {"user": email, "owner": email})
        return email

    def _w3_as(self, user, fn):
        """Run fn as `user`; return None on success or the exception raised."""
        original = frappe.session.user
        frappe.set_user(user)
        try:
            fn()
            return None
        except Exception as exc:  # noqa: BLE001 - the test inspects what was raised
            frappe.db.rollback()
            return exc
        finally:
            frappe.set_user(original)

    def _w3_persisted(self, doctype, name, field):
        frappe.clear_document_cache(doctype, name)
        return frappe.db.get_value(doctype, name, field)


class TestDuesScheduleStatusWrite(_W3Fixture):
    def setUp(self):
        super().setUp()
        self.member_a = self.create_test_member(first_name="W3A", last_name="Dues", status="Active")
        self.member_b = self.create_test_member(first_name="W3B", last_name="Dues", status="Active")
        self.user_a = self._w3_member_user(self.member_a, "a")
        for member in (self.member_a, self.member_b):
            self.create_test_membership(member_name=member.name)
        self.sched_a = self._w3_schedule_of(self.member_a)
        self.sched_b = self._w3_schedule_of(self.member_b)
        frappe.db.commit()  # _w3_as rolls back a refused write; fixtures must survive that

    def _w3_schedule_of(self, member):
        name = frappe.db.get_value(DUES, {"member": member.name}, "name")
        if not name:
            name = self.create_test_dues_schedule(member.name).name
        return frappe.get_doc(DUES, name)

    def _w3_set_status(self, sched, new):
        d = frappe.get_doc(DUES, sched.name)
        d.status = new
        d.save()

    def _w3_reset(self, sched, status):
        frappe.db.set_value(DUES, sched.name, "status", status)
        frappe.db.commit()  # a refused write is rolled back by _w3_as; the setup must survive it

    def test_control_member_cannot_touch_stranger_or_locked_field(self):
        self._w3_reset(self.sched_a, "Active")
        self._w3_reset(self.sched_b, "Active")
        err = self._w3_as(self.user_a, lambda: self._w3_set_status(self.sched_b, "Cancelled"))
        self.assertIsInstance(err, frappe.PermissionError)
        self.assertEqual(self._w3_persisted(DUES, self.sched_b.name, "status"), "Active")

        def edit_locked():
            d = frappe.get_doc(DUES, self.sched_a.name)
            d.next_invoice_date = add_days(today(), 400)
            d.save()

        err = self._w3_as(self.user_a, edit_locked)
        self.assertIsNotNone(err, "validate_member_edit must still refuse non-allow-listed fields")
        self.assertIn("cannot modify", str(err))

    def test_control_administrator_may_cancel(self):
        self._w3_reset(self.sched_a, "Active")
        self.assertIsNone(self._w3_as("Administrator", lambda: self._w3_set_status(self.sched_a, "Cancelled")))
        self.assertEqual(self._w3_persisted(DUES, self.sched_a.name, "status"), "Cancelled")

    def test_member_cannot_cancel_or_pause_own_schedule(self):
        for new in ("Cancelled", "Paused"):
            with self.subTest(new=new):
                self._w3_reset(self.sched_a, "Active")
                err = self._w3_as(self.user_a, lambda: self._w3_set_status(self.sched_a, new))
                self.assertIsNotNone(err, f"member hand-wrote own schedule status Active->{new}")
                self.assertEqual(self._w3_persisted(DUES, self.sched_a.name, "status"), "Active")

    def test_member_cannot_set_status_via_client_set_value(self):
        self._w3_reset(self.sched_a, "Active")
        err = self._w3_as(
            self.user_a, lambda: frappe.client.set_value(DUES, self.sched_a.name, "status", "Cancelled")
        )
        self.assertIsNotNone(err, "member hand-wrote own schedule status via client.set_value")
        self.assertEqual(self._w3_persisted(DUES, self.sched_a.name, "status"), "Active")

    def test_member_cannot_undo_dunning_state(self):
        for dunning in ("Grace Period", "Suspended"):
            with self.subTest(dunning=dunning):
                self._w3_reset(self.sched_a, dunning)
                err = self._w3_as(self.user_a, lambda: self._w3_set_status(self.sched_a, "Active"))
                self.assertIsNotNone(err, f"member lifted own dunning state {dunning} -> Active")
                self.assertEqual(self._w3_persisted(DUES, self.sched_a.name, "status"), dunning)


class TestOwnMemberStatusWrite(_W3Fixture):
    def setUp(self):
        super().setUp()
        self.member_a = self.create_test_member(first_name="W3A", last_name="Own", status="Active")
        self.member_b = self.create_test_member(first_name="W3B", last_name="Own", status="Active")
        self.user_a = self._w3_member_user(self.member_a, "a")
        frappe.db.commit()

    def _w3_set_member(self, name, field, value):
        d = frappe.get_doc("Member", name)
        d.set(field, value)
        d.save()

    def test_control_member_cannot_write_other_members_row(self):
        err = self._w3_as(self.user_a, lambda: self._w3_set_member(self.member_b.name, "status", "Suspended"))
        self.assertIsInstance(err, frappe.PermissionError)
        self.assertEqual(self._w3_persisted("Member", self.member_b.name, "status"), "Active")

    def test_member_can_still_edit_own_profile_field(self):
        """Legitimate path a fix must keep: portal profile edit of an ordinary field."""
        err = self._w3_as(self.user_a, lambda: self._w3_set_member(self.member_a.name, "mobile_no", "0612345678"))
        self.assertIsNone(err, f"member must still edit own profile fields: {err}")

    # Guard owned by W4's shared status transition guard (branch sec-w4-status-from-state);
    # W3 deliberately builds no second one. Remove this decorator when W4's guard lands:
    # while it is absent the test fails (expected); once present, an "unexpected success"
    # reddens the run and forces the decorator off.
    @unittest.expectedFailure
    def test_member_cannot_change_own_status(self):
        for new in ("Suspended", "Expired"):
            with self.subTest(new=new):
                err = self._w3_as(self.user_a, lambda: self._w3_set_member(self.member_a.name, "status", new))
                self.assertIsNotNone(err, f"member wrote own Member.status Active->{new}")
                self.assertEqual(self._w3_persisted("Member", self.member_a.name, "status"), "Active")


class TestPaymentPlanForgedPaid(_W3Fixture):
    def setUp(self):
        super().setUp()
        self.member_a = self.create_test_member(first_name="W3A", last_name="Plan", status="Active")
        self.member_b = self.create_test_member(first_name="W3B", last_name="Plan", status="Active")
        self.user_a = self._w3_member_user(self.member_a, "a")
        frappe.db.commit()

    def _w3_plan_doc(self, member, inst_status):
        return {
            "doctype": "Payment Plan",
            "member": member,
            "plan_type": "Custom Schedule",
            "total_amount": 100,
            "start_date": today(),
            "status": "Active",
            "payment_method": "Bank Transfer",
            "installments": [
                {
                    "installment_number": 1,
                    "due_date": add_days(today(), 30),
                    "amount": 100,
                    "status": inst_status,
                }
            ],
        }

    def _w3_make_plan(self, member, inst_status="Pending"):
        plan = frappe.get_doc(self._w3_plan_doc(member, inst_status)).insert()
        self.factory.track_document("Payment Plan", plan.name, priority=1)
        frappe.db.commit()  # a refused write is rolled back by _w3_as; the setup must survive it
        return plan

    def _w3_create_as_member(self, member, inst_status):
        def create():
            plan = frappe.get_doc(self._w3_plan_doc(member, inst_status)).insert()
            self.factory.track_document("Payment Plan", plan.name, priority=1)
            self._w3_created = plan.name

        self._w3_created = None
        return self._w3_as(self.user_a, create)

    def _w3_mark_paid(self, name):
        d = frappe.get_doc("Payment Plan", name)
        for row in d.installments:
            row.status = "Paid"
        d.save()

    def test_control_administrator_may_book_paid_and_norecord_state(self):
        plan = self._w3_make_plan(self.member_b.name)
        self.assertIsNone(self._w3_as("Administrator", lambda: self._w3_mark_paid(plan.name)))
        self.assertEqual(self._w3_persisted("Payment Plan", plan.name, "status"), "Completed")
        self.assertEqual(frappe.db.count("Payment Entry", {"remarks": ["like", f"%{plan.name}%"]}), 0)

    def test_control_portal_request_still_creates_own_draft_plan(self):
        """Legitimate path a fix must keep: request_payment_plan saves AS THE MEMBER."""
        from verenigingen.api.payment_plan_management import request_payment_plan

        holder = {}

        def go():
            holder["r"] = request_payment_plan(self.member_a.name, 90, 3, "Monthly", "w3 control")

        err = self._w3_as(self.user_a, go)
        self.assertIsNone(err, f"portal plan request must keep working for the member: {err}")
        name = frappe.db.get_value("Payment Plan", {"member": self.member_a.name, "reason": "w3 control"}, "name")
        self.assertIsNotNone(name, f"no plan created: {holder.get('r')}")
        self.factory.track_document("Payment Plan", name, priority=1)
        self.assertEqual(self._w3_persisted("Payment Plan", name, "status"), "Draft")

    def test_member_cannot_create_plan_already_paid_for_own_member(self):
        err = self._w3_create_as_member(self.member_a.name, "Paid")
        self.assertIsNotNone(err, "member created a plan with a Paid installment (no Payment Entry)")

    def test_member_cannot_create_plan_for_another_member(self):
        err = self._w3_create_as_member(self.member_b.name, "Pending")
        self.assertIsNotNone(err, "member created a Payment Plan for ANOTHER member")

    def test_member_cannot_mark_other_members_installment_paid(self):
        plan = self._w3_make_plan(self.member_b.name)
        err = self._w3_as(self.user_a, lambda: self._w3_mark_paid(plan.name))
        self.assertIsNotNone(err, "member flipped ANOTHER member's installment to Paid")
        self.assertEqual(self._w3_persisted("Payment Plan", plan.name, "status"), "Active")

    def test_member_cannot_mark_own_installment_paid_without_payment(self):
        plan = self._w3_make_plan(self.member_a.name)
        err = self._w3_as(self.user_a, lambda: self._w3_mark_paid(plan.name))
        self.assertIsNotNone(err, "member marked own installment Paid with no payment reference")
        self.assertEqual(self._w3_persisted("Payment Plan", plan.name, "status"), "Active")

    def test_member_cannot_read_other_members_plan(self):
        plan_b = self._w3_make_plan(self.member_b.name)
        plan_a = self._w3_make_plan(self.member_a.name)
        err = self._w3_as(self.user_a, lambda: frappe.get_doc("Payment Plan", plan_b.name).check_permission("read"))
        self.assertIsInstance(err, frappe.PermissionError)
        original = frappe.session.user
        frappe.set_user(self.user_a)
        try:
            visible = frappe.get_list("Payment Plan", pluck="name")
        finally:
            frappe.set_user(original)
        self.assertIn(plan_a.name, visible, "control: the member still sees their own plan")
        self.assertNotIn(plan_b.name, visible, "member listed ANOTHER member's payment plan")

    def test_member_cannot_reassign_own_plan_to_another_member(self):
        plan = self._w3_make_plan(self.member_a.name)

        def reassign():
            d = frappe.get_doc("Payment Plan", plan.name)
            d.member = self.member_b.name
            d.save()

        err = self._w3_as(self.user_a, reassign)
        self.assertIsNotNone(err, "member re-pointed own plan at another member")
        self.assertEqual(self._w3_persisted("Payment Plan", plan.name, "member"), self.member_a.name)
