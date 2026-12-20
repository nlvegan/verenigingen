# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt

"""
#4245: the staff "Approve Volunteer" action queues a standalone volunteer's account.

A guest volunteer application queues nothing (account_deferral_service); approval is the explicit
action `approve_volunteer_application`, the Volunteer-form twin of Activate Volunteer on a Member. The
application is created through the real guest endpoint, then approved through the whitelisted
endpoint. The RQ push is withheld (a bench worker would race the assertions); rows are asserted.
"""

import threading
from unittest.mock import patch

import frappe
from frappe.utils import today

from verenigingen.api.volunteer_application import submit_volunteer_application
from verenigingen.services.member.account.account_creation_api import get_requestable_volunteer_roles
from verenigingen.services.volunteer.account_deferral_service import defer_account_until_approval
from verenigingen.services.volunteer.volunteer_approval_service import (
    approve_volunteer_application,
    can_approve_volunteer_application,
)
from verenigingen.tests.integration import test_application_record_approval as approval_base
from verenigingen.tests.utils.base import VereningingenTestCase

ACR = "Account Creation Request"
NOTHING = {"can_approve": False, "email_has_user": False}
UNAPPROVABLE = "This volunteer is not an application awaiting approval."


class TestApproveStandaloneVolunteer4245(approval_base.ApprovalCase):
    def setUp(self):
        super().setUp()
        previous_skip = frappe.flags.get("skip_volunteer_account_creation")
        self.addCleanup(setattr, frappe.flags, "skip_volunteer_account_creation", previous_skip)
        frappe.flags.skip_volunteer_account_creation = False
        # Mock justified: Infrastructure - the RQ push; a bench worker would race the assertions.
        patcher = patch("frappe.enqueue")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _apply_as_guest(self):
        email = f"approvevol.{frappe.generate_hash(length=8).lower()}@example.com"
        self._request_from_fresh_ip()
        with self.as_user("Guest"):
            result = submit_volunteer_application(
                first_name="Nova",
                last_name="Volunteer",
                email=email,
                birth_date="1990-05-01",
                motivation="help",
                time_commitment="11-20",
            )
        self.assertTrue(result.get("success"), result)
        name = frappe.db.get_value("Volunteer", {"email": email}, "name")
        self.track_doc("Volunteer", name)
        return name, email

    def _acrs(self, volunteer):
        rows = frappe.get_all(ACR, {"source_record": volunteer}, ["name", "role_profile", "request_type"])
        for row in rows:
            self.track_doc(ACR, row.name)
        return rows

    def _restricted_user(self):
        user = frappe.new_doc("User")
        user.email = f"nogate.{frappe.generate_hash(length=8).lower()}@example.com"
        user.first_name = "NoGate"
        user.send_welcome_email = 0
        # The Staff profile clears the HIGH security tier (a profile is what grants it), so the User-create
        # gate under test is what refuses.
        user.role_profile_name = "Verenigingen Staff"
        user.insert()
        self.track_doc("User", user.name)
        return user.name

    def test_approve_queues_exactly_one_request_with_the_volunteer_role_and_profile(self):
        name, email = self._apply_as_guest()
        self.assertEqual(self._acrs(name), [], "the guest submission itself queues nothing")

        with self.as_user("Administrator"):
            result = approve_volunteer_application(name)

        rows = self._acrs(name)
        self.assertEqual(len(rows), 1)
        self.assertEqual(result["request_name"], rows[0].name)
        self.assertEqual((rows[0].request_type, rows[0].role_profile), ("Volunteer", "Verenigingen Volunteer"))
        roles = frappe.get_all("Account Creation Request Role", {"parent": rows[0].name}, pluck="role")
        self.assertIn("Verenigingen Volunteer", roles)

    def test_a_second_approve_queues_no_second_request(self):
        name, _email = self._apply_as_guest()
        with self.as_user("Administrator"):
            approve_volunteer_application(name)
            with self.assertRaises(frappe.ValidationError) as ctx:
                approve_volunteer_application(name)
        self.assertIn(UNAPPROVABLE, str(ctx.exception))
        self.assertEqual(len(self._acrs(name)), 1)

    def test_a_caller_without_the_user_create_gate_is_refused_and_queues_nothing(self):
        name, _email = self._apply_as_guest()
        attacker = self._restricted_user()
        with self.as_user(attacker):
            self.assertFalse(frappe.has_permission("User", "create"), "fixture: the attacker lacks the gate")
            with self.assertRaises(frappe.PermissionError) as ctx:
                approve_volunteer_application(name)
        self.assertIn("not permitted to approve", str(ctx.exception))
        self.assertEqual(self._acrs(name), [])

    def test_unknown_and_real_volunteer_are_refused_alike_for_a_caller_without_the_gate(self):
        name, _email = self._apply_as_guest()
        attacker = self._restricted_user()
        seen = []
        for target in (name, "VOL-DOES-NOT-EXIST"):
            with self.as_user(attacker):
                log_length = len(frappe.local.message_log)
                with self.assertRaises(frappe.PermissionError) as ctx:
                    approve_volunteer_application(target)
                # Read AFTER the call: a row this very call logs must be seen (before the call it never is).
                queries = frappe.db.sql_list("SELECT COUNT(*) FROM `tabError Log`")
                messages = [m.get("message") for m in frappe.local.message_log[log_length:]]
                del frappe.local.message_log[log_length:]
                seen.append((type(ctx.exception), str(ctx.exception), messages, queries))
        # Error Log is non-transactional and cumulative, so compare what each call ADDED, not the totals.
        added = [seen[1][3][0] - seen[0][3][0]]
        self.assertEqual(seen[0][:3], seen[1][:3])
        self.assertEqual(added, [0], "the second (unknown) call logged an Error Log row the first did not")

    def test_unknown_and_unapprovable_volunteer_are_refused_alike_for_a_permitted_caller(self):
        name, _email = self._apply_as_guest()
        with self.as_user("Administrator"):
            approve_volunteer_application(name)
            outcomes = []
            for target in (name, "VOL-DOES-NOT-EXIST"):
                with self.assertRaises(frappe.ValidationError) as ctx:
                    approve_volunteer_application(target)
                outcomes.append((type(ctx.exception), str(ctx.exception)))
        self.assertEqual(outcomes[0], outcomes[1])

    def test_a_volunteer_linked_to_a_member_is_not_approved_here(self):
        """Control with a real row: a member's volunteer follows the member's approval / Activate."""
        name, _email = self._apply_as_guest()
        member = self.factory.create_test_member()
        self.track_doc("Member", member.name)
        frappe.db.set_value("Volunteer", name, "member", member.name)  # probe shortcut: link set directly
        with self.as_user("Administrator"):
            with self.assertRaises(frappe.ValidationError) as ctx:
                approve_volunteer_application(name)
        self.assertIn(UNAPPROVABLE, str(ctx.exception))
        self.assertEqual(self._acrs(name), [])

    def test_an_extra_role_the_caller_may_not_grant_is_refused(self):
        name, _email = self._apply_as_guest()
        with self.as_user("Administrator"):
            with self.assertRaises(frappe.PermissionError):
                approve_volunteer_application(name, additional_roles=["System Manager"])
        self.assertEqual(self._acrs(name), [])

    def test_the_endpoint_is_whitelisted_and_post_only(self):
        self.assertIn(approve_volunteer_application, frappe.whitelisted)
        frappe.is_whitelisted(approve_volunteer_application)  # raises PermissionError when refused
        self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[approve_volunteer_application], ("POST",))

    def test_a_volunteer_whose_status_moved_off_new_can_still_be_approved(self):
        """Probe shortcut: the status is set directly. Pending approval does not depend on the status
        (maintainer, 2026-12-13); re-adding a status check refuses this."""
        name, _email = self._apply_as_guest()
        frappe.db.set_value("Volunteer", name, "status", "Active")
        with self.as_user("Administrator"):
            approve_volunteer_application(name)
        self.assertEqual(len(self._acrs(name)), 1)

    def test_an_applicant_whose_email_already_has_a_user_is_refused_with_a_distinct_message(self):
        """Control with a real User row for the volunteer's email: refused, nothing linked, no roles."""
        name, email = self._apply_as_guest()
        user = frappe.get_doc(
            {"doctype": "User", "email": email, "first_name": "Existing", "send_welcome_email": 0}
        )
        user.insert()
        self.track_doc("User", user.name)
        roles_before = sorted(frappe.get_all("Has Role", {"parent": email, "parenttype": "User"}, pluck="role"))
        with self.as_user("Administrator"):
            with self.assertRaises(frappe.ValidationError) as ctx:
                approve_volunteer_application(name)
        self.assertIn("already has a user account", str(ctx.exception))
        self.assertNotIn(UNAPPROVABLE, str(ctx.exception))
        self.assertEqual(self._acrs(name), [])
        self.assertFalse(frappe.db.get_value("Volunteer", name, "user"), "nothing is linked")
        self.assertEqual(sorted(frappe.get_all("Has Role", {"parent": email, "parenttype": "User"}, pluck="role")), roles_before, "no role was granted")

    def test_the_button_is_offered_only_while_the_server_would_accept(self):
        name, email = self._apply_as_guest()
        with self.as_user("Administrator"):
            self.assertEqual(can_approve_volunteer_application(name), {"can_approve": True, "email_has_user": False})
            approve_volunteer_application(name)
            self.assertEqual(can_approve_volunteer_application(name), NOTHING, "an open request hides the button")
            self.assertEqual(can_approve_volunteer_application("VOL-DOES-NOT-EXIST"), NOTHING)
        self._acrs(name)
        other, other_email = self._apply_as_guest()
        user = frappe.get_doc({"doctype": "User", "email": other_email, "first_name": "Has", "send_welcome_email": 0})
        user.insert()
        self.track_doc("User", user.name)
        with self.as_user("Administrator"):
            self.assertEqual(
                can_approve_volunteer_application(other),
                {"can_approve": False, "email_has_user": True},
                "an email with a User hides the button and says why",
            )
        pending, _pending_email = self._apply_as_guest()
        with self.as_user(self._restricted_user()):
            self.assertEqual(can_approve_volunteer_application(pending), NOTHING, "no gate: never offered")
        self.assertIn(can_approve_volunteer_application, frappe.whitelisted)

    def _system_manager_without_profile_4263(self):
        """The #4263 viewer: User-create permission (so the form's pre-check passes) but no role profile,
        so the HIGH security tier refused the read-only button check."""
        user = frappe.new_doc("User")
        user.email = f"sysmgr.{frappe.generate_hash(length=8).lower()}@example.com"
        user.first_name = "SysMgr"
        user.send_welcome_email = 0
        user.append("roles", {"role": "System Manager"})
        user.insert()
        self.track_doc("User", user.name)
        return user.name

    def _dispatch_button_check_4263(self, volunteer):
        """The real request path (frappe.handler.execute_cmd): whitelist and HTTP-method checks included."""
        from frappe.handler import execute_cmd

        self._request_from_fresh_ip("POST")
        previous = frappe.local.form_dict
        frappe.local.form_dict = frappe._dict(volunteer=volunteer)
        try:
            return execute_cmd(
                "verenigingen.services.volunteer.volunteer_approval_service.can_approve_volunteer_application"
            )
        finally:
            frappe.local.form_dict = previous

    def test_a_viewer_without_a_role_profile_gets_the_answer_not_a_tier_refusal_4263(self):
        """The check is a read-only boolean its own User-create test already decides; the tier decorator
        made the Volunteer form pop a 'Not permitted' dialog for such a viewer. Real dispatch."""
        name, _email = self._apply_as_guest()
        viewer = self._system_manager_without_profile_4263()
        with self.as_user(viewer):
            self.assertTrue(frappe.has_permission("User", "create"), "fixture: the form's pre-check passes")
            self.assertEqual(
                self._dispatch_button_check_4263(name), {"can_approve": True, "email_has_user": False}
            )
            self.assertEqual(self._dispatch_button_check_4263("VOL-DOES-NOT-EXIST"), NOTHING)
        with self.as_user(self._restricted_user()):
            self.assertEqual(self._dispatch_button_check_4263(name), NOTHING, "no gate: False, not an error")

    def test_the_button_check_stays_reachable_by_dispatch_4263(self):
        frappe.is_whitelisted(can_approve_volunteer_application)  # raises PermissionError when refused
        self.assertIn(can_approve_volunteer_application, frappe.whitelisted)
        self.assertEqual(
            frappe.allowed_http_methods_for_whitelisted_func[can_approve_volunteer_application], ("POST",)
        )

    def test_the_validated_extra_roles_reach_the_request(self):
        name, _email = self._apply_as_guest()
        with self.as_user("Administrator"):
            offered = [role for role in get_requestable_volunteer_roles() if role != "Verenigingen Volunteer"]
            self.assertTrue(offered, "fixture: Administrator is offered at least one extra role")
            approve_volunteer_application(name, additional_roles=[offered[0]])
        request = self._acrs(name)[0].name
        roles = frappe.get_all("Account Creation Request Role", {"parent": request}, pluck="role")
        self.assertIn(offered[0], roles)

    def test_a_caller_without_the_gate_never_hears_that_the_email_has_a_user(self):
        """The existing-User message is for callers who passed the gate; a gate-less caller gets the gate's
        refusal, and the button endpoint says nothing either."""
        name, email = self._apply_as_guest()
        user = frappe.get_doc({"doctype": "User", "email": email, "first_name": "Has", "send_welcome_email": 0})
        user.insert()
        self.track_doc("User", user.name)
        attacker = self._restricted_user()
        with self.as_user(attacker):
            with self.assertRaises(frappe.PermissionError) as ctx:
                approve_volunteer_application(name)
            self.assertEqual(can_approve_volunteer_application(name), NOTHING)
        self.assertIn("not permitted to approve", str(ctx.exception))
        self.assertNotIn("already has a user account", str(ctx.exception))


