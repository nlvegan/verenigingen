"""#3491: an Expense Claim is never routed to its own claimant as approver.

Maintainer ruling (2026-12-02, option B, consistent with #1650): when ``expense_approver`` is
the claimant, saving quietly re-routes the claim to the national board's Financial seat. With no
national seat to route to the save is refused (fail closed). The holder of the Verenigingen
Treasurer role keeps the self-approval exemption of the #1606 decision guard.

Real flows: claims are inserted/saved through the document API (so the ``validate`` hook runs);
the approver lists are asked through ``frappe.desk.search.search_widget`` the way a link field
asks them. Fixtures are the #1651 ones (chapter Financial seat, national chapter).

Probe shortcuts, stated: ``national_board_chapter`` is set with ``set_single_value`` (the
production reader is the same Single); ``expense_approver`` is set directly on the claim, which
is what the form or a REST client does on choosing an approver.
"""

import frappe

from verenigingen.tests.security.test_expense_approval_limits_1651 import LimitBase

CHAPTER_QUERY = "verenigingen.api.expense_claim_queries.get_chapter_expense_approvers"
TEAM_QUERY = "verenigingen.api.expense_claim_queries.get_team_expense_approvers"
HRMS_QUERY = "hrms.hr.doctype.department_approver.department_approver.get_approvers"


class ClaimantApproverBase3491(LimitBase):
    def setUp(self):
        super().setUp()
        self.set_national(self.national)
        self.nat_user, _vol = self.seat_holder("nat3491", self.national, "Financial")
        self.fin_emp = self._staffexp_employee(self.fin_user)

    def claim_3491(self, employee, approver):
        return self.amount_claim(10, employee=employee, expense_approver=approver)

    def approver_of_3491(self, claim):
        return frappe.db.get_value("Expense Claim", claim.name, "expense_approver")

    def ask_3491(self, query, **filters):
        rows = frappe.desk.search.search_widget(
            doctype="User", txt="", query=query, filters=filters, page_length=50
        )
        return sorted(row["value"] if isinstance(row, dict) else row[0] for row in rows)


class TestOwnClaimIsRerouted(ClaimantApproverBase3491):
    def test_treasurers_own_claim_with_themselves_as_approver_goes_to_the_national_seat(self):
        claim = self.claim_3491(self.fin_emp, self.fin_user)
        self.assertEqual(claim.expense_approver, self.nat_user.name)
        self.assertEqual(self.approver_of_3491(claim), self.nat_user.name)

    def test_the_reroute_also_happens_on_a_later_save(self):
        claim = self.claim_3491(self.fin_emp, self.nat_user)
        claim.expense_approver = self.fin_user.name
        claim.save()
        self.assertEqual(self.approver_of_3491(claim), self.nat_user.name)

    def test_without_a_national_seat_the_save_is_refused(self):
        self.set_national(None)
        with self.assertRaises(frappe.ValidationError) as ctx:
            self.claim_3491(self.fin_emp, self.fin_user)
        self.assertIn("national", str(ctx.exception).lower())
        self.assertFalse(frappe.db.exists("Expense Claim", {"employee": self.fin_emp.name}))

    def test_control_another_members_claim_keeps_the_chapter_treasurer(self):
        claim = self.claim_3491(self.claimant_emp, self.fin_user)
        self.assertEqual(self.approver_of_3491(claim), self.fin_user.name)

    def test_control_a_claim_with_no_approver_is_not_given_one(self):
        claim = self.claim_3491(self.fin_emp, None)
        self.assertFalse(self.approver_of_3491(claim))

    def test_national_seat_holders_own_claim_goes_to_the_other_national_holder(self):
        """Pinned: the fallback drops the claimant too, so a second national holder gets it."""
        second, _vol = self.seat_holder("nat3491b", self.national, "Financial")
        claim = self.claim_3491(self._staffexp_employee(self.nat_user), self.nat_user)
        self.assertEqual(self.approver_of_3491(claim), second.name)

    def test_sole_national_seat_holders_own_claim_is_refused(self):
        """Pinned: nobody else to route to, no Treasurer role, so fail closed."""
        with self.assertRaises(frappe.ValidationError):
            self.claim_3491(self._staffexp_employee(self.nat_user), self.nat_user)

    def test_treasurer_role_keeps_the_self_approval_exemption(self):
        """Pinned: #1606 lets the Treasurer role decide its own claim, so the save leaves it."""
        user, _vol = self.seat_holder("tr3491", self.chapter, "Financial", extra_roles=("Verenigingen Treasurer",))
        claim = self.claim_3491(self._staffexp_employee(user), user)
        self.assertEqual(self.approver_of_3491(claim), user.name)


class TestApproverListsDropTheClaimant(ClaimantApproverBase3491):
    def test_chapter_list_omits_the_claimant_when_asked_for_their_claim(self):
        second, _vol = self.seat_holder("fin3491b", self.chapter, "Financial")
        offered = self.ask_3491(CHAPTER_QUERY, chapter=self.chapter.name, employee=self.fin_emp.name)
        self.assertEqual(offered, [second.name])

    def test_team_list_omits_the_claimant_when_asked_for_their_claim(self):
        second, _vol = self.seat_holder("fin3491c", self.chapter, "Financial")
        team = self.create_test_team(chapter=self.chapter.name)
        offered = self.ask_3491(TEAM_QUERY, team=team.name, employee=self.fin_emp.name)
        self.assertEqual(offered, [second.name])

    def test_control_for_another_claimant_the_treasurer_is_listed(self):
        second, _vol = self.seat_holder("fin3491d", self.chapter, "Financial")
        team = self.create_test_team(chapter=self.chapter.name)
        expected = sorted([self.fin_user.name, second.name])
        self.assertEqual(
            self.ask_3491(CHAPTER_QUERY, chapter=self.chapter.name, employee=self.claimant_emp.name), expected
        )
        self.assertEqual(
            self.ask_3491(TEAM_QUERY, team=team.name, employee=self.claimant_emp.name), expected
        )
        self.assertEqual(self.ask_3491(CHAPTER_QUERY, chapter=self.chapter.name), expected)

    def test_treasurer_role_claimant_stays_in_the_list(self):
        user, _vol = self.seat_holder("tr3491l", self.chapter, "Financial", extra_roles=("Verenigingen Treasurer",))
        offered = self.ask_3491(
            CHAPTER_QUERY, chapter=self.chapter.name, employee=self._staffexp_employee(user).name
        )
        self.assertIn(user.name, offered)
