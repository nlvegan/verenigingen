"""#3203: a 1213 deadlock must escape the two membership-duration handlers that swallowed it.

``Membership.update_member_duration`` (run from ``on_submit``) and
``MemberDurationService.update_duration`` both ended in a bare ``except Exception`` that turned a
lock error raised by ``update_member_duration_fields`` (which #2817 now lets escape) back into a
value. A 1213 has rolled the whole transaction back, so carrying on is wrong. Ordinary errors keep
being swallowed ("don't fail the membership submission").

A 1205 does NOT abort the submit (maintainer ruling on #3203): the duration update runs in a
savepoint that is rolled back, and an Error Log row is written. ``test_1205_*`` pin that.

The fault is injected at the DRIVER (``frappe.db.execute_query`` raises a real OperationalError and
frappe's own dispatch converts 1213/1205 into QueryDeadlockError/QueryTimeoutError), below every
swallow layer, and only while the named handler frame is on the stack.
"""

import traceback
from unittest.mock import patch

import frappe

from verenigingen.services.member.utils.member_duration_service import MemberDurationService
from verenigingen.tests.utils.base import VereningingenTestCase

DUPLICATE_MARKER = "injected for #3203"


def _fault_inside_frame_3203(frame_name, errno, hits):
    """Fail every statement naming tabMember/tabMembership while ``frame_name`` is on the stack
    (never while a failure is being recorded). Appends to ``hits`` each time it fires."""
    real = frappe.db.execute_query

    def execute_query(query, values=None):
        names = [f.name for f in traceback.extract_stack()]
        if frame_name in names and "log_error" not in names and "`tabMember" in str(query):
            hits.append(errno)
            raise frappe.db.OperationalError(errno, f"{DUPLICATE_MARKER} {errno}")
        return real(query, values)

    return patch.object(frappe.db, "execute_query", execute_query)


def _fault_after_member_write_3203(frame_name, errno, snapshots):
    """Let the first ``UPDATE tabMember`` issued under ``frame_name`` run (it really writes), then
    fail the NEXT statement naming tabMember/tabMembership. Models a 1205 that lands inside
    ``Member.save()`` after it has already written the row. ``snapshots`` receives the Member's
    ``modified`` as read just BEFORE that write (``"before"``) and at the moment the fault fires
    (``"at_fault"``), read through the unpatched driver call."""
    real = frappe.db.execute_query
    state = {"wrote": False}

    def read_modified():
        real("select modified from `tabMember` where name=%s", (frappe.flags._fault_member_3203,))
        return frappe.db._cursor.fetchone()[0]

    def execute_query(query, values=None):
        names = [f.name for f in traceback.extract_stack()]
        if frame_name in names and "log_error" not in names and "`tabMember" in str(query):
            if not state["wrote"]:
                if str(query).lstrip().upper().startswith("UPDATE `TABMEMBER`"):
                    state["wrote"] = True
                    snapshots["before"] = read_modified()
                return real(query, values)
            snapshots["at_fault"] = read_modified()
            raise frappe.db.OperationalError(errno, f"{DUPLICATE_MARKER} {errno}")
        return real(query, values)

    return patch.object(frappe.db, "execute_query", execute_query)