def _as_admin_session_4245(site, body, out, key):
    """Run `body()` on its own DB session (a thread has its own frappe.local) at REPEATABLE READ, the
    production default. Raw COMMIT/ROLLBACK on purpose: the sessions must see each other's rows."""
    try:
        frappe.init(site=site)
        frappe.connect()
        frappe.set_user("Administrator")
        frappe.flags.in_test = True  # the account request must not commit by itself
        frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 10")
        frappe.db.sql("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        frappe.db.sql("COMMIT")
        out[key] = body()
    except Exception as exc:  # reported to the asserting thread
        out[key] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            frappe.db.sql("ROLLBACK")
        finally:
            frappe.destroy()


def _on_own_as_admin_session_4245(site, body, key):
    out = {}
    worker = threading.Thread(target=_as_admin_session_4245, args=(site, body, out, key))
    worker.start()
    worker.join(60)
    return out[key]


class TestConcurrentApproveIsSerialised4245(VereningingenTestCase):
    """Two real sessions at REPEATABLE READ. A has read something (its snapshot exists), then B approves
    and commits, then A approves. A plain FOR UPDATE on the Volunteer row does not help A: the lock is
    granted, but its duplicate check still reads the old snapshot and misses B's request."""

    def setUp(self):
        super().setUp()
        self.site = frappe.local.site
        patcher = patch("frappe.enqueue")  # Mock justified: Infrastructure - the RQ push
        patcher.start()
        self.addCleanup(patcher.stop)

    def _committed_volunteer(self):
        email = f"race4245.{frappe.generate_hash(length=8).lower()}@example.com"

        def body():
            volunteer = frappe.get_doc(
                {
                    "doctype": "Volunteer",
                    "volunteer_name": "Race Volunteer",
                    "email": email,
                    "status": "New",
                    "start_date": today(),
                }
            )
            defer_account_until_approval(volunteer)
            volunteer.insert()
            frappe.db.sql("COMMIT")
            return volunteer.name

        name = _on_own_as_admin_session_4245(self.site, body, "setup")
        self.addCleanup(self._remove_committed, name)
        return name

    def _remove_committed(self, name):
        def body():
            frappe.db.sql("DELETE FROM `tabAccount Creation Request Role` WHERE parent IN "
                          "(SELECT name FROM `tabAccount Creation Request` WHERE source_record = %s)", (name,))
            frappe.db.sql("DELETE FROM `tabAccount Creation Request` WHERE source_record = %s", (name,))
            frappe.db.sql("DELETE FROM `tabVolunteer` WHERE name = %s", (name,))
            frappe.db.sql("COMMIT")

        _on_own_as_admin_session_4245(self.site, body, "cleanup")

    def test_an_approve_whose_snapshot_predates_a_committed_approve_queues_nothing(self):
        name = self._committed_volunteer()
        a_has_snapshot, b_committed = threading.Event(), threading.Event()
        outcome = {}

        def session_a():
            frappe.db.sql("SELECT name FROM `tabAccount Creation Request` LIMIT 1")  # the snapshot
            a_has_snapshot.set()
            b_committed.wait(30)
            try:
                return approve_volunteer_application(name)
            except frappe.ValidationError as exc:
                return f"refused: {exc}"

        def session_b():
            a_has_snapshot.wait(30)
            try:
                return approve_volunteer_application(name)
            finally:
                frappe.db.sql("COMMIT")
                b_committed.set()

        threads = [
            threading.Thread(target=lambda: outcome.update(a=_run(session_a, "a"))),
            threading.Thread(target=lambda: outcome.update(b=_run(session_b, "b"))),
        ]

        def _run(body, key):
            out = {}
            _as_admin_session_4245(self.site, body, out, key)
            return out[key]

        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(90)

        self.assertIn("request_name", outcome["b"], outcome)
        self.assertEqual(outcome["a"], f"refused: {UNAPPROVABLE}", outcome)

        def count():
            return frappe.db.count("Account Creation Request", {"source_record": name})

        self.assertEqual(_on_own_as_admin_session_4245(self.site, count, "count"), 1)

    def test_an_approve_waits_for_a_session_holding_the_volunteer_row(self):
        """The row lock is what serialises two truly simultaneous approvals (both checks pass before
        either inserts). A second session takes the row FIRST; the approve must run into it and time out
        having queued nothing."""
        name = self._committed_volunteer()
        holding, release = threading.Event(), threading.Event()

        def holder():
            frappe.db.sql("SELECT name FROM `tabVolunteer` WHERE name = %s FOR UPDATE", (name,))
            holding.set()
            release.wait(30)

        def approver():
            holding.wait(30)
            frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 2")
            try:
                return approve_volunteer_application(name)
            finally:
                release.set()

        out = {}
        threads = [
            threading.Thread(target=_as_admin_session_4245, args=(self.site, holder, out, "holder")),
            threading.Thread(target=_as_admin_session_4245, args=(self.site, approver, out, "approver")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)

        self.assertIn("QueryTimeoutError", str(out["approver"]), out)

        def count():
            return frappe.db.count("Account Creation Request", {"source_record": name})

        self.assertEqual(_on_own_as_admin_session_4245(self.site, count, "count"), 0)

    def test_an_approve_does_not_lock_unrelated_account_requests(self):
        """The blocking-request check is a locking read; without an index on source_record it scans, and so
        locks, EVERY request row until the approve commits (the queue wait can hold it for a minute)."""
        mine = self._committed_volunteer()
        other = self._committed_volunteer()

        def approve_other_and_commit():
            approve_volunteer_application(other)
            frappe.db.sql("COMMIT")

        _on_own_as_admin_session_4245(self.site, approve_other_and_commit, "other")
        holding, done = threading.Event(), threading.Event()

        def approve_and_hold():
            approve_volunteer_application(mine)
            holding.set()
            done.wait(30)

        def write_unrelated():
            holding.wait(30)
            frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 2")
            try:
                frappe.db.sql(
                    "UPDATE `tabAccount Creation Request` SET priority = priority WHERE source_record = %s",
                    (other,),
                )
                return "written"
            finally:
                done.set()

        out = {}
        threads = [
            threading.Thread(target=_as_admin_session_4245, args=(self.site, approve_and_hold, out, "hold")),
            threading.Thread(target=_as_admin_session_4245, args=(self.site, write_unrelated, out, "write")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)

        self.assertEqual(out["write"], "written", out)
