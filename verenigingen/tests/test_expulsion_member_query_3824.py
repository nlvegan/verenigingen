"""#3824: the Expulsion Report Entry `member_id` dropdown.

`expulsion_report_entry.js` set `query: 'frappe.client.get_list'` (plus a Promise inside
`filters`). `get_list` is not a link query, so `search_link` raised JSONDecodeError and
the dropdown could not list anyone. The intent (per the code comment) is: offer members
with an Executed Membership Termination Request, to users who may create an entry.

Driven through Frappe's real link-field entry point, `frappe.desk.search.search_link`,
with the query string READ FROM THE FORM'S JS, so a form pointing at a dead query fails
here exactly as it does for a user.

The two Executed members are terminated through the REAL TerminationExecutionService
(same recipe as `_execute_termination_through_service` in
services/termination/test_termination_utils.py, which is a method of that test class and
not importable alone). Probe shortcut, for the NON-executed controls only: their `status`
(Pending, Cancelled, Rejected) is written with `db.set_value` after insert.
"""

import os
import re

import frappe
from frappe.utils import today

import verenigingen
from verenigingen.tests.utils.base import VereningingenTestCase

ENTRY_JS = os.path.join(
    os.path.dirname(verenigingen.__file__),
    "verenigingen",
    "doctype",
    "expulsion_report_entry",
    "expulsion_report_entry.js",
)


def _member_id_query_named_by_the_form():
    source = open(ENTRY_JS).read()
    block = source[source.index("frm.set_query('member_id'") :]
    return re.search(r"query:\s*'([^']+)'", block).group(1)


class TestExpulsionMemberQuery3824(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.executed_member = self.create_test_member(
            first_name="Executed", last_name="Termination", email="exec.term.3824@test.invalid"
        )
        self.second_executed_member = self.create_test_member(
            first_name="Second", last_name="Executed", email="exec2.term.3824@test.invalid"
        )
        self.pending_member = self.create_test_member(
            first_name="Pending", last_name="Termination", email="pend.term.3824@test.invalid"
        )
        self.cancelled_member = self.create_test_member(
            first_name="Cancelled", last_name="Termination", email="canc.term.3824@test.invalid"
        )
        self.rejected_member = self.create_test_member(
            first_name="Rejected", last_name="Termination", email="rej.term.3824@test.invalid"
        )
        self.untouched_member = self.create_test_member(
            first_name="Untouched", last_name="Member", email="untouched.3824@test.invalid"
        )
        self._execute_through_service_3824(self.executed_member)
        self._execute_through_service_3824(self.second_executed_member)
        self._termination_3824(self.pending_member, "Pending")
        self._termination_3824(self.cancelled_member, "Cancelled")
        self._termination_3824(self.rejected_member, "Rejected")

    def _execute_through_service_3824(self, member):
        from unittest.mock import patch

        from verenigingen.services.termination import TerminationExecutionService

        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": member.name,
                "termination_type": "Voluntary",
                "status": "Approved",
                "request_date": today(),
                "termination_date": today(),
                "termination_reason": "Test reason",
                "approved_by": frappe.session.user,
                "approval_date": frappe.utils.now(),
            }
        ).insert()
        self.track_doc("Membership Termination Request", request.name)
        # Not submitted: Membership Termination Request is not submittable (is_submittable=0), and
        # TerminationExecutionService.execute() does not read docstatus.
        # execute() commits; same patching as test_termination_execution_service
        with patch("frappe.db.begin"), patch("frappe.db.commit"), patch("frappe.db.rollback"):
            TerminationExecutionService().execute(request)
        self.assertEqual(
            frappe.db.get_value("Membership Termination Request", request.name, "status"), "Executed"
        )

    def _termination_3824(self, member, status):
        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": member.name,
                "termination_type": "Expulsion",
                "termination_reason": "Test reason",
                "requested_by": "Administrator",
                "request_date": today(),
                "disciplinary_documentation": "Board resolution",
            }
        ).insert()
        self.track_doc("Membership Termination Request", request.name)
        frappe.db.set_value("Membership Termination Request", request.name, "status", status)

    def _dropdown_3824(self, user, txt="", page_length=500, start=0):
        from frappe.desk.search import search_link

        with self.as_user(user):
            rows = search_link(
                "Member",
                txt,
                query=_member_id_query_named_by_the_form(),
                page_length=page_length,
                start=start,
            )
        return {r["value"] for r in rows}

    def _user_3824(self, role):
        return self.create_test_user(
            email=f"exp_q_{frappe.generate_hash(length=8)}@test.invalid", roles=[role]
        ).name

    def test_staff_are_offered_the_member_with_an_executed_termination(self):
        offered = self._dropdown_3824(self._user_3824("Verenigingen Administrator"))

        self.assertIn(self.executed_member.name, offered)

    def test_members_without_an_executed_termination_are_not_offered(self):
        offered = self._dropdown_3824(self._user_3824("Verenigingen Administrator"))

        for member in (self.pending_member, self.cancelled_member, self.rejected_member):
            self.assertNotIn(member.name, offered)
        self.assertNotIn(self.untouched_member.name, offered)

    def test_search_text_narrows_the_offer(self):
        staff = self._user_3824("System Manager")

        self.assertEqual(
            self._dropdown_3824(staff, self.executed_member.name) & {self.executed_member.name},
            {self.executed_member.name},
        )
        self.assertNotIn(self.executed_member.name, self._dropdown_3824(staff, "zzz-no-such-member"))

    def test_a_user_who_cannot_create_an_entry_is_offered_nothing(self):
        plain = self._user_3824("Verenigingen Member")

        self.assertEqual(self._dropdown_3824(plain), set())

    def test_paging_returns_distinct_single_members_covering_both(self):
        staff = self._user_3824("Verenigingen Administrator")
        both = {self.executed_member.name, self.second_executed_member.name}

        first = self._dropdown_3824(staff, page_length=1, start=0)
        second = self._dropdown_3824(staff, page_length=1, start=1)

        self.assertEqual((len(first), len(second)), (1, 1))
        self.assertEqual(first | second, both)
