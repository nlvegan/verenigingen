"""#4775: another session that holds an old membership row for a second must not fail a new membership.

The check does not wait inside the database, because that deadlocks with a form Submit or Cancel; it tries
again for a few seconds instead. The Procurios import has the same test in its own module."""

from unittest import mock

import frappe
from frappe.utils import add_years, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.held_membership_row import membership_row_held_during_insert
from verenigingen.verenigingen.doctype.membership import membership as membership_module


class TestHeldMembershipRow4775(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._create_member_with_an_old_membership()

    def _create_member_with_an_old_membership(self):
        self.member = self.create_test_member(first_name="Held4775", last_name="Row", status="Active").name
        self.membership_type = self.create_test_membership_type().name
        old = self._new_membership(add_years(today(), -5)).insert()
        old.submit()
        self.old = old.name
        self.assertEqual(old.status, "Expired", "precondition")
        frappe.db.commit()

    def _new_membership(self, start_date):
        doc = frappe.get_doc(
            {
                "doctype": "Membership",
                "member": self.member,
                "membership_type": self.membership_type,
                "start_date": start_date,
            }
        )
        doc.flags.skip_dues_schedule_creation = True
        return doc

    def test_an_insert_succeeds_and_keeps_its_transaction(self):
        frappe.db.set_value("Member", self.member, "last_name", "Uncommitted")
        frappe.db.savepoint("before_4775")
        with membership_row_held_during_insert(self, self.old):
            new = self._new_membership(today()).insert()
            new.submit()
        frappe.db.release_savepoint("before_4775")  # raises when the transaction was rolled back
        self.assertEqual(frappe.db.get_value("Member", self.member, "last_name"), "Uncommitted")
        self.assertEqual(frappe.db.get_value("Membership", new.name, "status"), "Active")

    def test_an_approval_succeeds(self):
        """Also the route of the CSV imports (create_membership_from_csv)."""
        member = frappe.get_doc("Member", self.member)
        member.selected_membership_type = self.membership_type
        with membership_row_held_during_insert(self, self.old):
            new = member.create_membership_on_approval(create_invoice=False)
        self.assertEqual(frappe.db.get_value("Membership", new.name, "status"), "Active")

    def _attempts_until(self, error):
        """The locking read fails with `error` every time; returns how often it was tried."""
        attempts = []
        cls = frappe.db.__class__
        real = cls.get_values

        def get_values(db, doctype, *args, **kwargs):
            if doctype == "Membership" and kwargs.get("wait") is False:
                attempts.append(kwargs)
                raise error("injected 4775")
            return real(db, doctype, *args, **kwargs)

        # Mock justified: fault injection at the database layer, and no real sleeping.
        with (
            mock.patch.object(cls, "get_values", get_values),
            mock.patch.object(membership_module.time, "sleep"),
            self.assertRaises(error),
        ):
            self._new_membership(today()).insert()
        return len(attempts)

    def test_a_row_that_stays_locked_ends_in_the_lock_error(self):
        self.assertEqual(self._attempts_until(frappe.QueryTimeoutError), 10)

    def test_a_deadlock_is_never_tried_again(self):
        """1213 has rolled back the whole transaction, so there is nothing left to go on with."""
        self.assertEqual(self._attempts_until(frappe.QueryDeadlockError), 1)
