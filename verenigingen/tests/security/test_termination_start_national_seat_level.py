"""Who may START a termination for a member, by board seat.

A seat on a chapter's board may start one for the members of that chapter. A seat on the
national board chapter reaches the members of every other chapter only when its Chapter
Role has permissions_level Financial or Admin; a national seat of level Basic has what any
chapter seat has: the members of the chapters where it sits. The level is read from the
seat on the national chapter, so an Admin seat on another chapter does not lift a national
Basic seat. Staff and the treasurer start none (they approve); administrators start any.

Personas come from the app's own provisioning (create_test_board_member, role profiles).
The national chapter is a test chapter named in Verenigingen Settings for the test
(uncommitted, rolled back at teardown). PROBE SHORTCUT, stated: the persona with seats on
two boards gets its second seat by appending a board row to the chapter and saving it,
the same write create_test_board_member makes for the first seat.

The endpoints are called in-process as the persona (frappe.set_user); the security-tier
wrapper is short-circuited under test, so what refuses here is the scope check itself.
"""

import frappe
from frappe.utils import today

from verenigingen.permissions import can_access_termination_functions, can_terminate_member
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin
from verenigingen.utils.constants import Roles

DT = "Membership Termination Request"
REFUSAL = "You don't have permission to terminate this member"
UNKNOWN_MEMBER = "MEMBER-DOES-NOT-EXIST-NSL"


