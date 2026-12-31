"""#3286: who may approve a Membership Termination Request.

Maintainer ruling (2026-11-25): chapter board members (for members of their OWN chapter),
national board members, and staff and up (Verenigingen Staff, Verenigingen Administrator,
System Manager). TerminationApprovalService.APPROVAL_ROLES named "Board Member" and
"Chapter Administrator", neither of which is a Role, and the whitelisted approve_request was
critical_api (CRITICAL tier), which no board or plain Staff profile clears.

Every case is the real flow: a real werkzeug POST through frappe.handler.execute_cmd
(``run_doc_method``), first ``submit_for_approval`` as an administrator, then
``approve_request`` as the caller under test, with ``frappe.flags.in_test = False`` so the
security wrapper is not short-circuited. Callers are real users with real Role Profiles and
real board seats (create_test_board_member); the member sits in chapter A through a real
Chapter Member row.

Probe shortcut, stated: the national-board user is a chapter-B seat holder that is then
given the "Verenigingen National Board Member" profile (assign_role_profile_to_user), the
call the role-profile sync makes for a seat on the national chapter, rather than a seat on
the configured national chapter.

Layers: a board member of ANOTHER chapter is already refused earlier, by the doctype's
controller permission check (run_doc_method loads the doc with check_permission=True); the
service-level test below is what pins the scope check of validate_approver_permissions
itself, for internal and queued callers that never pass through run_doc_method.
"""

import json

import frappe
from frappe.utils import today
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.services.approval import TerminationApprovalService
from verenigingen.setup.role_profile_setup import assign_role_profile_to_user
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin
from verenigingen.utils.constants import Roles

DT = "Membership Termination Request"
UNKNOWN_REQUEST = "MTR-DOES-NOT-EXIST-3286"
CAN_APPROVE_CMD_4290 = (
    "verenigingen.verenigingen.doctype.membership_termination_request."
    "membership_termination_request.can_current_user_approve"
)


