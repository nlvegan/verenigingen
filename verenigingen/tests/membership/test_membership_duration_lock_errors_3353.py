"""#3353: a 1213 deadlock must escape the remaining duration/coordination handlers.

Siblings of #3203. Each handler below ended in a bare ``except Exception`` that turned a 1213
(raised by a read or a save underneath it) into a log line plus a falsy return or a fall-through,
so the caller carried on, and committed, on a transaction MariaDB had already rolled back:

* ``Membership.on_submit``: the coordination check (``frappe.get_doc("Member", ...)``).
* ``MemberDurationService.calculate_cumulative_duration``.
* ``MemberDurationService.force_update_duration`` (both its calculation and its ``save()``).

Scope is 1213 only. 1205 policy for these handlers is not decided here, and ordinary errors keep
being swallowed (control tests).

The fault is injected at the DRIVER (``frappe.db.execute_query`` raises a real OperationalError and
frappe's own dispatch converts it into QueryDeadlockError), below every swallow layer. It fires once,
and only while the required frames are on the stack and the excluded ones are not.
"""

import traceback
from unittest.mock import patch

import frappe

from verenigingen.services.member.utils.member_duration_service import MemberDurationService
from verenigingen.tests.utils.base import VereningingenTestCase

MARKER_3353 = "injected for #3353"


def _fault_once_3353(required, errno, hits, excluded=(), needle="`tabMember"):
    """Raise ``errno`` on the first statement containing ``needle`` issued while every frame in
    ``required`` and none in ``excluded`` is on the stack (never while recording a failure)."""
    real = frappe.db.execute_query

    def execute_query(query, values=None):
        if not hits and needle in str(query):
            names = {f.name for f in traceback.extract_stack()}
            if set(required) <= names and not (set(excluded) & names) and "log_error" not in names:
                hits.append(errno)
                raise frappe.db.OperationalError(errno, f"{MARKER_3353} {errno}")
        return real(query, values)

    return patch.object(frappe.db, "execute_query", execute_query)


_AFTER_COORDINATION_3353 = ("update_member_current_membership_plan", "update_member_duration")


