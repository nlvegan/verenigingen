# -*- coding: utf-8 -*-
"""
#4042: ``utils.member_utils.get_volunteer_name_for_user`` used to return None on ANY exception,
so a DB outage / deadlock / lock wait read as "this user has no Volunteer" (and the portal pages
then told the user to contact their chapter administrator). The helper it wraps,
``get_member_name_for_board_access``, documents that DB errors are not swallowed; this one now
follows that contract: "no volunteer record" stays None, a database error propagates.

FAULT INJECTION (stated, not a real outage): ``frappe.db.get_value`` is wrapped so that the
lookup on the named doctype raises the given exception; every other read goes to the real DB.
All rows (user, member, volunteer) are real; the portal pages are driven via their real
``get_context``.
"""

from unittest.mock import patch

import frappe

from verenigingen.templates.pages.volunteer import (
    dashboard as volunteer_dashboard,
    profile as volunteer_profile,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.member_utils import get_volunteer_name_for_user, get_volunteer_record_for_user
from verenigingen.utils.performance_utils import get_user_volunteer_record_optimized
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


def _faults():
    return (
        frappe.QueryDeadlockError("1213 deadlock"),
        frappe.QueryTimeoutError("1205 lock wait"),
        frappe.db.OperationalError(2013, "Lost connection to server during query"),
    )


class TestVolunteerNameDbErrors4042(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.vol_user = self.create_test_user_with_roles(
            email=f"vol4042-{frappe.generate_hash(length=6)}0@example.com",
            roles=["Verenigingen Member"],
        ).name
        self.nobody_user = self.create_test_user_with_roles(
            email=f"vol4042-none-{frappe.generate_hash(length=6)}0@example.com",
            roles=["Verenigingen Member"],
        ).name
        for user in (self.vol_user, self.nobody_user):
            frappe.clear_cache(user=user)
        self.member = self.create_test_member()
        self.volunteer = self.create_test_volunteer(member=self.member)
        # PROBE SHORTCUT: set Member.user directly (staff fill this form field); the Volunteer is
        # created first so Volunteer.user stays empty and only the member link resolves it.
        frappe.db.set_value("Member", self.member.name, "user", self.vol_user, update_modified=False)
        self.assertFalse(frappe.db.get_value("Volunteer", self.volunteer.name, "user"))

    def _fail_on(self, doctype, exc, only_filter_key=None):
        real = frappe.db.get_value

        def faulty(dt, *args, **kwargs):
            filters = args[0] if args else kwargs.get("filters")
            if dt == doctype and (
                only_filter_key is None or (isinstance(filters, dict) and only_filter_key in filters)
            ):
                raise exc
            return real(dt, *args, **kwargs)

        return patch.object(frappe.db, "get_value", side_effect=faulty)

    def test_controls_resolve_and_no_record_still_none(self):
        self.assertEqual(get_volunteer_name_for_user(self.vol_user), self.volunteer.name)
        self.assertIsNone(get_volunteer_name_for_user(self.nobody_user))
        self.assertIsNone(get_volunteer_name_for_user(""))

    def test_db_error_on_the_direct_lookup_propagates_with_its_class(self):
        for exc in _faults():
            with self.subTest(type(exc).__name__), self._fail_on("Volunteer", exc):
                with self.assertRaises(type(exc)):
                    get_volunteer_name_for_user(self.vol_user)

    def test_db_error_on_the_member_link_lookups_propagates(self):
        """The Member lookup (Member.user) and the second Volunteer lookup (Volunteer.member)
        are on the path only when Volunteer.user is empty, as it is for this user."""
        for exc in _faults():
            with self.subTest("member", exc=type(exc).__name__), self._fail_on("Member", exc):
                with self.assertRaises(type(exc)):
                    get_volunteer_name_for_user(self.vol_user)
            with self.subTest("volunteer.member", exc=type(exc).__name__), self._fail_on(
                "Volunteer", exc, only_filter_key="member"
            ):
                with self.assertRaises(type(exc)):
                    get_volunteer_name_for_user(self.vol_user)

    def test_lock_errors_keep_their_non_resumable_class(self):
        for exc in _faults()[:2]:
            with self._fail_on("Volunteer", exc):
                with self.assertRaises(NON_RESUMABLE_DB_ERRORS):
                    get_volunteer_name_for_user(self.vol_user)

    def test_accessor_propagates_too(self):
        with self._fail_on("Volunteer", frappe.QueryDeadlockError("1213"), only_filter_key="user"):
            with self.assertRaises(frappe.QueryDeadlockError):
                get_volunteer_record_for_user(self.vol_user)

    def test_profile_page_does_not_report_no_volunteer_on_a_db_error(self):
        original = frappe.session.user
        frappe.set_user(self.vol_user)
        try:
            with self._fail_on("Volunteer", frappe.QueryDeadlockError("1213")):
                with self.assertRaises(frappe.QueryDeadlockError):
                    volunteer_profile.get_context(frappe._dict())
        finally:
            frappe.set_user(original)

    def test_dashboard_reports_an_error_not_no_volunteer_and_logs_it(self):
        original = frappe.session.user
        frappe.set_user(self.vol_user)
        try:
            with self.assertErrorLog("Volunteer Dashboard Error"):
                with self._fail_on("Volunteer", frappe.QueryDeadlockError("1213")):
                    context = volunteer_dashboard.get_context(frappe._dict())
        finally:
            frappe.set_user(original)
        self.assertIn("An error occurred", str(context.error_message))
        self.assertNotIn("No volunteer record", str(context.error_message))

    def test_optimized_expense_lookup_lets_lock_errors_escape(self):
        for exc in _faults()[:2]:
            with self._fail_on("Volunteer", exc):
                with self.assertRaises(type(exc)):
                    get_user_volunteer_record_optimized(self.vol_user)

    def test_optimized_expense_lookup_still_degrades_on_an_ordinary_error(self):
        """Control: the non-lock path keeps its existing None-on-error behaviour (not decided here)."""
        with self._fail_on("Volunteer", _faults()[2]):
            self.assertIsNone(get_user_volunteer_record_optimized(self.vol_user))
        self.assertEqual(get_user_volunteer_record_optimized(self.vol_user)["name"], self.volunteer.name)
