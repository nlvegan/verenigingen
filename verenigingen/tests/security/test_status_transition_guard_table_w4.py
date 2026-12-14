"""W4: the shared status-transition guard's Member transition table, flow marking and exemptions,
exercised on stand-in documents (no DB rows), so each table entry is pinned independently of the
slow end-to-end module test_status_from_state_guards_w4."""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils import status_transition_guard as guard


class _FakeDocW4:
    def __init__(self, before, after, new=False):
        self.flags = frappe._dict()
        self._before, self._after, self._new = before, after, new

    def is_new(self):
        return self._new

    def get_doc_before_save(self):
        return frappe._dict(self._before)

    def get(self, key):
        return self._after.get(key)

    def has_value_changed(self, key):
        return self._before.get(key) != self._after.get(key)


class TestStatusTransitionGuardTableW4(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._user = frappe.session.user
        frappe.set_user("Guest")
        self.addCleanup(frappe.set_user, self._user)
        frappe.flags.pop(guard._FLAGS_KEY, None)

    def _member_w4(self, **change):
        before = {"status": "Pending", "application_status": "Pending"}
        return _FakeDocW4(before, {**before, **change})

    def test_unmarked_member_status_change_is_refused(self):
        with self.assertRaises(frappe.PermissionError):
            guard.refuse_unowned_member_status_change(self._member_w4(status="Active"))

    def test_administrator_is_exempt(self):
        with self.set_user("Administrator"):
            guard.refuse_unowned_member_status_change(self._member_w4(status="Active"))

    def test_table_entries_admit_exactly_their_transitions(self):
        cases = [
            ("member_application_approval", {"status": "Active"}, True),
            ("member_application_approval", {"application_status": "Approved"}, True),
            ("member_application_approval", {"status": "Banned"}, False),
            ("member_suspension", {"status": "Active"}, False),  # Pending->Active is not suspension
            ("member_termination", {"status": "Banned"}, True),
            ("member_termination", {"application_status": "Approved"}, False),
            ("member_application_submission", {"status": "Active"}, False),
        ]
        for flow, change, ok in cases:
            with self.subTest(flow=flow, change=change):
                doc = self._member_w4(**change)
                with guard.status_flow(flow):
                    if ok:
                        guard.refuse_unowned_member_status_change(doc)
                    else:
                        with self.assertRaises(frappe.PermissionError):
                            guard.refuse_unowned_member_status_change(doc)

    def test_suspension_round_trip_is_admitted_only_from_and_to_suspended(self):
        down = _FakeDocW4({"status": "Active"}, {"status": "Suspended"})
        up = _FakeDocW4({"status": "Suspended"}, {"status": "Active"})
        sideways = _FakeDocW4({"status": "Expired"}, {"status": "Active"})
        with guard.status_flow("member_suspension"):
            guard.refuse_unowned_member_status_change(down)
            guard.refuse_unowned_member_status_change(up)
            with self.assertRaises(frappe.PermissionError):
                guard.refuse_unowned_member_status_change(sideways)

    def test_flow_mark_is_restored_after_the_block_and_after_an_exception(self):
        with self.assertRaises(RuntimeError):
            with guard.status_flow("member_termination"):
                raise RuntimeError
        with self.assertRaises(frappe.PermissionError):
            guard.refuse_unowned_member_status_change(self._member_w4(status="Banned"))

    def test_empty_old_value_is_not_a_transition(self):
        doc = _FakeDocW4({"status": "Active", "application_status": None}, {"status": "Active", "application_status": "Approved"})
        guard.refuse_unowned_member_status_change(doc)

    def test_protected_values_need_their_own_flow_and_unprotected_values_pass(self):
        doc = _FakeDocW4({"status": "Draft"}, {"status": "Executed"})
        with self.assertRaises(frappe.PermissionError):
            guard.refuse_unowned_status_change(doc, "status", guard.TERMINATION_REQUEST_PROTECTED, None)
        with guard.status_flow("termination_approval"):  # the WRONG flow for Executed
            with self.assertRaises(frappe.PermissionError):
                guard.refuse_unowned_status_change(doc, "status", guard.TERMINATION_REQUEST_PROTECTED, None)
        guard.mark_doc_in_status_flow(doc, "termination_execution")
        guard.refuse_unowned_status_change(doc, "status", guard.TERMINATION_REQUEST_PROTECTED, None)
        rejected = _FakeDocW4({"status": "Draft"}, {"status": "Rejected"})
        guard.refuse_unowned_status_change(rejected, "status", guard.TERMINATION_REQUEST_PROTECTED, None)

    def test_each_protected_value_is_owned_by_its_own_flow_only(self):
        approved = _FakeDocW4({"status": "Draft"}, {"status": "Approved"})
        with guard.status_flow("termination_execution"):  # owns Executed, NOT Approved
            with self.assertRaises(frappe.PermissionError):
                guard.refuse_unowned_status_change(approved, "status", guard.TERMINATION_REQUEST_PROTECTED, None)
        with guard.status_flow("termination_approval"):
            guard.refuse_unowned_status_change(approved, "status", guard.TERMINATION_REQUEST_PROTECTED, None)

    def test_amendment_protected_values_all_need_the_amendment_flow(self):
        for value in guard.AMENDMENT_PROTECTED:
            doc = _FakeDocW4({"status": "Pending Approval"}, {"status": value})
            with self.subTest(value=value):
                with self.assertRaises(frappe.PermissionError):
                    guard.refuse_unowned_status_change(doc, "status", guard.AMENDMENT_PROTECTED, guard.AMENDMENT_FLOW)
                with guard.status_flow(guard.AMENDMENT_FLOW):
                    guard.refuse_unowned_status_change(doc, "status", guard.AMENDMENT_PROTECTED, guard.AMENDMENT_FLOW)
        self.assertEqual(set(guard.AMENDMENT_PROTECTED), {"Approved", "Applied", "Failed", "Cancelled"})

    def test_approval_flow_admits_only_pending_to_active(self):
        for old in ("Suspended", "Banned", "Rejected", "Expired", "Quit"):
            doc = _FakeDocW4({"status": old}, {"status": "Active"})
            with self.subTest(old=old), guard.status_flow("member_application_approval"):
                with self.assertRaises(frappe.PermissionError):
                    guard.refuse_unowned_member_status_change(doc)

    def test_import_flow_never_writes_pending_or_expired(self):
        for new in ("Pending", "Expired"):
            doc = _FakeDocW4({"status": "Active"}, {"status": new})
            with self.subTest(new=new), guard.status_flow("member_import"):
                with self.assertRaises(frappe.PermissionError):
                    guard.refuse_unowned_member_status_change(doc)
        ok = _FakeDocW4({"status": "Suspended"}, {"status": "Active"})
        with guard.status_flow("member_import"):
            guard.refuse_unowned_member_status_change(ok)