class TestMembershipDurationLockErrors3353(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(
            first_name="Duration",
            last_name="Siblings",
            email=f"duration.siblings.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
        )
        self.membership_type = self.create_test_membership_type(
            membership_type_name=f"MSibType{frappe.generate_hash(length=6)}",
        )

    def _draft_membership(self):
        # skip_dues_schedule_creation: the first tabMember statement of on_submit is then the
        # coordination check's Member load (create_or_update_dues_schedule would save the Member).
        membership = self.create_test_membership(
            member=self.member.name, membership_type=self.membership_type.name
        )
        membership.flags.skip_dues_schedule_creation = True
        return membership

    @staticmethod
    def _logged_3353():
        """Error Log rows carrying this test's fault marker. The handlers call
        ``log_error(message, title)`` swapped, so the text lands in ``method`` or in ``error``
        depending on its shape: match the marker in either."""
        return frappe.db.count("Error Log", {"error": ["like", f"%{MARKER_3353}%"]}) + frappe.db.count(
            "Error Log", {"method": ["like", f"%{MARKER_3353}%"]}
        )

    # ---------------------------------------------------------------- Membership.on_submit

    def test_1213_in_coordination_check_aborts_the_submit(self):
        membership = self._draft_membership()
        hits = []
        logged_before = self._logged_3353()
        with _fault_once_3353(("on_submit",), 1213, hits, excluded=_AFTER_COORDINATION_3353):
            with self.assertRaises(frappe.QueryDeadlockError):
                membership.submit()
        self.assertEqual(self._logged_3353(), logged_before)
        self.assertEqual(hits, [1213], "the injected 1213 never fired in the coordination check")

    def test_control_ordinary_error_in_coordination_check_lets_submit_succeed(self):
        membership = self._draft_membership()
        hits = []
        with _fault_once_3353(("on_submit",), 2013, hits, excluded=_AFTER_COORDINATION_3353):
            membership.submit()
        self.assertEqual(hits, [2013], "the injected 2013 never fired in the coordination check")
        self.assertEqual(frappe.db.get_value("Membership", membership.name, "docstatus"), 1)

    # ---------------------------------------------------------------- calculate_cumulative_duration

    def test_1213_in_calculate_cumulative_duration_propagates(self):
        member_doc = frappe.get_doc("Member", self.member.name)
        hits = []
        logged_before = self._logged_3353()
        with _fault_once_3353(("calculate_cumulative_duration",), 1213, hits):
            with self.assertRaises(frappe.QueryDeadlockError):
                MemberDurationService().calculate_cumulative_duration(member_doc)
        # log_error on the destroyed transaction is the second half of the defect.
        self.assertEqual(self._logged_3353(), logged_before)
        self.assertEqual(hits, [1213], "the injected 1213 never fired inside calculate_cumulative_duration")

    def test_control_calculate_cumulative_duration_without_fault_succeeds(self):
        member_doc = frappe.get_doc("Member", self.member.name)
        self.assertTrue(MemberDurationService().calculate_cumulative_duration(member_doc)["success"])

    # ---------------------------------------------------------------- force_update_duration

    def test_1213_in_force_update_duration_calculation_propagates(self):
        member_doc = frappe.get_doc("Member", self.member.name)
        hits = []
        logged_before = self._logged_3353()
        with _fault_once_3353(("force_update_duration",), 1213, hits, excluded=("save",)):
            with self.assertRaises(frappe.QueryDeadlockError):
                MemberDurationService().force_update_duration(member_doc)
        self.assertEqual(self._logged_3353(), logged_before)
        self.assertEqual(hits, [1213])

    def test_1213_in_force_update_duration_save_propagates(self):
        """Fault: first tabMember statement issued from inside ``Member.save()``, i.e. after the
        calculation succeeded, so this is the save's own handler path."""
        member_doc = frappe.get_doc("Member", self.member.name)
        hits = []
        logged_before = self._logged_3353()
        with _fault_once_3353(("force_update_duration", "save"), 1213, hits):
            with self.assertRaises(frappe.QueryDeadlockError):
                MemberDurationService().force_update_duration(member_doc)
        self.assertEqual(self._logged_3353(), logged_before)
        self.assertEqual(hits, [1213], "the injected 1213 never fired inside the save")

    def test_control_ordinary_error_in_force_update_duration_save_returns_failure(self):
        member_doc = frappe.get_doc("Member", self.member.name)
        self.expectErrorLog(MARKER_3353)
        hits = []
        with _fault_once_3353(("force_update_duration", "save"), 2013, hits):
            result = MemberDurationService().force_update_duration(member_doc)
        self.assertEqual(hits, [2013], "the injected 2013 never fired inside the save")
        self.assertFalse(result["success"])

    def test_control_force_update_duration_without_fault_succeeds(self):
        member_doc = frappe.get_doc("Member", self.member.name)
        self.assertTrue(MemberDurationService().force_update_duration(member_doc)["success"])

    # ---------------------------------------------------------------- Member.validate / onload paths

    def test_1213_in_validate_duration_calculation_propagates(self):
        """Real caller: ``force_update_duration`` -> ``save`` -> ``Member.validate`` ->
        ``_update_duration_if_needed`` (which swallowed the 1213 and returned success)."""
        member_doc = frappe.get_doc("Member", self.member.name)
        hits = []
        logged_before = self._logged_3353()
        with _fault_once_3353(
            ("force_update_duration", "save", "_update_duration_if_needed"), 1213, hits
        ):
            with self.assertRaises(frappe.QueryDeadlockError):
                MemberDurationService().force_update_duration(member_doc)
        self.assertEqual(hits, [1213], "the injected 1213 never fired in _update_duration_if_needed")
        self.assertEqual(self._logged_3353(), logged_before)

    def test_control_ordinary_error_in_validate_duration_calculation_does_not_raise(self):
        """A 2013 is swallowed lower down (handle_service_error), so the validate handler's own
        except is not reached by it; the control pins only that an ordinary error still does not
        abort the save."""
        member_doc = frappe.get_doc("Member", self.member.name)
        self.expectErrorLog(MARKER_3353)
        hits = []
        with _fault_once_3353(
            ("force_update_duration", "save", "_update_duration_if_needed"), 2013, hits
        ):
            MemberDurationService().force_update_duration(member_doc)
        self.assertEqual(hits, [2013], "the injected 2013 never fired in _update_duration_if_needed")

    def test_1213_in_onload_duration_propagates(self):
        from verenigingen.services.member.display.member_onload_service import MemberOnloadService

        member_doc = frappe.get_doc("Member", self.member.name)
        hits = []
        logged_before = self._logged_3353()
        with _fault_once_3353(("_update_membership_duration",), 1213, hits):
            with self.assertRaises(frappe.QueryDeadlockError):
                MemberOnloadService()._update_membership_duration(member_doc)
        self.assertEqual(self._logged_3353(), logged_before)
        self.assertEqual(hits, [1213], "the injected 1213 never fired in the onload duration update")

    def test_control_ordinary_error_in_onload_duration_returns_failure(self):
        from verenigingen.services.member.display.member_onload_service import MemberOnloadService

        member_doc = frappe.get_doc("Member", self.member.name)
        hits = []
        with _fault_once_3353(("_update_membership_duration",), 2013, hits):
            result = MemberOnloadService()._update_membership_duration(member_doc)
        self.assertEqual(hits, [2013])
        self.assertTrue(result["success"] or "error" in result)
