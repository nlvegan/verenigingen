"""An executed termination request stays readable for the board of the member's chapter.

Executing a termination disables the member's Chapter Member row, and with it the rule that
shows a board the requests of its own members. The board of a chapter the member belonged to
when the request was made keeps READ of that request once it is executed: in the list and as
a document, by one rule. Nothing else comes with it: no write, not the Member record, nothing
for the board of another chapter (not even one the member had asked to join), and a request
that was not executed keeps the rule it had.

Where the member belonged is recorded on the request itself at insert (member_chapters), by
the request and not by its author.

Personas come from the app's provisioning (create_test_board_member, role profiles); chapter
memberships are added, ended and asked for through the Chapter document; terminations run
through TerminationExecutionService (execute_real_termination). PROBE SHORTCUTS, stated:
- the Rejected request gets its status by a direct write;
- the patch tests empty the recorded chapters by deleting the child rows directly, to stand in
  for a request stored before the field existed.
Calls are in-process as the persona (frappe.set_user).
"""

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin
from verenigingen.tests.support.termination_request import (
    create_draft_termination_request,
    execute_real_termination,
)
from verenigingen.utils.constants import Roles

DT = "Membership Termination Request"
CHILD = "Membership Termination Request Chapter"
HISTORY = "Chapter Membership History"