class TestMembershipDurationLockErrors3203(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(
            first_name="Duration",
            last_name="Lock",
            email=f"duration.lock.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
        )
        self.membership_type = self.create_test_membership_type(
            membership_type_name=f"MDurType{frappe.generate_hash(length=6)}",
        )

    def _draft_membership(self):
        return self.create_test_membership(
            member=self.member.name, membership_type=self.membership_type.name
        )

    # ---------------------------------------------------------------- Membership.update_member_duration

    def test_1213_during_member_duration_update_aborts_the_submit(self):
        membership = self._draft_membership()
        hits = []
        with _fault_inside_frame_3203("update_member_duration", 1213, hits):
            with self.assertRaises(frappe.QueryDeadlockError):
                membership.submit()
        self.assertTrue(hits, "the injected 1213 never fired inside update_member_duration")

    def test_control_ordinary_error_during_member_duration_update_lets_submit_succeed(self):
        membership = self._draft_membership()
        self.expectErrorLog(DUPLICATE_MARKER)
        hits = []
        with _fault_inside_frame_3203("update_member_duration", 2013, hits):
            membership.submit()
        self.assertTrue(hits, "the injected 2013 never fired inside update_member_duration")
        self.assertEqual(frappe.db.get_value("Membership", membership.name, "docstatus"), 1)

    def test_1213_during_current_plan_update_aborts_the_submit(self):
        membership = self._draft_membership()
        hits = []
        with _fault_inside_frame_3203("update_member_current_membership_plan", 1213, hits):
            with self.assertRaises(frappe.QueryDeadlockError):
                membership.submit()
        self.assertTrue(hits, "the injected 1213 never fired inside update_member_current_membership_plan")

    def test_control_ordinary_error_during_current_plan_update_lets_submit_succeed(self):
        membership = self._draft_membership()
        self.expectErrorLog(DUPLICATE_MARKER)
        hits = []
        with _fault_inside_frame_3203("update_member_current_membership_plan", 2013, hits):
            membership.submit()
        self.assertTrue(hits, "the injected 2013 never fired inside update_member_current_membership_plan")
        self.assertEqual(frappe.db.get_value("Membership", membership.name, "docstatus"), 1)

    def test_1205_during_current_plan_update_is_swallowed_today(self):
        """Characterisation of UNRULED behaviour (#3203): same ruling question as for 1205 above."""
        membership = self._draft_membership()
        self.expectErrorLog(DUPLICATE_MARKER)
        hits = []
        with _fault_inside_frame_3203("update_member_current_membership_plan", 1205, hits):
            membership.submit()
        self.assertTrue(hits)
        self.assertEqual(frappe.db.get_value("Membership", membership.name, "docstatus"), 1)

    def test_1205_during_member_duration_update_does_not_abort_the_submit(self):
        """Fault: the FIRST statement naming tabMember/tabMembership under ``update_member_duration``
        (the Member load) raises a real 1205, so the handler runs with nothing partly applied."""
        membership = self._draft_membership()
        self.expectErrorLog(DUPLICATE_MARKER)
        logged_before = self._error_log_count("Membership duration update timed out")
        hits = []
        with _fault_inside_frame_3203("update_member_duration", 1205, hits):
            membership.submit()
        self.assertTrue(hits)
        self.assertEqual(frappe.db.get_value("Membership", membership.name, "docstatus"), 1)
        self.assertGreater(self._error_log_count("Membership duration update timed out"), logged_before)

    def test_1205_inside_member_save_rolls_back_the_partial_write_and_submit_succeeds(self):
        """Fault: ``_fault_after_member_write_3203`` lets the first ``UPDATE tabMember`` under
        ``update_member_duration`` (Member.save()'s row write, which sets
        cumulative_membership_duration) execute for real, then raises a real 1205 on the next
        tabMember/tabMembership statement of that save. The savepoint must undo the write."""
        membership = self._draft_membership()
        frappe.flags._fault_member_3203 = self.member.name
        self.addCleanup(frappe.flags.pop, "_fault_member_3203", None)
        self.expectErrorLog(DUPLICATE_MARKER)
        snapshots = {}
        duration_before = frappe.db.get_value("Member", self.member.name, "cumulative_membership_duration")
        logged_before = self._error_log_count("Membership duration update timed out")
        with _fault_after_member_write_3203("update_member_duration", 1205, snapshots):
            membership.submit()
        self.assertIn("at_fault", snapshots, "the 1205 never fired after a Member write")
        self.assertNotEqual(
            snapshots["at_fault"],
            snapshots["before"],
            "control: the partial write was not visible when the fault fired, so the test proves nothing",
        )
        self.assertEqual(frappe.db.get_value("Membership", membership.name, "docstatus"), 1)
        self.assertEqual(
            frappe.db.get_value("Member", self.member.name, "modified"),
            snapshots["before"],
            "the partly-applied Member save survived the 1205",
        )
        member_row = frappe.db.get_value(
            "Member",
            self.member.name,
            ["cumulative_membership_duration", "current_membership_plan"],
            as_dict=True,
        )
        self.assertEqual(member_row.cumulative_membership_duration, duration_before)
        # Written earlier in the same submit, before the savepoint: the rollback must not undo it.
        self.assertEqual(member_row.current_membership_plan, membership.name)
        self.assertGreater(self._error_log_count("Membership duration update timed out"), logged_before)

    @staticmethod
    def _error_log_count(title_prefix):
        return frappe.db.count("Error Log", {"method": ["like", f"{title_prefix}%"]})

    # ---------------------------------------------------------------- MemberDurationService.update_duration

    def test_1213_in_service_update_duration_propagates(self):
        member_doc = frappe.get_doc("Member", self.member.name)
        hits = []
        with _fault_inside_frame_3203("update_duration", 1213, hits):
            with self.assertRaises(frappe.QueryDeadlockError):
                MemberDurationService().update_duration(member_doc)
        self.assertTrue(hits, "the injected 1213 never fired inside update_duration")

    def test_control_ordinary_error_in_service_update_duration_returns_failure(self):
        member_doc = frappe.get_doc("Member", self.member.name)
        self.expectErrorLog(DUPLICATE_MARKER)
        hits = []
        with _fault_inside_frame_3203("update_duration", 2013, hits):
            result = MemberDurationService().update_duration(member_doc)
        self.assertTrue(hits, "the injected 2013 never fired inside update_duration")
        self.assertFalse(result["success"])

    def test_1205_in_service_update_duration_returns_failure_and_logs(self):
        """Fault: first tabMember statement under ``update_duration`` raises a real 1205."""
        member_doc = frappe.get_doc("Member", self.member.name)
        self.expectErrorLog(DUPLICATE_MARKER)
        logged_before = self._error_log_count("Member Duration Service: lock wait timeout")
        hits = []
        with _fault_inside_frame_3203("update_duration", 1205, hits):
            result = MemberDurationService().update_duration(member_doc)
        self.assertTrue(hits)
        self.assertFalse(result["success"])
        self.assertGreater(self._error_log_count("Member Duration Service: lock wait timeout"), logged_before)

    def test_1205_inside_service_member_save_rolls_back_the_partial_write(self):
        """Fault: as above, injected after Member.save()'s first real ``UPDATE tabMember``."""
        member_doc = frappe.get_doc("Member", self.member.name)
        row_before = frappe.db.get_value(
            "Member",
            self.member.name,
            ["cumulative_membership_duration", "current_membership_plan"],
            as_dict=True,
        )
        frappe.flags._fault_member_3203 = self.member.name
        self.addCleanup(frappe.flags.pop, "_fault_member_3203", None)
        self.expectErrorLog(DUPLICATE_MARKER)
        logged_before = self._error_log_count("Member Duration Service: lock wait timeout")
        snapshots = {}
        with _fault_after_member_write_3203("update_duration", 1205, snapshots):
            result = MemberDurationService().update_duration(member_doc)
        self.assertIn("at_fault", snapshots, "the 1205 never fired after a Member write")
        self.assertNotEqual(snapshots["at_fault"], snapshots["before"], "control: no partial write seen")
        self.assertFalse(result["success"])
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "modified"), snapshots["before"])
        row_after = frappe.db.get_value(
            "Member",
            self.member.name,
            ["cumulative_membership_duration", "current_membership_plan"],
            as_dict=True,
        )
        self.assertEqual(row_after, row_before)
        self.assertGreater(self._error_log_count("Member Duration Service: lock wait timeout"), logged_before)
