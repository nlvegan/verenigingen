"""
#3733: the guest draft-application endpoints were removed.

``save_draft_application`` stored the posted application (name, email, address, birth
date) in the cache under ``DRAFT-<int(time.time())>`` and ``load_draft_application``
returned it to any guest who named the id, so a guest's draft could be read back by
trying a few seconds either side of the save. Nothing calls them: the only JS reference
is ``MembershipAPI.saveDraft``, reached solely through ``StorageService``, which
``#3387`` deleted and which no page loaded before that either. Deleting them is the fix.

These tests dispatch AS GUEST through ``frappe.handler.execute_cmd`` with a real
werkzeug Request, so the whitelist and decorators are exercised as the web server does.

Usage:
    bench --site test_site_1 run-tests --app verenigingen \
        --module verenigingen.tests.security.test_guest_draft_endpoints_removed_3733
"""

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

API = "verenigingen.api.membership_application"
HELPERS = "verenigingen.services.member.approval.application_helpers"
SAVE_CMDS = [f"{API}.save_draft_application", f"{API}.save_draft_application_endpoint"]
LOAD_CMDS = [f"{API}.load_draft_application", f"{API}.load_draft_application_endpoint"]


class TestGuestDraftEndpointsRemoved3733(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.set_user, "Administrator")

    def _guest_post(self, cmd, **args):
        """Dispatch ``cmd`` as Guest; returns what the endpoint returned."""
        env = EnvironBuilder(
            path=f"/api/method/{cmd}",
            method="POST",
            data=args,
            environ_overrides={"REMOTE_ADDR": "10.33.7.1"},
        ).get_environ()
        original_user = frappe.session.user
        frappe.set_user("Guest")
        # Mock justified: Infrastructure - the request context the web server sets before execute_cmd
        frappe.local.request = Request(env)
        # Mock justified: Infrastructure - the parsed form the dispatcher reads its arguments from
        frappe.local.form_dict = frappe._dict(args)
        # Mock justified: Infrastructure - fresh response and message log, as at request start
        frappe.local.response = frappe._dict()
        frappe.local.message_log = []  # Mock justified: Infrastructure - see above
        try:
            return frappe.handler.execute_cmd(cmd)
        finally:
            frappe.set_user(original_user)

    def test_a_guest_cannot_save_a_draft_and_guess_it_back(self):
        """The attack: save, then load by ``DRAFT-<epoch>`` guesses. Must not succeed."""
        import json
        import time

        payload = json.dumps({"first_name": "Victim", "email": "victim-3733@example.com"})
        saved = None
        try:
            saved = self._guest_post(SAVE_CMDS[0], data=payload)
        except Exception:
            pass
        now = int(time.time())
        for offset in range(-3, 2):
            for cmd in LOAD_CMDS:
                try:
                    got = self._guest_post(cmd, draft_id=f"DRAFT-{now + offset}")
                except Exception:
                    continue
                self.assertNotIn("victim-3733@example.com", json.dumps(got, default=str))
        self.assertIsNone(saved, "the save endpoint must not be dispatchable to a guest")

    def test_all_four_endpoints_are_unreachable(self):
        """Every public name (legacy + _endpoint), not just the one the JS used."""
        for cmd in SAVE_CMDS:
            with self.assertRaises(Exception, msg=cmd):
                self._guest_post(cmd, data="{}")
        for cmd in LOAD_CMDS:
            with self.assertRaises(Exception, msg=cmd):
                self._guest_post(cmd, draft_id="DRAFT-1")

    def test_the_helpers_and_cache_writer_are_gone(self):
        import importlib

        helpers = importlib.import_module(HELPERS)
        for name in ("save_draft_application", "load_draft_application"):
            self.assertFalse(hasattr(helpers, name), name)

    def test_control_a_sibling_guest_endpoint_in_the_same_module_still_dispatches(self):
        """Without this the tests above would pass if the whole module stopped dispatching."""
        result = self._guest_post(f"{API}.get_payment_methods_endpoint")
        self.assertIsNotNone(result)
