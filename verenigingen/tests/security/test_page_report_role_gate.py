# -*- coding: utf-8 -*-
"""A whitelisted data method of a page or a report answers only a caller who holds one of the roles
listed on that Page or Report document, the same list Desk checks before it opens the page or report.

The roles are read from the document (`Page.is_permitted` / `Report.is_permitted`), so the tests derive
who is let in from the document too: a role added to the list lets its holder in.
"""

import importlib

import frappe
from frappe.utils import getdate

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin

ANALYTICS = "verenigingen.verenigingen.page.membership_analytics.membership_analytics"
PREDICTIVE = "verenigingen.verenigingen.page.membership_analytics.predictive_analytics"
NO_MEMBERSHIP = "verenigingen.verenigingen.report.members_without_active_memberships.members_without_active_memberships"
BULK = "verenigingen.verenigingen.report.bulk_operations_performance_report.bulk_operations_performance_report"

PAGE = ("Page", "membership-analytics")
NO_MEMBERSHIP_REPORT = ("Report", "Members Without Active Memberships")
BULK_REPORT = ("Report", "Bulk Operations Performance Report")


def _prg_year():
    return {"year": getdate().year}


# (module, method, keyword arguments, the document whose roles decide)
DATA_METHODS = (
    (ANALYTICS, "get_dashboard_data", dict, PAGE),
    (ANALYTICS, "get_summary_metrics", _prg_year, PAGE),
    (ANALYTICS, "get_growth_trend", _prg_year, PAGE),
    (ANALYTICS, "get_revenue_projection", _prg_year, PAGE),
    (ANALYTICS, "get_membership_breakdown", _prg_year, PAGE),
    (ANALYTICS, "get_goals_progress", _prg_year, PAGE),
    (ANALYTICS, "get_top_insights", _prg_year, PAGE),
    (ANALYTICS, "get_segmentation_data", _prg_year, PAGE),
    (ANALYTICS, "get_cohort_analysis", dict, PAGE),
    (ANALYTICS, "export_dashboard_data", lambda: {"format": "json"}, PAGE),
    (PREDICTIVE, "get_predictive_analytics", lambda: {"months_ahead": 3}, PAGE),
    (NO_MEMBERSHIP, "get_report_summary", lambda: {"filters": {}}, NO_MEMBERSHIP_REPORT),
    (BULK, "get_performance_trends", dict, BULK_REPORT),
    (BULK, "get_performance_alerts", dict, BULK_REPORT),
)


class TestPageAndReportDataMethodsNeedARole(MemberOwnershipProbeMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        chapter = self.create_test_chapter()
        self.seat = self.create_test_board_member(chapter.name, permissions_level="Basic").user
        self.volunteer = self._user_linked_to_own_member(
            "PrgVol", "Verenigingen Volunteer", "Verenigingen Volunteer"
        )[0]

    def _prg_call(self, user, module, method, kwargs):
        with self.as_user(user):
            return getattr(importlib.import_module(module), method)(**kwargs())

    def _prg_assert_figures(self, user, module, method, kwargs):
        """The call answers with figures: no error answer, and for the two member counts the fixture's
        members are in them and the caller gets the administrator's numbers."""
        result = self._prg_call(user, module, method, kwargs)
        self.assertIsNotNone(result)
        if isinstance(result, dict):
            self.assertNotIn("error", result)
        for counted, key in (("get_report_summary", "total"), ("get_summary_metrics", "total_members")):
            if method == counted:
                self.assertGreaterEqual(result[key], 1, "fixture: a member without a membership")
                self.assertEqual(result[key], self._prg_call("Administrator", module, method, kwargs)[key])

    def _prg_roles_of(self, document):
        return set(frappe.get_all("Has Role", filters={"parent": document[1], "parenttype": document[0]}, pluck="role"))

    def _prg_holder_of(self, role):
        """A user holding `role` (and its same-named role profile, which the security tiers read)."""
        if role == "Administrator":
            return "Administrator"
        email = f"prg.{frappe.generate_hash(length=8)}1@example.com"
        frappe.get_doc(
            {"doctype": "User", "email": email, "first_name": "Prg", "send_welcome_email": 0,
             "roles": [{"role": role}]}
        ).insert()
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        grant_matching_role_profiles(email, role)
        return email

    def test_a_caller_without_a_role_of_the_page_or_report_is_refused(self):
        for label, user in (("board seat", self.seat), ("volunteer", self.volunteer)):
            for module, method, kwargs, document in DATA_METHODS:
                with self.subTest(caller=label, method=method):
                    self.assertFalse(
                        set(frappe.get_roles(user)) & self._prg_roles_of(document),
                        "fixture: the caller holds no role of the page or report",
                    )
                    with self.assertRaises(frappe.PermissionError):
                        self._prg_call(user, module, method, kwargs)

    def test_a_holder_of_any_listed_role_still_gets_the_figures(self):
        holders = {}
        for module, method, kwargs, document in DATA_METHODS:
            roles = self._prg_roles_of(document)
            self.assertTrue(roles, f"fixture: {document[1]} lists roles")
            for role in sorted(roles):
                if not frappe.db.exists("Role", role):
                    continue  # a list may name a role that this site does not have
                with self.subTest(method=method, role=role):
                    if role not in holders:
                        holders[role] = self._prg_holder_of(role)
                    self._prg_assert_figures(holders[role], module, method, kwargs)

    def test_the_administrator_still_gets_the_figures(self):
        for module, method, kwargs, _document in DATA_METHODS:
            with self.subTest(method=method):
                self._prg_assert_figures("Administrator", module, method, kwargs)

    def test_a_role_added_to_the_list_lets_its_holder_in(self):
        """The list is read from the document, not kept in code."""
        for module, method, kwargs, document in (DATA_METHODS[1], DATA_METHODS[-3], DATA_METHODS[-2]):
            with self.subTest(method=method):
                frappe.get_doc(
                    {"doctype": "Has Role", "parent": document[1], "parenttype": document[0],
                     "parentfield": "roles", "role": "Verenigingen Chapter Board Member"}
                ).insert()
                self._prg_assert_figures(self.seat, module, method, kwargs)
