"""Verenigingen Staff may use "Retry Now" (#4742, maintainer ruling 2026-12-24), and nobody else new.

`execute_payment_retry` stays a CRITICAL endpoint; the Staff Role Profile is let past the tier for
this endpoint only. Real users with real Role Profiles go through frappe's own command handler and
the real decorator.
"""

import json
import socket
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
from verenigingen.tests.payment.test_retry_now_outcome_4659 import FORM_METHOD, RetryNowBase4659
from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import (
    can_clear_security_level,
    get_security_framework,
)
from verenigingen.utils.security.authorization_policy import AuthorizationPolicy
from verenigingen.utils.security.rate_limit_engine import RateLimitResult
from verenigingen.utils.security.types import OperationType, SecurityLevel
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import DirectDebitBatch

STAFF = "Verenigingen Staff"
TREASURER = "Verenigingen Treasurer"
# Cleared CRITICAL before #4742.
ALREADY_ALLOWED = {
    "Verenigingen System Administrator",
    "Verenigingen Administrator",
    TREASURER,
    "Verenigingen National Board Member",
}


class TestStaffRetryNow4742(RetryNowBase4659):
    def _user_4742(self, *profiles, roles=()):
        email = f"p4742-{frappe.generate_hash(length=8)}@example.com"
        self.create_test_user(email, roles=list(roles))
        if profiles:
            grant_matching_role_profiles(email, profiles)
            held = get_security_framework().auth_engine.get_user_role_profiles(email)
            self.assertEqual(set(held), set(profiles), "setup")
        return email

    def _custom_staff_role_profile_4742(self):
        """A profile an administrator made: it holds the Staff role, but it is not the Staff profile."""
        profile = frappe.new_doc("Role Profile")
        profile.role_profile = f"{STAFF} Helpers {frappe.generate_hash(length=8)}"
        profile.append("roles", {"role": Roles.VERENIGINGEN_STAFF})
        return profile.insert().name

    @staticmethod
    def _request_4742(method="POST"):
        path = "/api/method/" + FORM_METHOD
        return Request(EnvironBuilder(path, method=method, environ_base={"REMOTE_ADDR": "203.0.113.9"}).get_environ())

    def _dispatch_4742(self, user, rec_name):
        """Send the form's command as `user`; return (result, exception)."""
        saved = (getattr(frappe.local, "request", None), frappe.local.form_dict)
        try:
            with self.as_user(user):
                frappe.local.request = self._request_4742()
                frappe.local.form_dict = frappe._dict(retry_record=rec_name)
                return frappe.handler.execute_cmd(FORM_METHOD), None
        except Exception as e:  # noqa: BLE001 - the refusal is the observation
            return None, e
        finally:
            frappe.local.request, frappe.local.form_dict = saved

    def _assert_refused_4742(self, rec, outcome):
        result, error = outcome
        self.assertIsNone(result)
        self.assertIsInstance(error, frappe.PermissionError)
        rec.reload()
        self.assertEqual((rec.status, rec.last_retry_date), ("Scheduled", None))
        self.assertEqual(self._batches_4659(), {})

    def _audit_rows_4742(self, user):
        rows = frappe.get_all("API Audit Log", filters={"user": user}, fields=["details"])
        details = [json.loads(row.details or "{}") for row in rows]
        return [d for d in details if d.get("function") == "execute_payment_retry"]

    # --- who may call it --------------------------------------------------

    def test_every_role_profile_and_guest(self):
        # Not due, so an admitted caller changes nothing and one record serves all of them.
        rec = self._due_record_4659(next_retry_date=add_days(today(), 3))
        profiles = set(AuthorizationPolicy.ROLE_PROFILE_SECURITY_MAPPING)
        self.assertLessEqual(ALREADY_ALLOWED | {STAFF, "Verenigingen Member", "Verenigingen Volunteer"}, profiles)
        callers = {profile: self._user_4742(profile) for profile in sorted(profiles)}
        callers["Guest"] = "Guest"
        callers["bare Member role"] = self._user_4742(roles=[Roles.VERENIGINGEN_MEMBER])
        # A bare role never clears HIGH or CRITICAL; the exception keeps to that.
        callers["bare Staff role"] = self._user_4742(roles=[Roles.VERENIGINGEN_STAFF])
        callers["bare System Manager"] = self._user_4742(roles=[Roles.SYSTEM_MANAGER])
        # These two may write the record, so only the admission itself can refuse them.
        custom = self._custom_staff_role_profile_4742()
        callers["custom profile"] = self._user_4742(custom)
        callers["Chapter Board and custom profile"] = self._user_4742(
            "Verenigingen Chapter Board Member", custom
        )
        for who in ("custom profile", "Chapter Board and custom profile"):
            with self.as_user(callers[who]):
                self.assertTrue(frappe.has_permission("SEPA Payment Retry", "write", doc=rec.name), "setup")

        admitted = set()
        for who, user in callers.items():
            with self.subTest(caller=who):
                result, error = self._dispatch_4742(user, rec.name)
                if error is None:
                    self.assertEqual(result["error"]["code"], "RETRY_NOT_DUE")
                    admitted.add(who)
                else:
                    self._assert_refused_4742(rec, (result, error))
        self.assertEqual(admitted, ALREADY_ALLOWED | {STAFF})

    def test_guest_is_also_refused_by_the_decorator_itself(self):
        """The command handler already stops a Guest; an in-process call must not get through either."""
        rec = self._due_record_4659()
        with self.as_user("Guest"), self.assertRaises(frappe.PermissionError):
            frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
        self.assertEqual(self._batches_4659(), {})

    def test_staff_clearance_is_not_raised(self):
        self.assertNotIn(
            SecurityLevel.CRITICAL, AuthorizationPolicy.ROLE_PROFILE_SECURITY_MAPPING[STAFF]
        )
        endpoint = frappe.get_attr(FORM_METHOD)
        self.assertEqual(endpoint._security_level, SecurityLevel.CRITICAL)
        self.assertEqual(endpoint._operation_type, OperationType.FINANCIAL)
        rec = self._due_record_4659()
        batch = frappe.new_doc("Direct Debit Batch")
        with self.as_user(self._user_4742(STAFF)):
            self.assertFalse(can_clear_security_level(DirectDebitBatch.generate_sepa_xml))
            with self.assertRaises(frappe.PermissionError):
                batch.generate_sepa_xml()
            with self.assertRaises(frappe.PermissionError):
                self.manager.schedule_retry(rec.invoice, "X", "y")

    # --- the record itself ------------------------------------------------
    # Not due, so only the check on the record can refuse: later on, the batch insert would too.

    def test_staff_who_cannot_open_the_record_is_refused(self):
        rec = self._due_record_4659(next_retry_date=add_days(today(), 3))
        user = self._user_4742(STAFF)
        frappe.get_doc(
            {
                "doctype": "User Permission",
                "user": user,
                "allow": "Member",
                "for_value": self.sepa.create_test_member(first_name="Elsewhere").name,
                "apply_to_all_doctypes": 1,
            }
        ).insert()
        with self.as_user(user):
            self.assertTrue(frappe.has_permission("SEPA Payment Retry", "write"), "setup")
            self.assertFalse(frappe.has_permission("SEPA Payment Retry", "read", doc=rec.name), "setup")
        self._assert_refused_4742(rec, self._dispatch_4742(user, rec.name))

    def test_a_reader_without_write_is_refused(self):
        rec = self._due_record_4659(next_retry_date=add_days(today(), 3))
        user = self._user_4742(STAFF)
        frappe.db.delete("Has Role", {"parent": user, "role": Roles.VERENIGINGEN_STAFF})
        frappe.clear_cache(user=user)
        frappe.share.add_docshare("SEPA Payment Retry", rec.name, user, read=1)
        with self.as_user(user):
            self.assertTrue(frappe.has_permission("SEPA Payment Retry", "read", doc=rec.name), "setup")
        self._assert_refused_4742(rec, self._dispatch_4742(user, rec.name))

    # --- the other CRITICAL protections still apply to Staff ----------------

    def test_other_critical_protections_apply_to_staff(self):
        rec = self._due_record_4659()
        staff = self._user_4742(STAFF)
        endpoint = frappe.get_attr(FORM_METHOD)
        # POST only at dispatch: frappe checks the CSRF token on every unsafe method.
        self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[endpoint], ["POST"])
        self.assertNotIn(endpoint, frappe.guest_methods)

        with self.subTest("method"):
            with self.as_user(staff), patch.object(
                frappe.local, "request", self._request_4742("GET"), create=True
            ):
                with self.assertRaisesRegex(frappe.PermissionError, "GET"):
                    endpoint(retry_record=rec.name)
        with self.subTest("ip allowlist"):
            with patch.dict(frappe.local.conf, {"critical_api_ip_allowlist": ["198.51.100.1"]}):
                outcome = self._dispatch_4742(staff, rec.name)
            self._assert_refused_4742(rec, outcome)
            self.assertIn("network location", str(outcome[1]))
        with self.subTest("rate limit"):
            self._teardown_rate_limit_mocking()  # lifts the harness's own stub
            refused = RateLimitResult(False, 6, 5, 60, limit_type="interactive")
            with patch.object(
                get_security_framework().rate_limiter, "check_rate_limit", return_value=refused
            ) as limiter:
                outcome = self._dispatch_4742(staff, rec.name)
            self.assertTrue(limiter.called)
            self._assert_refused_4742(rec, outcome)
            self.assertIn("Rate limit", str(outcome[1]))
        with self.subTest("input validation"):
            with patch.object(
                get_security_framework().input_validator, "validate", side_effect=frappe.ValidationError("bad")
            ):
                _result, error = self._dispatch_4742(staff, rec.name)
            self.assertIsInstance(error, frappe.ValidationError)
        self.assertEqual(self._batches_4659(), {})

    # --- all the way through ------------------------------------------------

    def test_staff_retry_submits_the_batch_and_says_the_file_is_still_missing(self):
        self.expectErrorLog("Direct Debit Batch SEPA Generation Deferred")
        rec = self._due_record_4659()
        staff = self._user_4742(STAFF)
        outside = []
        real_connect = socket.socket.connect

        def _loopback_only(sock, address):
            if sock.family != socket.AF_UNIX and address[0] not in ("127.0.0.1", "::1", "localhost"):
                outside.append(address)
                raise OSError("blocked by test")
            return real_connect(sock, address)

        with patch.object(socket.socket, "connect", _loopback_only):
            result, error = self._dispatch_4742(staff, rec.name)

        self.assertIsNone(error)
        self.assertEqual(outside, [])
        ((batch_name, docstatus),) = self._batches_4659().items()
        self.assertIs(result["success"], True, result)
        self.assertEqual((result["data"], docstatus), ({"batch": batch_name, "sepa_file_generated": False}, 1))
        rec.reload()
        self.assertEqual((rec.status, rec.modified_by), ("Retried", staff))

        # Submitting never gave Staff the CRITICAL file generation (#1224), nor does this.
        batch = frappe.get_doc("Direct Debit Batch", batch_name)
        self.assertEqual((batch.owner, batch.sepa_file_generated), (staff, 0))
        self.assertIn("SEPA file was not generated", batch.batch_log)
        self.assertIn("SEPA file was not generated", result["meta"]["message"])
        self.assertNotIn("Treasurer", result["meta"]["message"], "other profiles may generate it too")

        (audit,) = self._audit_rows_4742(staff)
        self.assertEqual(audit.get("admitted_via"), "alternative_admission")
        self.assertEqual(audit.get("security_level"), "critical")

    def test_control_treasurer_retry_generates_the_file(self):
        rec = self._due_record_4659()
        treasurer = self._user_4742(TREASURER)
        try:
            result, error = self._dispatch_4742(treasurer, rec.name)
        finally:
            # Written with raw SQL, so the harness does not see it; tearDown commits this delete.
            frappe.db.delete("SEPA Batch Upload Log", {"uploaded_by": treasurer})
        self.assertIsNone(error)
        ((batch_name, docstatus),) = self._batches_4659().items()
        self.assertEqual(
            (docstatus, frappe.db.get_value("Direct Debit Batch", batch_name, "sepa_file_generated")), (1, 1)
        )
        self.assertEqual(result["data"], {"batch": batch_name, "sepa_file_generated": True})
        self.assertNotIn("not generated", result["meta"]["message"])
