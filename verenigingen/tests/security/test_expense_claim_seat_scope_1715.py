"""#1715 / #1716: what a chapter seat may DO to an Expense Claim, by seat level and board.

Maintainer ruling (2026-12-02):

- #1715: a Financial seat on the national board chapter ALONE (no Treasurer, National Board
  Member or Administrator role) may save and approve every chapter's claims.
- #1716: a Basic seat is view-only: it reads the claims of its chapter, and a save is refused with
  a message that says so (not the "for any chapter" one), and the form offers it no action.

Claims are real Expense Claims saved as the acting user through the document API, so the
permission hook, the permission query and the validate hook all run for real.

Probe shortcuts, stated: the national chapter is set with ``set_single_value`` (the production
reader is the same Single); seats are real Chapter Board Member rows.
"""

import frappe
import frappe.desk.form.load

from verenigingen.api.expense_claim_queries import get_user_accessible_chapters_for_expenses
from verenigingen.tests.security.test_expense_approval_limits_1651 import LimitBase

BASIC_MESSAGE = "Basic board seat"
# The national chapter's default board profile would hand its seat holders these wide roles, so the
# fixture points it at a profile that grants none and asserts below that the seat really is alone.
WIDE_ROLES = (
    "Verenigingen National Board Member",
    "Verenigingen Staff",
    "Verenigingen Treasurer",
    "Verenigingen Administrator",
    "HR Manager",
    "System Manager",
    "Auditor",
    "Projects Manager",
    "Website Manager",
)


class SeatScopeBase(LimitBase):
    def setUp(self):
        super().setUp()
        self.set_limits(self.chapter, 0, 0)  # amounts are not what is under test
        self.set_national(self.national)
        self.national.default_board_role_profile = "Verenigingen Member"  # grants no wide role
        self.national.save()
        self.nat_fin, _vol = self.seat_holder("nfin1715", self.national, "Financial")
        self.basic_user, _vol = self.seat_holder("basic1715", self.chapter, "Basic")
        self.noseat = self._staffexp_user("Verenigingen Volunteer", "noseat1715", extra_roles=("Expense Approver",))
        self._staffexp_employee(self.noseat)
        self.claim = self.amount_claim(10)
        self.foreign = self.amount_claim(10, chapter=self.chapter_a)

    def edit(self, actor, claim, remark="edited by the seat"):
        def run():
            doc = frappe.get_doc("Expense Claim", claim.name)
            doc.remark = remark
            doc.save()

        self.act_as(actor, run)

    def stored_remark(self, claim):
        return frappe.db.get_value("Expense Claim", claim.name, "remark")

    def refusal_text(self, actor, claim):
        """Edit as ``actor``, assert it is refused and unchanged; return everything shown to the user."""
        frappe.clear_messages()
        remark = f"refused for {actor.name}"
        with self.assertRaises((frappe.PermissionError, frappe.ValidationError)) as raised:
            self.edit(actor, claim, remark=remark)
        self.assertNotEqual(self.stored_remark(claim), remark)
        return f"{raised.exception} {frappe.local.message_log}"

    def onload_flag(self, actor, claim):
        def load():
            frappe.response.pop("docs", None)  # getdoc APPENDS: a stale doc would answer for this one
            frappe.desk.form.load.getdoc("Expense Claim", claim.name)
            return frappe.response["docs"][0].get("__onload", {}).get("view_only_seat")

        return self.act_as(actor, load)


class TestSeatScopeOnExpenseClaims(SeatScopeBase):
    def test_a_national_financial_seat_alone_acts_on_every_chapters_claims(self):
        self.assertFalse(set(WIDE_ROLES) & set(frappe.get_roles(self.nat_fin.name)), "control: the seat is alone")
        self.edit(self.nat_fin, self.claim)
        self.assertEqual(self.stored_remark(self.claim), "edited by the seat")
        self.decide(self.nat_fin, self.foreign.name, "Approved")
        self.assertEqual(self.status_of(self.foreign), "Approved")
        self.assertLessEqual({self.claim.name}, self.visible_to(self.nat_fin))
        offered = self.act_as(
            self.nat_fin,
            lambda: [r[0] for r in get_user_accessible_chapters_for_expenses("Chapter", "", "name", 0, 100)],
        )
        self.assertLessEqual({self.chapter.name, self.chapter_a.name}, set(offered))

    def test_a_basic_seat_reads_but_is_refused_explicitly_on_any_change(self):
        self.assertTrue(self.can_read(self.basic_user, self.claim))
        self.assertIn(self.claim.name, self.visible_to(self.basic_user))
        self.assertFalse(frappe.has_permission("Expense Claim", "write", doc=self.claim.name, user=self.basic_user.name))
        text = self.refusal_text(self.basic_user, self.claim)
        self.assertIn(BASIC_MESSAGE, text)
        self.assertNotIn("for any chapter", text)
        with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
            self.decide(self.basic_user, self.claim.name, "Approved")
        self.assertEqual(self.status_of(self.claim), "Draft")
        # the form is told to offer no action; a seat that may write is not told so
        self.assertTrue(self.onload_flag(self.basic_user, self.claim))
        self.assertFalse(self.onload_flag(self.fin_user, self.claim))

    def test_controls_scope_and_silence_of_the_other_seats(self):
        self.edit(self.fin_user, self.claim)  # a chapter Financial seat: its own chapter is fine
        self.assertEqual(self.stored_remark(self.claim), "edited by the seat")
        self.assertNotIn(BASIC_MESSAGE, self.refusal_text(self.fin_user, self.foreign))  # ... and only that
        nat_adm, _vol = self.seat_holder("nadm1715", self.national, "Admin")
        self.refusal_text(nat_adm, self.claim)  # only a FINANCIAL national seat is unlimited
        # the list query is scoped too: a foreign chapter's claim is listed for none of these
        for who in (nat_adm, self.fin_user, self.basic_user, self.noseat):
            self.assertNotIn(self.foreign.name, self.visible_to(who), who.name)
        self.assertIn(self.claim.name, self.visible_to(self.fin_user))
        # no seat at all: refused, cannot read, and told nothing about the claim's chapter
        text = self.refusal_text(self.noseat, self.claim)
        self.assertNotIn(BASIC_MESSAGE, text)
        self.assertFalse(self.can_read(self.noseat, self.claim))
        # a seat whose Chapter Role went inactive is a seat without a level: not view-only either
        unrated, unrated_vol = self.seat_holder("unr1715", self.chapter, "Basic")
        role_name = frappe.db.get_value("Chapter Board Member", {"volunteer": unrated_vol.name}, "chapter_role")
        frappe.db.set_value("Chapter Role", role_name, "is_active", 0)
        self.assertNotIn(BASIC_MESSAGE, self.refusal_text(unrated, self.claim))
        # a Basic seat on ANOTHER chapter's claim is a stranger there: same silence, no read
        text = self.refusal_text(self.basic_user, self.foreign)
        self.assertNotIn(BASIC_MESSAGE, text)
        self.assertFalse(self.can_read(self.basic_user, self.foreign))
