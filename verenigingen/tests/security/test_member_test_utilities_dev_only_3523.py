"""The member test utilities are development-only endpoints (#3523).

``services/member/testing/member_test_utilities.py`` whitelisted five ``test_*`` helpers with no
security decorator, so any logged-in user could call them by dotted path and read members' dues
schedules and fee history with no permission check.

Every case dispatches through ``frappe.handler.execute_cmd`` with a real werkzeug POST and
``frappe.flags.in_test = False``, as the web server does. ``developer_mode`` is forced OFF for the
call: ``development_only_api`` passes when it is on, so a developer_mode=1 site would hide the
refusal. The wrapper ``api.member.general_api.test_member_form_functionality`` keeps its
``high_security_api`` and must keep working for an authorised caller outside development.
"""

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

MODULE = "verenigingen.services.member.testing.member_test_utilities"
WRAPPER_CMD = "verenigingen.api.member.general_api.test_member_form_functionality"


class TestMemberTestUtilitiesDevOnly3523(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="Probe3523", last_name="Member")
        # A plain member-role login: no System Manager, no blanket doctype access.
        self.caller = self.create_test_user_with_roles(roles=["Verenigingen Member"])
        self.cases = {
            f"{MODULE}.test_member_form_functionality": {"member_name": self.member.name},
            f"{MODULE}.test_automatic_fee_history_update": {"member_name": self.member.name},
            f"{MODULE}.test_fee_history_functionality": {"member_name": self.member.name},
            f"{MODULE}.test_amendment_filtering": {},
            f"{MODULE}.test_dues_schedule_query": {"member_name": self.member.name},
        }
        self._orig_dev_mode = frappe.conf.get("developer_mode", None)
        frappe.conf["developer_mode"] = 0

    def tearDown(self):
        if self._orig_dev_mode is None:
            frappe.conf.pop("developer_mode", None)
        else:
            frappe.conf["developer_mode"] = self._orig_dev_mode
        super().tearDown()

    def _dispatch(self, user, cmd, args):
        env = EnvironBuilder(path=f"/api/method/{cmd}", data=args, method="POST").get_environ()
        original, in_test = frappe.session.user, frappe.flags.in_test
        frappe.set_user(user)
        frappe.flags.in_test = False  # Mock justified: Infrastructure
        # Mock justified: Infrastructure - the request context the web server sets before execute_cmd.
        frappe.local.request = Request(env)
        frappe.local.form_dict = frappe._dict(args)  # Mock justified: Infrastructure
        frappe.local.response = frappe._dict()  # Mock justified: Infrastructure
        try:
            try:
                return ("ok", frappe.handler.execute_cmd(cmd))
            except Exception as exc:
                return (type(exc).__name__, str(exc))
        finally:
            # Mock justified: Infrastructure - restore the test-mode flag turned off for dispatch.
            frappe.flags.in_test = in_test
            frappe.set_user(original)

    def test_raw_module_paths_refuse_a_member_login_outside_development(self):
        for cmd, args in self.cases.items():
            with self.subTest(cmd=cmd):
                outcome = self._dispatch(self.caller.name, cmd, args)
                self.assertNotEqual(outcome[0], "ok", f"{cmd} ran for a plain member login")
                self.assertIn("PermissionError", outcome[0], f"{cmd}: {outcome}")

    def test_raw_module_paths_refuse_even_an_administrator_outside_development(self):
        # The guard is environmental, not role based: it must not depend on who calls.
        for cmd, args in self.cases.items():
            with self.subTest(cmd=cmd):
                outcome = self._dispatch("Administrator", cmd, args)
                self.assertIn("PermissionError", outcome[0], f"{cmd}: {outcome}")

    def test_raw_module_paths_still_run_in_development(self):
        # Control: the guard refuses because of the environment, not because the call is broken.
        frappe.conf["developer_mode"] = 1
        for cmd, args in self.cases.items():
            with self.subTest(cmd=cmd):
                outcome = self._dispatch("Administrator", cmd, args)
                self.assertEqual(outcome[0], "ok", f"{cmd}: {outcome}")

    def test_wrapper_keeps_working_for_an_authorised_caller_outside_development(self):
        # Control: the supported path. The raw guard must not reach through an internal call.
        outcome = self._dispatch("Administrator", WRAPPER_CMD, {"member_name": self.member.name})
        self.assertEqual(outcome[0], "ok", outcome)
        # The wrapper's high_security_api serialises the OperationResult to a dict.
        self.assertTrue(outcome[1]["success"], outcome[1])

    def test_wrapper_still_refuses_a_member_login(self):
        outcome = self._dispatch(self.caller.name, WRAPPER_CMD, {"member_name": self.member.name})
        self.assertIn("PermissionError", outcome[0], outcome)