class TestTerminationApproverRoles3286(MemberOwnershipProbeMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self.chapter_a = self.create_test_chapter()
        self.chapter_b = self.create_test_chapter()
        self.member = self.create_test_member(first_name="Term", last_name="Target3286", status="Active")
        self.add_member_to_test_chapter(self.member.name, self.chapter_a.name)

        self.own_board = self.create_test_board_member(self.chapter_a.name).user
        self.other_board = self.create_test_board_member(self.chapter_b.name).user
        self.national = self.create_test_board_member(self.chapter_b.name).user
        assign_role_profile_to_user(self.national, "Verenigingen National Board Member")
        self.staff = self._staff_user("Staff3286", role=Roles.VERENIGINGEN_STAFF)
        self.admin = self._staff_user("Admin3286")
        self.plain_member = self._plain_member_linked_user("Plain3286")[0]
        self.volunteer = self._volunteer_without_seat_3286()

    # --- fixtures -----------------------------------------------------------

    def _volunteer_without_seat_3286(self):
        email, member = self._user_linked_to_own_member(
            "Vol3286", "Verenigingen Volunteer", "Verenigingen Volunteer"
        )
        self.create_test_volunteer(member_name=member.name)
        return email

    def _pending_request_3286(self, member=None):
        """A disciplinary request, created and submitted by the admin (the real submit path).

        A member may have only one open one (#4775), and several tests ask for a fresh one per user.
        PROBE SHORTCUT: the previous one is closed by a direct write."""
        frappe.db.set_value(
            DT,
            {"member": (member or self.member).name, "status": ["in", ["Draft", "Pending", "Approved"]]},
            "status",
            "Rejected",
        )
        with self.set_user(self.admin):
            doc = self._insert_request_3286(member)
        self.factory.track_document(DT, doc.name, priority=3)
        result = self._dispatch_3286(self.admin, doc.name, "submit_for_approval", {})
        self.assertEqual(result["outcome"], ("ok", ""), msg=result)
        self.assertEqual(frappe.db.get_value(DT, doc.name, "status"), "Pending")
        return doc.name

    def _insert_request_3286(self, member):
        return frappe.get_doc(
            {
                "doctype": DT,
                "member": (member or self.member).name,
                "termination_type": "Policy Violation",
                "termination_reason": "test",
                "disciplinary_documentation": "documented",
                "requested_by": self.admin,
                "request_date": today(),
                "secondary_approver": self.admin,
            }
        ).insert()

    def _dispatch_3286(self, user, name, method, args, http="POST", cmd="run_doc_method", form=None):
        """Real dispatch; returns every observable channel."""
        if form is None:
            form = {"dt": DT, "dn": name, "method": method}
            if args:
                form["args"] = json.dumps(args)
        env = EnvironBuilder(path=f"/api/method/{cmd}", data=form, method=http).get_environ()
        original, in_test = frappe.session.user, frappe.flags.in_test
        original_request = getattr(frappe.local, "request", None)
        saved_local = {k: getattr(frappe.local, k, None) for k in ("form_dict", "response", "message_log")}
        frappe.set_user(user)
        # Mock justified: Infrastructure - in_test=False makes execute_cmd run the real dispatch checks
        frappe.flags.in_test = False
        # Mock justified: Infrastructure - the request context the web server sets before execute_cmd
        frappe.local.request = Request(env)
        # Mock justified: Infrastructure - request-local form the web server sets before execute_cmd
        frappe.local.form_dict = frappe._dict(form)
        # Mock justified: Infrastructure - request-local response the web server sets before execute_cmd
        frappe.local.response = frappe._dict(docs=[])
        # Mock justified: Infrastructure - fresh request-local message log, read back for the refusal text
        frappe.local.message_log = []
        errors_before = frappe.db.count("Error Log")
        returned = None
        try:
            try:
                returned = frappe.handler.execute_cmd(cmd)
                outcome = ("ok", "")
            except Exception as exc:  # noqa: BLE001 - the exception class IS the observation
                outcome = (type(exc).__name__, str(exc))
            return {
                "outcome": outcome,
                "messages": [str(m) for m in frappe.local.message_log],
                "errors": frappe.db.count("Error Log") - errors_before,
                "http": frappe.local.response.get("http_status_code"),
                "message": returned,
            }
        finally:
            # Mock justified: Infrastructure - restore the test-mode flag turned off for dispatch
            frappe.flags.in_test = in_test
            # Mock justified: Infrastructure - a GET dispatch must not leak its method into later calls
            frappe.local.request = original_request
            for key, value in saved_local.items():
                # Mock justified: Infrastructure - put back the request-local state replaced for dispatch
                setattr(frappe.local, key, value)
            frappe.set_user(original)

    def _approve_3286(self, user, name, decision="approved", http="POST", notes="n"):
        return self._dispatch_3286(
            user, name, "approve_request", {"decision": decision, "notes": notes}, http=http
        )

    def _status_3286(self, name):
        return frappe.db.get_value(DT, name, ["status", "approved_by"], as_dict=True)

    def _assert_allowed_3286(self, user, label, decision="approved"):
        name = self._pending_request_3286()
        result = self._approve_3286(user, name, decision)
        self.assertEqual(result["outcome"], ("ok", ""), msg=f"{label}: {result}")
        state = self._status_3286(name)
        self.assertEqual(state.status, "Approved" if decision == "approved" else "Rejected", msg=label)
        self.assertEqual(state.approved_by, user, msg=label)

    def _assert_refused_3286(self, user, label, name=None):
        name = name or self._pending_request_3286()
        result = self._approve_3286(user, name)
        self.assertEqual(result["outcome"][0], "PermissionError", msg=f"{label}: {result}")
        state = self._status_3286(name)
        self.assertEqual(state.status, "Pending", msg=f"{label}: state changed")
        self.assertFalse(state.approved_by, msg=f"{label}: approver recorded")
        return result

    # --- the allowed set -----------------------------------------------------

    def test_board_member_of_the_members_own_chapter_may_approve(self):
        self._assert_allowed_3286(self.own_board, "own chapter board")

    def test_board_member_of_the_members_own_chapter_may_reject(self):
        self._assert_allowed_3286(self.own_board, "own chapter board (reject)", "rejected")

    def test_national_board_member_may_approve_any_member(self):
        self._assert_allowed_3286(self.national, "national board")

    def test_staff_may_approve(self):
        self._assert_allowed_3286(self.staff, "staff")

    def test_administrator_may_approve(self):
        self._assert_allowed_3286(self.admin, "administrator")

    # --- the refused set (state must not change) ----------------------------------

    def test_board_member_of_a_different_chapter_is_refused(self):
        self._assert_refused_3286(self.other_board, "other chapter board")

    def test_plain_member_is_refused(self):
        self._assert_refused_3286(self.plain_member, "plain member")

    def test_volunteer_without_a_board_seat_is_refused(self):
        self._assert_refused_3286(self.volunteer, "volunteer, no seat")

    def test_refused_caller_cannot_reject_either(self):
        name = self._pending_request_3286()
        result = self._approve_3286(self.other_board, name, "rejected")
        self.assertEqual(result["outcome"][0], "PermissionError", msg=result)
        self.assertEqual(self._status_3286(name).status, "Pending")

    def test_service_call_refuses_a_wrong_chapter_board_member(self):
        """The service itself refuses, not only the whitelisted wrapper (background / internal callers)."""
        name = self._pending_request_3286()
        with self.set_user(self.other_board):
            request = frappe.get_doc(DT, name)
            with self.assertRaises(frappe.ValidationError):
                TerminationApprovalService(request).approve_request("approved", "n")
        self.assertEqual(self._status_3286(name).status, "Pending")

    def test_service_accepts_the_national_board_role_on_its_own(self):
        """A user holding the National Board Member role (and no staff role) validates for any
        member. A real National profile also carries Staff, so only the service call isolates the
        role's own entry in the approver set."""
        user = self.create_test_user(
            f"natonly-3286-{frappe.generate_hash(length=6)}@example.org", roles=[Roles.NATIONAL_BOARD_MEMBER]
        ).name
        self.assertFalse(set(frappe.get_roles(user)) & Roles.ADMIN_ROLES)
        TerminationApprovalService().validate_approver_permissions(user, self.member.name)

    def test_service_refuses_a_chapter_board_user_without_a_member_context(self):
        """Scoped roles fail closed when no member is known."""
        with self.assertRaises(frappe.ValidationError):
            TerminationApprovalService().validate_approver_permissions(self.own_board)
        TerminationApprovalService().validate_approver_permissions(self.own_board, self.member.name)

    def test_the_approver_roles_are_real_roles(self):
        """The dead names ('Board Member', 'Chapter Administrator') are gone: every entry exists."""
        for role in TerminationApprovalService.APPROVAL_ROLES:
            self.assertTrue(frappe.db.exists("Role", role), msg=f"{role} is not a Role")

    # --- existence oracle -----------------------------------------------------------

    def test_refusal_does_not_depend_on_the_callers_chapter_for_an_unknown_request(self):
        """Control for the oracle comparison: what a forbidden caller sees for a REAL request and for
        an UNKNOWN one. Recorded, not equalised: a Frappe doc-method call loads the doc before any
        app code runs, so a missing name answers DoesNotExistError for every caller (framework
        behaviour, outside this change). What must hold is that the forbidden answer for a real
        request carries no request data and leaves no Error Log row."""
        name = self._pending_request_3286()
        for user in (self.other_board, self.plain_member, self.volunteer):
            with self.subTest(user=user):
                forbidden = self._approve_3286(user, name)
                self.assertEqual(forbidden["outcome"][0], "PermissionError", msg=forbidden)
                self.assertNotIn(self.member.name, str(forbidden))
                self.assertEqual(forbidden["errors"], 0, msg=forbidden)
                self.assertEqual(
                    forbidden["outcome"],
                    self._approve_3286(user, name)["outcome"],
                    "refusal text must be stable across repeats",
                )

    # --- round 2: GET, plain saves, Chapter Role.is_active, Treasurer ------------

    def test_approve_request_is_post_only_and_a_get_dispatch_is_refused(self):
        """GET skips Frappe's CSRF check (it only guards unsafe methods): approve must be POST."""
        from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request import (
            MembershipTerminationRequest,
        )

        fn = MembershipTerminationRequest.approve_request
        # list(): newer Frappe stores the allowed methods as a tuple, older ones as a list.
        self.assertEqual(list(frappe.allowed_http_methods_for_whitelisted_func[fn]), ["POST"])
        for user in (self.admin, self.staff, self.own_board):
            name = self._pending_request_3286()
            result = self._approve_3286(user, name, http="GET")
            self.assertEqual(result["outcome"][0], "PermissionError", msg=f"{user}: {result}")
            self.assertEqual(self._status_3286(name).status, "Pending", msg=f"{user}: GET approved")

    def _save_as_3286(self, user, name, **changes):
        """Plain doc.save() as `user` (no service). Returns the exception class name or None."""
        with self.set_user(user):
            doc = frappe.get_doc(DT, name)
            doc.update(changes)
            try:
                doc.save()
            except Exception as exc:  # noqa: BLE001 - the exception class IS the observation
                return type(exc).__name__
        return None

    def _assert_plain_save_refused_3286(self, user, label, **changes):
        name = self._pending_request_3286()
        before = frappe.db.get_value(DT, name, ["status", "termination_reason", "approved_by"], as_dict=True)
        refusal = self._save_as_3286(user, name, **changes)
        after = frappe.db.get_value(DT, name, ["status", "termination_reason", "approved_by"], as_dict=True)
        self.assertIsNotNone(refusal, msg=f"{label}: plain save was accepted")
        self.assertEqual(before, after, msg=f"{label}: state changed")

    def test_staff_and_national_cannot_flip_status_by_a_plain_save(self):
        for user in (self.staff, self.national, self.own_board):
            self._assert_plain_save_refused_3286(user, f"status flip by {user}", status="Rejected")

    def test_staff_and_national_cannot_edit_another_chapters_request(self):
        for user in (self.staff, self.national):
            self._assert_plain_save_refused_3286(user, f"edit by {user}", termination_reason="edited")

    def test_staff_and_national_cannot_create_a_request_for_another_chapter(self):
        for user in (self.staff, self.national):
            with self.set_user(user):
                with self.assertRaises(Exception, msg=f"{user} created a request"):
                    self._insert_request_3286(self.member)

    def test_board_member_of_the_own_chapter_may_still_plain_save_other_fields(self):
        """Control: the status guard must not break the own-chapter board member's edit."""
        name = self._pending_request_3286()
        self.assertIsNone(self._save_as_3286(self.own_board, name, termination_reason="edited"))
        self.assertEqual(frappe.db.get_value(DT, name, "termination_reason"), "edited")

    def test_a_deactivated_chapter_role_confers_no_approval_for_that_chapter(self):
        """Two seats: a live one in chapter B, one in chapter A on a role that is then deactivated."""
        user = self.other_board  # live seat in chapter B
        volunteer = frappe.db.get_value("Volunteer", {"member": frappe.db.get_value("Member", {"user": user})})
        role = frappe.get_doc(
            {
                "doctype": "Chapter Role",
                "role_name": f"Seat3286 {frappe.generate_hash(length=6)}",
                "permissions_level": "Admin",
                "is_active": 1,
            }
        ).insert()
        self.factory.track_document("Chapter Role", role.name, priority=3)
        chapter = frappe.get_doc("Chapter", self.chapter_a.name)
        chapter.append(
            "board_members",
            {"volunteer": volunteer, "chapter_role": role.name, "from_date": today(), "is_active": 1},
        )
        chapter.save()

        # control: while the role is active the seat in chapter A DOES let them approve
        self._assert_allowed_3286(user, "live seat in the member's chapter")

        role.reload()
        role.is_active = 0
        role.save()
        self.assertEqual(frappe.db.get_value("Chapter Role", role.name, "is_active"), 0)
        name = self._pending_request_3286()
        self.assertTrue(frappe.db.exists("Chapter Board Member", {"parent": self.chapter_b.name, "volunteer": volunteer, "is_active": 1}))
        self._assert_refused_3286(user, "seat on a deactivated Chapter Role", name=name)
        with self.assertRaises(frappe.ValidationError):
            TerminationApprovalService(frappe.get_doc(DT, name)).validate_approver_permissions(user)

    def test_a_treasurer_profile_user_may_approve(self):
        """Maintainer ruling 2026-11-26: the Treasurer carries Staff and National Board and may approve."""
        email, _member = self._user_linked_to_own_member("Treas3286", "Verenigingen Member", None)
        assign_role_profile_to_user(email, "Verenigingen Treasurer")
        self.assertTrue(
            {Roles.VERENIGINGEN_STAFF, Roles.NATIONAL_BOARD_MEMBER} <= set(frappe.get_roles(email)),
            msg=frappe.get_roles(email),
        )
        self._assert_allowed_3286(email, "treasurer")

    def test_approve_request_is_high_tier_and_not_labelled_as_an_admin_operation(self):
        """Maintainer ruling 2026-12-17 (#3317): the endpoint stays HIGH (chapter board, national board
        and staff must reach it) and its operation_type must not claim an operation that maps to the
        CRITICAL tier. `high_security_api` hardcodes HIGH, so an ADMIN (or FINANCIAL) label is a lie
        the Admin-label Tier Guard (#2774) refuses; the label only picks the rate-limit class.
        Reads the decorator's own metadata from the real controller method; callers' access is pinned
        by the dispatch tests above (own-chapter board, national board, staff are allowed there)."""
        from verenigingen.utils.security.api_security_framework import APISecurityFramework
        from verenigingen.utils.security.types import SecurityLevel
        from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request import (
            MembershipTerminationRequest,
        )

        fn = MembershipTerminationRequest.approve_request
        while not hasattr(fn, "_operation_type") and hasattr(fn, "__wrapped__"):
            fn = fn.__wrapped__
        self.assertEqual(fn._security_level, SecurityLevel.HIGH)
        self.assertNotEqual(
            APISecurityFramework.OPERATION_SECURITY_MAPPING[fn._operation_type],
            SecurityLevel.CRITICAL,
            msg=f"operation_type={fn._operation_type} maps to the CRITICAL tier",
        )

    def test_a_long_but_legal_approval_note_is_still_accepted(self):
        """Behaviour change of the MEMBER_DATA label (cap 5000, was 50000 under ADMIN): a 4900-char note
        approves. Passes on both labels, so it has no red; it pins that the cap did not undercut real use."""
        name = self._pending_request_3286()
        result = self._approve_3286(self.staff, name, notes="x" * 4900)
        self.assertEqual(result["outcome"], ("ok", ""), msg=result)
        self.assertEqual(self._status_3286(name).status, "Approved")

    def test_an_approval_note_over_the_member_data_cap_is_refused_and_not_applied(self):
        """InputValidator.MAX_LENGTHS keys on operation_type: MEMBER_DATA caps text at 5000, ADMIN at 50000.
        Red on the ADMIN label (a 5001-char note was accepted and the request approved)."""
        name = self._pending_request_3286()
        result = self._approve_3286(self.staff, name, notes="x" * 5001)
        self.assertNotEqual(result["outcome"][0], "ok", msg=result)
        self.assertIn("Text too long (max 5000 characters)", result["outcome"][1] + " ".join(result["messages"]))
        state = self._status_3286(name)
        self.assertEqual(state.status, "Pending")
        self.assertFalse(state.approved_by)


    # --- the form asks whether the caller may approve (the answer is the approval rule's) ---

    def _ask(self, user, name, http="POST"):
        return self._dispatch_3286(
            user, name, None, None, http=http, cmd=CAN_APPROVE_CMD_4290, form={"name": name}
        )

    def _share_read(self, name, user):
        """Let `user` READ the request, so the approval rule (not the read check) is what answers.

        PROBE SHORTCUT: a document share, the app's own way to let a non-seat holder see one request."""
        frappe.share.add(DT, name, user, read=1, flags={"ignore_share_permission": True})

    def _answer_and_outcome(self, user, label, shared=False):
        name = self._pending_request_3286()
        if shared:
            self._share_read(name, user)
        asked = self._ask(user, name)
        self.assertEqual(asked["outcome"], ("ok", ""), msg=f"{label}: {asked}")
        approved = self._approve_3286(user, name)
        self.assertEqual(
            asked["message"], approved["outcome"] == ("ok", ""), msg=f"{label}: answer vs approve {approved}"
        )
        return asked["message"]

    def test_the_answer_is_true_for_every_approver_and_equals_what_approving_does(self):
        for user, label in [
            (self.staff, "staff"),
            (self.admin, "administrator"),
            (self.national, "national board"),
            (self.own_board, "own chapter board"),
        ]:
            with self.subTest(label):
                self.assertIs(self._answer_and_outcome(user, label), True)

    def _bare_role_user_4290(self, label, role):
        """A user holding only the role, no Role Profile (so no HIGH tier through Rule 4)."""
        email = f"bare.{label}.{frappe.generate_hash(length=8)}@example.com"
        user = frappe.get_doc(
            {"doctype": "User", "email": email, "first_name": label, "send_welcome_email": 0}
        )
        user.append("roles", {"role": role})
        user.insert()
        self.factory.track_document("User", user.name, priority=3)
        return user.name

    def test_a_user_without_a_role_profile_gets_the_answer_approve_request_gives(self):
        """approve_request is HIGH tier; a bare role clears at most MEDIUM, so the answer must be False."""
        for role in ("System Manager", Roles.VERENIGINGEN_STAFF):
            with self.subTest(role):
                user = self._bare_role_user_4290("Bare", role)
                self.assertIs(self._answer_and_outcome(user, f"bare {role}"), False)

    def test_the_question_has_a_rate_limit_above_the_generic_bucket(self):
        from verenigingen.utils.security.rate_limit_engine import get_rate_limit_engine

        key = CAN_APPROVE_CMD_4290
        cor = get_rate_limit_engine()._get_cor_config(key)
        self.assertGreater(cor.get("rate_limit_calls"), 100)

    def test_the_answer_is_false_for_everyone_else_and_equals_what_approving_does(self):
        for user, label in [
            (self.other_board, "other chapter board"),
            (self.plain_member, "plain member"),
            (self.volunteer, "volunteer without a seat"),
        ]:
            with self.subTest(label):
                self.assertIs(self._answer_and_outcome(user, label, shared=True), False)

    def test_a_named_secondary_approver_without_an_approver_role_gets_false(self):
        name = self._pending_request_3286()
        frappe.db.set_value(DT, name, "secondary_approver", self.plain_member)
        self._share_read(name, self.plain_member)
        self.assertIs(self._ask(self.plain_member, name)["message"], False)
        self._assert_refused_3286(self.plain_member, "named secondary approver", name=name)

    def test_the_answer_comes_from_the_stored_request_not_from_client_sent_values(self):
        name = self._pending_request_3286()
        other = self.create_test_member(first_name="Other", last_name="Member4290", status="Active")
        self.add_member_to_test_chapter(other.name, self.chapter_b.name)
        form = {"name": name, "member": other.name, "doc": json.dumps({"member": other.name})}
        self._share_read(name, self.other_board)
        asked = self._dispatch_3286(
            self.other_board, name, None, None, cmd=CAN_APPROVE_CMD_4290, form=form
        )
        self.assertIs(asked["message"], False)

    def test_a_request_the_caller_cannot_read_and_an_unknown_one_both_answer_false(self):
        name = self._pending_request_3286()
        for user, target in [(self.plain_member, name), (self.staff, UNKNOWN_REQUEST)]:
            with self.subTest(target):
                asked = self._ask(user, target)
                self.assertEqual(asked["outcome"], ("ok", ""), msg=asked)
                self.assertIs(asked["message"], False)

    def test_asking_leaves_no_message_no_error_log_and_no_change(self):
        for user in (self.staff, self.other_board, self.plain_member):
            with self.subTest(user):
                name = self._pending_request_3286()
                self._share_read(name, user)
                before = frappe.db.get_value(DT, name, ["status", "modified"], as_dict=True)
                asked = self._ask(user, name)
                self.assertEqual(asked["messages"], [])
                self.assertEqual(asked["errors"], 0)
                self.assertEqual(frappe.db.get_value(DT, name, ["status", "modified"], as_dict=True), before)

    def test_a_guest_is_refused_and_the_endpoint_is_whitelisted(self):
        fn = frappe.get_attr(CAN_APPROVE_CMD_4290)
        self.assertIn(fn, frappe.whitelisted)
        name = self._pending_request_3286()
        self.assertNotEqual(self._ask("Guest", name)["outcome"], ("ok", ""))