class TestExecutedTerminationRequestBoardRead(MemberOwnershipProbeMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self.chapter_x = self.create_test_chapter()
        self.chapter_y = self.create_test_chapter()
        seat = self.create_test_board_member
        self.users = {
            "x_basic": seat(self.chapter_x.name, permissions_level="Basic").user,
            "x_admin": seat(self.chapter_x.name, permissions_level="Admin").user,
            "y_seat": seat(self.chapter_y.name, permissions_level="Admin").user,
            "staff": self._staff_user("StaffEtr", role=Roles.VERENIGINGEN_STAFF),
            "treasurer": self._user_linked_to_own_member(
                "TreasEtr", "Verenigingen Member", "Verenigingen Treasurer"
            )[0],
        }
        plain_user, plain_member = self._plain_member_linked_user("PlainEtr")
        self.add_member_to_test_chapter(plain_member.name, self.chapter_x.name)
        self.users["plain_member"] = plain_user

        # Executed for a member of X.
        self.left = self._member_in_etr("LeftX", self.chapter_x)
        # Never executed, and the member is no longer in X: a Draft and a Rejected request.
        self.draft_gone = self._member_in_etr("DraftGone", self.chapter_x)
        self.rejected_gone = self._member_in_etr("RejectedGone", self.chapter_x)
        # Still a member of X with an open request: today's rule.
        self.open_in_x = self._member_in_etr("OpenInX", self.chapter_x)
        # Left X before the request was made, a member of Y since.
        self.moved = self._member_in_etr("MovedToY", self.chapter_x)
        self._leave_etr(self.moved, self.chapter_x)
        self.add_member_to_test_chapter(self.moved, self.chapter_y.name)
        # A member of X who had asked to join Y and was not yet accepted there.
        self.applicant = self._member_in_etr("AskedY", self.chapter_x)
        asked = frappe.get_doc("Chapter", self.chapter_y.name).member_manager.request_to_join(
            self.applicant, notify=False
        )
        self.assertTrue(asked.get("success"), asked)

        self.requests = {
            "draft_gone": create_draft_termination_request(self, self.draft_gone).name,
            "rejected_gone": create_draft_termination_request(self, self.rejected_gone).name,
            "open_in_x": create_draft_termination_request(self, self.open_in_x).name,
        }
        frappe.db.set_value(DT, self.requests["rejected_gone"], "status", "Rejected")
        self._leave_etr(self.draft_gone, self.chapter_x)
        self._leave_etr(self.rejected_gone, self.chapter_x)
        self.requests["executed_x"] = execute_real_termination(self, self.left, today()).name
        self.requests["executed_moved"] = execute_real_termination(self, self.moved, today()).name
        self.requests["executed_applicant"] = execute_real_termination(self, self.applicant, today()).name
        frappe.clear_cache()

    # --- fixtures -----------------------------------------------------------

    def _member_in_etr(self, first_name, chapter):
        member = self.create_test_member(first_name=first_name, status="Active")
        self.add_member_to_test_chapter(member.name, chapter.name)
        return member.name

    def _leave_etr(self, member_name, chapter):
        self.assertTrue(frappe.get_doc("Chapter", chapter.name).remove_member(member_name, "moved away"))

    def _history_etr(self, member_name, chapter):
        return frappe.get_all(
            HISTORY,
            filters={"parent": member_name, "chapter_name": chapter.name, "assignment_type": "Member"},
            fields=["name", "status", "start_date", "end_date"],
        )

    def _recorded_etr(self, label):
        return frappe.get_all(
            CHILD, filters={"parent": self.requests[label], "parenttype": DT}, pluck="chapter", order_by="idx asc"
        )

    def _forget_recorded_etr(self, *labels):
        for label in labels:
            frappe.db.delete(CHILD, {"parent": self.requests[label], "parenttype": DT})

    def _listed_etr(self, persona):
        """Labels of this test's requests the persona's list shows; None when the list is refused."""
        with self.set_user(self.users[persona]):
            try:
                names = set(frappe.get_list(DT, pluck="name", limit_page_length=0))
            except frappe.PermissionError:
                return None
        return {label for label, name in self.requests.items() if name in names}

    def _readable_etr(self, persona, ptype="read"):
        user = self.users[persona]
        return {
            label
            for label, name in self.requests.items()
            if frappe.has_permission(DT, ptype, doc=frappe.get_doc(DT, name), user=user)
        }

    # --- the stored facts the rule reads -------------------------------------

    def test_fixture_execution_disables_the_row_and_the_request_names_the_chapter(self):
        self.assertEqual(frappe.db.get_value(DT, self.requests["executed_x"], "status"), "Executed")
        rows = frappe.get_all(
            "Chapter Member", {"member": self.left, "parent": self.chapter_x.name}, ["enabled", "status"]
        )
        self.assertEqual([(r.enabled, r.status) for r in rows], [(0, "Inactive")])
        x, y = self.chapter_x.name, self.chapter_y.name
        self.assertEqual(
            {label: self._recorded_etr(label) for label in self.requests},
            {
                "executed_x": [x],
                "executed_moved": [y],
                "executed_applicant": [x],
                "draft_gone": [x],
                "rejected_gone": [x],
                "open_in_x": [x],
            },
        )

    def test_the_history_alone_cannot_tell_an_applicant_from_a_member(self):
        """Why the chapters are recorded on the request: after the termination the entry of the chapter
        the member had only asked to join reads like the entry of the chapter the member was in."""
        closed = {
            chapter.name: [(e.status, str(e.end_date)) for e in self._history_etr(self.applicant, chapter)]
            for chapter in (self.chapter_x, self.chapter_y)
        }
        self.assertEqual(closed[self.chapter_x.name], [("Quit", today())])
        self.assertEqual(closed[self.chapter_y.name], closed[self.chapter_x.name])

    # --- the rule ------------------------------------------------------------

    def test_board_of_the_members_chapter_lists_and_reads_the_executed_request(self):
        for persona in ("x_basic", "x_admin"):
            with self.subTest(persona=persona):
                expected = {"executed_x", "executed_applicant", "open_in_x"}
                self.assertEqual(self._listed_etr(persona), expected)
                self.assertEqual(self._readable_etr(persona), expected)

    def test_board_of_another_chapter_reads_only_its_own_members_request(self):
        """Y sees the member who was in Y; not X's member, and not the one who had asked to join Y."""
        self.assertEqual(self._listed_etr("y_seat"), {"executed_moved"})
        self.assertEqual(self._readable_etr("y_seat"), {"executed_moved"})

    def test_the_form_opens_with_the_reason_and_without_the_member(self):
        from frappe.desk.form.load import getdoc

        with self.set_user(self.users["x_basic"]):
            already = len(frappe.response.get("docs") or [])
            getdoc(DT, self.requests["executed_x"])
            docs = list(frappe.response.docs)[already:]
        self.assertEqual([(d.doctype, d.name) for d in docs], [(DT, self.requests["executed_x"])])
        self.assertEqual(docs[0].termination_reason, "Test termination")
        self.assertEqual(docs[0].member, self.left)

    def test_the_executed_request_is_read_only_for_that_board(self):
        for persona in ("x_basic", "x_admin"):
            for ptype in ("write", "delete", "create", "submit", "cancel", "print", "email", "export"):
                with self.subTest(persona=persona, ptype=ptype):
                    self.assertNotIn("executed_x", self._readable_etr(persona, ptype))
        with self.set_user(self.users["x_admin"]):
            doc = frappe.get_doc(DT, self.requests["executed_x"])
            doc.execution_notes = "edited by the board"
            with self.assertRaises(frappe.PermissionError):
                doc.save()
        self.assertFalse(frappe.db.get_value(DT, self.requests["executed_x"], "execution_notes"))

    def test_the_member_record_does_not_come_back_with_the_request(self):
        for persona in ("x_basic", "x_admin"):
            user = self.users[persona]
            with self.subTest(persona=persona):
                with self.set_user(user):
                    listed = frappe.get_list("Member", pluck="name", limit_page_length=0)
                self.assertNotIn(self.left, listed)
                self.assertFalse(
                    frappe.has_permission("Member", "read", doc=frappe.get_doc("Member", self.left), user=user)
                )
                # Control: a member still in X is readable, so the refusal above is the rule.
                self.assertTrue(
                    frappe.has_permission(
                        "Member", "read", doc=frappe.get_doc("Member", self.open_in_x), user=user
                    )
                )

    def test_others_see_what_they_saw(self):
        everything = set(self.requests)
        for persona, expected in (("staff", everything), ("treasurer", everything), ("plain_member", None)):
            with self.subTest(persona=persona):
                self.assertEqual(self._listed_etr(persona), expected)
                self.assertEqual(self._readable_etr(persona), expected or set())

    def test_list_and_document_agree_for_every_persona(self):
        for persona in self.users:
            with self.subTest(persona=persona):
                self.assertEqual(self._listed_etr(persona) or set(), self._readable_etr(persona))

    # --- the recorded chapters are the system's ------------------------------

    def test_chapters_sent_by_the_author_are_replaced_at_insert(self):
        user = self.users["x_admin"]
        with self.set_user(user):
            request = frappe.get_doc(
                {
                    "doctype": DT,
                    "member": self.open_in_x,
                    "termination_type": "Voluntary",
                    "termination_reason": "sent with another chapter",
                    "request_date": today(),
                    "requested_by": user,
                    "member_chapters": [{"chapter": self.chapter_y.name}],
                }
            ).insert()
        self.requests["sent_with_y"] = request.name
        self.assertEqual(self._recorded_etr("sent_with_y"), [self.chapter_x.name])

    def test_recorded_chapters_cannot_be_changed_afterwards(self):
        with self.set_user(self.users["x_admin"]):
            request = frappe.get_doc(DT, self.requests["open_in_x"])
            request.append("member_chapters", {"chapter": self.chapter_y.name})
            with self.assertRaises(frappe.CannotChangeConstantError):
                request.save()
        self.assertEqual(self._recorded_etr("open_in_x"), [self.chapter_x.name])

    # --- requests stored before the field existed ----------------------------

    def test_patch_fills_what_the_stored_facts_settle_and_leaves_the_rest(self):
        from verenigingen.patches.v2_2.record_member_chapters_on_termination_requests import execute

        self._forget_recorded_etr("executed_x", "executed_applicant", "open_in_x", "rejected_gone")
        self.assertEqual(self._listed_etr("x_basic"), {"open_in_x"})
        execute()
        execute()  # a second run adds nothing
        x, y = self.chapter_x.name, self.chapter_y.name
        self.assertEqual(
            {label: self._recorded_etr(label) for label in self.requests},
            {
                "executed_x": [x],  # the history names one chapter
                "executed_applicant": [],  # it names X and Y alike: not settled, left empty
                "open_in_x": [x],  # still open: where the member is now
                "rejected_gone": [],  # never executed
                "executed_moved": [y],  # had rows: untouched
                "draft_gone": [x],
            },
        )
        self.assertEqual(self._listed_etr("x_basic"), {"executed_x", "open_in_x"})
        self.assertEqual(self._listed_etr("y_seat"), {"executed_moved"})
