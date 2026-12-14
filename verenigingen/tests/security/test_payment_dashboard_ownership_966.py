"""#966: every payment-dashboard endpoint that takes a caller-supplied ``member``
must refuse another member's id, and refuse an unknown id identically.

Attacker tests run through ``frappe.handler.execute_cmd`` (the HTTP dispatch
path, which also enforces whitelisting), as a real non-admin user asking for a
second real member's data. Two attackers: one WITH their own Member record
(board profile) and one WITHOUT any Member record (the None == None case in
``_authorize_member_access``).
"""

import json

import frappe
from frappe.handler import execute_cmd
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

MOD = "verenigingen.api.payment_dashboard."
SIX = (
    "get_dashboard_data",
    "get_payment_method",
    "get_payment_history",
    "get_mandate_history",
    "get_payment_schedule",
    "get_next_payment",
)
UNKNOWN_ID = "MEMBER-DOES-NOT-EXIST-XYZ-966"


class TestPaymentDashboardOwnership966(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        from verenigingen.api.payment_dashboard import get_member_from_user

        for cell in get_member_from_user.__closure__ or ():
            if isinstance(cell.cell_contents, dict):
                cell.cell_contents.clear()
        self.victim = self.create_test_member(first_name="Victim", last_name="Nine66", status="Active")
        self.mandate = self.create_test_sepa_mandate(member=self.victim.name, status="Active")

    def _user(self, tag, with_member, profile="Verenigingen Chapter Board Member"):
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        email = f"probe966.{tag}.{self.victim.name}@example.com".lower()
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
        grant_matching_role_profiles(email, profile)
        if with_member:
            own = self.create_test_member(first_name="Probe", last_name=tag, status="Active")
            frappe.db.set_value("Member", own.name, "user", email)
        from verenigingen.utils.constants import Roles

        is_admin = bool(set(frappe.get_roles(email)) & Roles.ADMIN_ROLES)
        self.assertEqual(is_admin, profile == "Verenigingen Staff", f"test setup: roles of {email}")
        return email

    def _call(self, user, cmd, member):
        """Dispatch like HTTP; return every channel an attacker could compare."""
        errors_before = frappe.db.count("Error Log")
        old_request = getattr(frappe.local, "request", None)
        env = EnvironBuilder(
            path="/api/method/" + MOD + cmd, method="POST", environ_overrides={"REMOTE_ADDR": "10.96.6.6"}
        ).get_environ()
        # Mock justified: reset the message_log channel being compared
        frappe.local.message_log = []
        # Mock justified: real werkzeug POST request context, as the web server builds it
        frappe.local.request = Request(env)
        try:
            with self.set_user(user):
                # set_user resets form_dict, so the args go in after it.
                # Mock justified: request args for execute_cmd; the endpoint under test runs for real
                frappe.local.form_dict = frappe._dict(cmd=MOD + cmd, member=member)
                try:
                    out = execute_cmd(MOD + cmd)
                    outcome = ("returned", json.dumps(out, default=str, sort_keys=True))
                except Exception as e:
                    outcome = ("raised", type(e).__name__, str(e))
        finally:
            frappe.local.request = old_request  # Mock justified: restore request context
        shape = self._strip(outcome)
        return {
            "outcome": shape,
            # message_id / __frappe_exc_id are per-raise random ids, not a signal
            "message_log": [
                {k: v for k, v in dict(m).items() if k not in ("message_id", "__frappe_exc_id")}
                for m in (frappe.local.message_log or [])
            ],
            "error_logs": frappe.db.count("Error Log") - errors_before,
            "raw": outcome,
        }

    @staticmethod
    def _strip(outcome):
        if outcome[0] == "returned":
            d = json.loads(outcome[1])
            if isinstance(d, dict):
                d.pop("timestamp", None)
            return ("returned", json.dumps(d, sort_keys=True))
        return outcome

    def _assert_no_leak(self, call, who):
        blob = json.dumps(call["raw"], default=str).replace(" ", "")
        self.assertNotIn(self.mandate.iban.replace(" ", ""), blob, who)
        self.assertNotIn(self.mandate.mandate_id, blob, who)

    def _attacker_test(self, user, who):
        for cmd in SIX:
            foreign = self._call(user, cmd, self.victim.name)
            unknown = self._call(user, cmd, UNKNOWN_ID)
            self._assert_no_leak(foreign, f"{who}/{cmd}")
            self.assertIn("permission", json.dumps(foreign["raw"]).lower(), f"{who}/{cmd}: {foreign['raw']}")
            self.assertEqual(foreign["outcome"], unknown["outcome"], f"{who}/{cmd} outcome differs")
            self.assertEqual(foreign["message_log"], unknown["message_log"], f"{who}/{cmd} message_log")
            self.assertEqual(foreign["error_logs"], unknown["error_logs"], f"{who}/{cmd} Error Log rows")

    def test_member_linked_attacker_refused_and_oracle_closed_on_all_six(self):
        self._attacker_test(self._user("linked", True), "linked")

    def test_memberless_attacker_refused_and_oracle_closed_on_all_six(self):
        self._attacker_test(self._user("memberless", False), "memberless")

    def test_memberless_staff_still_reads_foreign_member_and_gets_not_found_for_unknown(self):
        """Control: an admin-set user with no Member record (Verenigingen Staff, granted through
        the ROLE PROFILE: a direct add_roles is stripped by the profile sync) must not be locked
        out by the own_member-is-None refusal; the admin check still has to run."""
        user = self._user("staff", False, profile="Verenigingen Staff")
        for cmd in SIX:
            foreign = self._call(user, cmd, self.victim.name)
            self.assertEqual(foreign["raw"][0], "returned", f"{cmd}: {foreign['raw']}")
            self.assertIn('"success": true', foreign["raw"][1].replace('"success":true', '"success": true'))
            unknown = self._call(user, cmd, UNKNOWN_ID)
            # get_next_payment's own wording for an unresolvable id is "No member found ..."
            unknown_text = json.dumps(unknown["raw"]).lower()
            self.assertTrue(
                "member not found" in unknown_text or "no member found" in unknown_text,
                f"{cmd}: {unknown['raw']}",
            )
        data = self._call(user, "get_payment_method", self.victim.name)["raw"][1]
        self.assertIn(self.mandate.mandate_id, data)

    def test_owner_still_reads_own_data_on_all_six(self):
        user = self._user("owner", False)
        frappe.db.set_value("Member", self.victim.name, "user", user)
        self._clear_cache()
        for cmd in SIX:
            call = self._call(user, cmd, self.victim.name)
            self.assertEqual(call["raw"][0], "returned", f"{cmd}: {call['raw']}")
            self.assertIn('"success": true', call["raw"][1].replace('"success":true', '"success": true'), cmd)

    def _clear_cache(self):
        from verenigingen.api.payment_dashboard import get_member_from_user

        for cell in get_member_from_user.__closure__ or ():
            if isinstance(cell.cell_contents, dict):
                cell.cell_contents.clear()