class TestTerminationStartNationalSeatLevel(MemberOwnershipProbeMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self.chapter_x = self.create_test_chapter()
        self.chapter_y = self.create_test_chapter()
        self.national = self.create_test_chapter()
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", self.national.name)
        frappe.clear_cache(doctype="Verenigingen Settings")

        self.targets = {
            "x": self._member_in_nsl("TargetX", self.chapter_x),
            "y": self._member_in_nsl("TargetY", self.chapter_y),
            "national": self._member_in_nsl("TargetN", self.national),
            "none": self.create_test_member(first_name="TargetNone", status="Active").name,
        }
        seat = self.create_test_board_member
        self.users = {
            "national_basic": seat(self.national.name, permissions_level="Basic").user,
            "national_financial": seat(self.national.name, permissions_level="Financial").user,
            "national_admin": seat(self.national.name, permissions_level="Admin").user,
            "x_basic": seat(self.chapter_x.name, permissions_level="Basic").user,
            "x_admin": seat(self.chapter_x.name, permissions_level="Admin").user,
            "x_admin_national_basic": self._x_admin_with_national_basic_seat_nsl(),
            "staff": self._staff_user("StaffNsl", role=Roles.VERENIGINGEN_STAFF),
            "treasurer": self._user_linked_to_own_member(
                "TreasNsl", "Verenigingen Member", "Verenigingen Treasurer"
            )[0],
            "administrator": self._staff_user("AdminNsl"),
        }
        frappe.clear_cache()

    # --- fixtures -----------------------------------------------------------

    def _member_in_nsl(self, first_name, chapter):
        member = self.create_test_member(first_name=first_name, status="Active")
        self.add_member_to_test_chapter(member.name, chapter.name)
        return member.name

    def _x_admin_with_national_basic_seat_nsl(self):
        holder = self.create_test_board_member(self.chapter_x.name, permissions_level="Admin")
        basic_role = "Test Board Approver Basic"
        self._ensure_board_approver_role(basic_role, "Basic")
        national = frappe.get_doc("Chapter", self.national.name)
        national.append(
            "board_members",
            {"volunteer": holder.volunteer, "chapter_role": basic_role, "from_date": today(), "is_active": 1},
        )
        national.save(ignore_permissions=True)
        return holder.user

    def _new_request_nsl(self, member_name, user):
        return frappe.get_doc(
            {
                "doctype": DT,
                "member": member_name,
                "termination_type": "Voluntary",
                "termination_reason": "start scope",
                "request_date": today(),
                "requested_by": user,
            }
        )

    def _insert_as_nsl(self, persona, target):
        """("inserted", name), ("scope refusal", text) from the request's own check, or ("document
        refusal", text) from the doctype's permission rule, which runs first and stops a caller
        without association-wide access to requests (a plain chapter seat)."""
        user = self.users[persona]
        with self.set_user(user):
            try:
                return ("inserted", self._new_request_nsl(self.targets[target], user).insert().name)
            except frappe.PermissionError as e:
                return ("document refusal", str(e))
            except frappe.ValidationError as e:
                return ("scope refusal", str(e))

    def _decisions_nsl(self, persona):
        return {t: bool(can_terminate_member(name, self.users[persona])) for t, name in self.targets.items()}

    # --- the fixture is what it claims ---------------------------------------

    def test_fixture_national_basic_seat_is_a_fully_provisioned_national_seat(self):
        """So a refusal below is the level, not a missing role or a missing seat."""
        from verenigingen.services.volunteer.expense_approval_limits import get_seat_permission_levels

        user = self.users["national_basic"]
        self.assertEqual(get_seat_permission_levels(user, self.national.name), {"Basic"})
        self.assertIn(Roles.NATIONAL_BOARD_MEMBER, frappe.get_roles(user))
        self.assertTrue(can_access_termination_functions(user))
        mixed = self.users["x_admin_national_basic"]
        self.assertEqual(get_seat_permission_levels(mixed, self.national.name), {"Basic"})
        self.assertEqual(get_seat_permission_levels(mixed, self.chapter_x.name), {"Admin"})

    # --- the decision --------------------------------------------------------

    def test_national_basic_seat_does_not_reach_members_of_other_chapters(self):
        self.assertEqual(
            self._decisions_nsl("national_basic"), {"x": False, "y": False, "national": True, "none": False}
        )

    def test_national_financial_and_admin_seats_reach_every_member(self):
        for persona in ("national_financial", "national_admin"):
            with self.subTest(persona=persona):
                self.assertEqual(
                    self._decisions_nsl(persona), {"x": True, "y": True, "national": True, "none": True}
                )

    def test_admin_seat_on_another_chapter_does_not_lift_a_national_basic_seat(self):
        self.assertEqual(
            self._decisions_nsl("x_admin_national_basic"), {"x": True, "y": False, "national": True, "none": False}
        )

    def test_chapter_seats_keep_their_own_chapter_only(self):
        for persona in ("x_basic", "x_admin"):
            with self.subTest(persona=persona):
                self.assertEqual(
                    self._decisions_nsl(persona), {"x": True, "y": False, "national": False, "none": False}
                )

    def test_staff_and_treasurer_start_none_and_administrator_any(self):
        for persona, expected in (("staff", False), ("treasurer", False), ("administrator", True)):
            with self.subTest(persona=persona):
                self.assertEqual(
                    self._decisions_nsl(persona), {t: expected for t in self.targets}
                )

    # --- the national chapter setting, and a lookup that fails ---------------

    def test_without_a_national_chapter_no_seat_reaches_beyond_its_own_chapters(self):
        """Unset, and naming a chapter that does not exist: a plain False, no error."""
        for value in ("", "No Such Chapter NSL"):
            frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", value)
            frappe.clear_cache(doctype="Verenigingen Settings")
            for persona in ("national_basic", "national_financial", "national_admin"):
                with self.subTest(setting=value, persona=persona):
                    self.assertEqual(
                        self._decisions_nsl(persona),
                        {"x": False, "y": False, "national": True, "none": False},
                    )

    def test_a_failing_seat_level_lookup_raises_instead_of_answering(self):
        """A refusal by error, not a False that reads like a decision (and never a True)."""
        import MySQLdb

        from verenigingen.tests.fixtures.driver_lock_fault import driver_fault

        with driver_fault(
            1205, frames={"get_seat_permission_levels"}, match="`tabChapter Board Member`", persistent=True
        ) as fired:
            with self.assertRaises((MySQLdb.Error, frappe.QueryTimeoutError)):
                can_terminate_member(self.targets["y"], self.users["national_admin"])
        self.assertTrue(fired, "the injected fault never fired: the lookup under test did not run")

    # --- the real entries ----------------------------------------------------

    def test_request_insert_follows_the_decision(self):
        cases = (
            ("national_basic", "y", "scope refusal"),
            ("national_basic", "x", "scope refusal"),
            ("national_basic", "none", "scope refusal"),
            ("national_basic", "national", "inserted"),
            ("national_financial", "none", "inserted"),
            ("national_financial", "y", "inserted"),
            ("national_admin", "x", "inserted"),
            ("x_admin_national_basic", "y", "scope refusal"),
            ("x_basic", "x", "inserted"),
            ("x_admin", "y", "document refusal"),
            ("administrator", "y", "inserted"),
        )
        for persona, target, expected in cases:
            with self.subTest(persona=persona, target=target):
                frappe.db.savepoint("nsl_insert")
                try:
                    outcome, detail = self._insert_as_nsl(persona, target)
                    self.assertEqual(outcome, expected, msg=detail)
                    if expected == "scope refusal":
                        self.assertIn(REFUSAL, detail)
                    if expected != "inserted":
                        self.assertFalse(frappe.db.exists(DT, {"member": self.targets[target]}))
                finally:
                    frappe.db.rollback(save_point="nsl_insert")

    def test_disciplinary_initiation_follows_the_decision(self):
        from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request import (
            initiate_disciplinary_termination,
        )

        for persona, succeeds in (("national_basic", False), ("national_financial", True)):
            with self.subTest(persona=persona), self.set_user(self.users[persona]):
                result = initiate_disciplinary_termination(
                    member=self.targets["y"], reason="start scope", evidence="documented"
                )
                self.assertEqual(bool(result.get("success")), succeeds, msg=result)
                if not succeeds:
                    self.assertIn(REFUSAL, result["error"])
                    self.assertFalse(frappe.db.exists(DT, {"member": self.targets["y"]}))

    def test_direct_termination_is_refused_for_a_national_basic_seat(self):
        from verenigingen.api.termination_api import execute_safe_termination

        with self.set_user(self.users["national_basic"]):
            result = execute_safe_termination(self.targets["y"], "Voluntary")
        self.assertEqual(result, {"success": False, "error": REFUSAL})
        self.assertEqual(frappe.db.get_value("Member", self.targets["y"], "status"), "Active")

    def test_button_check_follows_the_decision(self):
        from verenigingen.permissions import can_terminate_member_api

        for persona, expected in (("national_basic", False), ("national_admin", True)):
            with self.subTest(persona=persona), self.set_user(self.users[persona]):
                self.assertEqual(bool(can_terminate_member_api(self.targets["y"])), expected)

    def test_suspension_check_follows_the_same_scope(self):
        """Suspending uses the termination decision as its scope, so it moves with it."""
        from verenigingen.api.suspension_api import can_suspend_member

        for persona, expected in (("national_basic", False), ("national_admin", True)):
            with self.subTest(persona=persona), self.set_user(self.users[persona]):
                result = can_suspend_member(self.targets["y"])
                self.assertEqual(bool(result["data"]["can_suspend"]), expected, msg=result)

    # --- no existence oracle -------------------------------------------------

    def test_unknown_member_and_forbidden_member_are_refused_alike(self):
        from verenigingen.permissions import can_terminate_member_api

        observed = {}
        with self.set_user(self.users["national_basic"]):
            for label, name in (("forbidden", self.targets["y"]), ("unknown", UNKNOWN_MEMBER)):
                frappe.clear_messages()
                errors_before = frappe.db.count("Error Log")
                answer = can_terminate_member_api(name)
                observed[label] = {
                    "answer": answer,
                    "messages": [m.get("message") for m in frappe.message_log],
                    "error_logs": frappe.db.count("Error Log") - errors_before,
                }
        frappe.clear_messages()
        self.assertEqual(observed["forbidden"], {"answer": False, "messages": [], "error_logs": 0})
        self.assertEqual(observed["unknown"], observed["forbidden"])

    def test_a_name_that_is_no_member_is_refused_for_a_seat_that_reaches_everyone(self):
        """The doctype's own name is the one value a bare existence check answers for."""
        for name in ("Member", "", UNKNOWN_MEMBER):
            with self.subTest(name=name):
                self.assertFalse(can_terminate_member(name, self.users["national_admin"]))
