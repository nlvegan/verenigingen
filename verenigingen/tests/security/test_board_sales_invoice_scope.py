# -*- coding: utf-8 -*-
"""A chapter board seat reads the invoices of its own chapter's members, and nothing else.

The seat holds `read` and `report` on Sales Invoice through the board role alone (the ERPNext Accounts,
Sales and Purchase User roles are not part of its profile). Every seat level (Basic, Financial, Admin) gets
the same read-only view: the Overdue Member Payments report and the dues charts, for the chapters where it
holds an ACTIVE seat. Identity is Member.user only. Other readers of Sales Invoice (staff, treasurer,
administrators) and users without the board role are not narrowed.

Personas come through the app's own provisioning (create_test_board_member); the three ERPNext roles are
taken off their Has Role rows, because that is what the profile yields once they are not part of it.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin
from verenigingen.tests.utils.query_counter import count_queries

ERPNEXT_ROLES = ("Accounts User", "Sales User", "Purchase User")
LEVELS = ("Basic", "Financial", "Admin")


class TestBoardSalesInvoiceScope(MemberOwnershipProbeMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.chapter_a = self.create_test_chapter()
        self.chapter_b = self.create_test_chapter()
        self.member_a = self.create_test_member(first_name="SiScopeA")
        self.add_member_to_test_chapter(self.member_a.name, self.chapter_a.name)
        self.member_b = self.create_test_member(first_name="SiScopeB")
        self.add_member_to_test_chapter(self.member_b.name, self.chapter_b.name)
        self.inv_a = self._invoice(self.member_a.name, member=self.member_a.name, amount=111)
        self.inv_b = self._invoice(self.member_b.name, member=self.member_b.name, amount=222)
        self.inv_unlinked = self._invoice(self.member_a.name, member=None, amount=333)
        self.seats = {level: self._seat(level) for level in LEVELS}

    def _invoice(self, customer_ref, member, amount):
        invoice = self.create_test_sales_invoice(
            customer_ref,
            is_membership_invoice=1,
            grand_total=amount,
            posting_date=frappe.utils.add_days(frappe.utils.today(), -40),
            due_date=frappe.utils.add_days(frappe.utils.today(), -10),
        )
        frappe.db.set_value("Sales Invoice", invoice.name, "member", member, update_modified=False)
        return invoice.name

    def _seat(self, level, chapter=None):
        board = self.create_test_board_member(chapter or self.chapter_a.name, permissions_level=level)
        return self._without_erpnext_roles(board.user)

    def _without_erpnext_roles(self, user):
        frappe.db.delete("Has Role", {"parent": user, "role": ["in", ERPNEXT_ROLES]})
        frappe.clear_cache(user=user)
        self.assertFalse(set(frappe.get_roles(user)) & set(ERPNEXT_ROLES), "setup: roles still held")
        return user

    def _listed(self, user):
        with self.as_user(user):
            return set(frappe.get_list("Sales Invoice", pluck="name", limit_page_length=0))

    def _can_read(self, user, invoice):
        with self.as_user(user):
            return frappe.has_permission("Sales Invoice", "read", doc=invoice, user=user)

    def _report_member_names(self, user):
        from frappe.desk.query_report import run

        with self.as_user(user):
            result = run("Overdue Member Payments", filters={})
        return {row.get("member_name") for row in result["result"] if isinstance(row, dict)}

    def _chart_total(self, user, chart):
        from frappe.desk.doctype.dashboard_chart.dashboard_chart import get

        # The whitelisted wrapper caches the result under the chart's name for every user; call the
        # function it wraps, so the figures are this user's own.
        with self.as_user(user):
            data = get.__wrapped__(chart_name=chart)
        return sum(data["datasets"][0]["values"])

    def _grand_total(self, invoice):
        return frappe.db.get_value("Sales Invoice", invoice, "grand_total")

    def _outstanding(self, invoice):
        return frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount")

    # -- every seat level: own chapter in, everything else out ------------------------------------

    def test_every_seat_lists_and_reads_only_its_own_chapters_member_invoices(self):
        for level, user in self.seats.items():
            with self.subTest(level=level):
                listed = self._listed(user)
                self.assertIn(self.inv_a, listed)
                self.assertNotIn(self.inv_b, listed, "another chapter's member")
                self.assertNotIn(self.inv_unlinked, listed, "no member link")
                self.assertTrue(self._can_read(user, self.inv_a))
                self.assertFalse(self._can_read(user, self.inv_b))
                self.assertFalse(self._can_read(user, self.inv_unlinked))

    def test_a_seat_of_the_other_chapter_sees_the_other_member_only(self):
        user = self._seat("Admin", chapter=self.chapter_b.name)
        self.assertEqual(self._listed(user) & {self.inv_a, self.inv_b, self.inv_unlinked}, {self.inv_b})

    def test_a_former_seat_reads_no_invoice_of_the_chapter(self):
        board = self.create_test_board_member(self.chapter_a.name, permissions_level="Admin")
        user = self._without_erpnext_roles(board.user)
        self.assertIn(self.inv_a, self._listed(user), "control: the active seat reads it")
        result = frappe.get_doc("Chapter", self.chapter_a.name).remove_board_member(
            volunteer=board.volunteer, end_date=frappe.utils.today()
        )
        self.assertTrue(result["success"], result)
        # the removal re-syncs the profile and hands the three ERPNext roles back while the site still ships them
        self._without_erpnext_roles(user)
        # Not listed-by-name: Employee Self Service still gives every volunteer the `select` right,
        # which lists names (a separate, known exposure). What must be gone is the READ right.
        self.assertFalse(self._can_read(user, self.inv_a), sorted(frappe.get_roles(user)))

    def test_a_board_role_without_a_member_link_reads_nothing(self):
        user = self._without_erpnext_roles(
            self._user_linked_to_own_member("NoLinkSi", "Verenigingen Chapter Board Member", None)[0]
        )
        frappe.db.set_value("Member", {"user": user}, "user", None)
        frappe.clear_cache(user=user)
        self.assertEqual(self._listed(user) & {self.inv_a, self.inv_b, self.inv_unlinked}, set())

    def test_the_seat_can_not_write_an_invoice_it_may_read(self):
        user = self.seats["Admin"]
        for ptype in ("write", "create", "submit", "cancel", "delete", "export", "print"):
            with self.subTest(ptype=ptype):
                self.assertFalse(self._can_ptype(user, self.inv_a, ptype))

    def _can_ptype(self, user, invoice, ptype):
        with self.as_user(user):
            return frappe.has_permission("Sales Invoice", ptype, doc=invoice, user=user)

    # -- the report and the charts ----------------------------------------------------------------

    def test_every_seat_runs_the_overdue_report_for_its_own_chapter_only(self):
        for level, user in self.seats.items():
            with self.subTest(level=level):
                names = self._report_member_names(user)
                self.assertIn(self.member_a.name, names)
                self.assertNotIn(self.member_b.name, names)

    def test_every_seat_charts_only_its_own_chapters_invoices(self):
        expected = {
            "Dues Revenue by Payment Status": self._grand_total(self.inv_a),
            "Monthly Dues Revenue": self._grand_total(self.inv_a),
            "Dues Revenue by Quarter": self._grand_total(self.inv_a),
            "Outstanding Dues Invoices by Month": self._outstanding(self.inv_a),
        }
        for chart, total in expected.items():
            for level, user in self.seats.items():
                with self.subTest(chart=chart, level=level):
                    self.assertEqual(self._chart_total(user, chart), total)

    def test_the_outstanding_invoices_chart_counts_one_for_a_seat(self):
        for level, user in self.seats.items():
            with self.subTest(level=level):
                self.assertEqual(self._chart_total(user, "Members with Outstanding Invoices"), 1)

    def test_staff_charts_cover_more_than_a_seat_does(self):
        staff = self._staff_user("SiStaff", role="Verenigingen Staff")
        self.assertGreater(
            self._chart_total(staff, "Dues Revenue by Payment Status"),
            self._chart_total(self.seats["Admin"], "Dues Revenue by Payment Status"),
        )

    # -- who is NOT narrowed ----------------------------------------------------------------------

    def test_staff_treasurer_and_administrator_still_read_every_invoice(self):
        staff = self._staff_user("SiStaff", role="Verenigingen Staff")
        for user in (staff, "Administrator"):
            with self.subTest(user=user):
                self.assertTrue({self.inv_a, self.inv_b, self.inv_unlinked} <= self._listed(user))

    def test_a_user_with_accounts_user_and_the_board_role_keeps_the_accounts_view(self):
        board = self.create_test_board_member(self.chapter_a.name, permissions_level="Admin")
        user = board.user  # still holds Accounts User from the profile today
        frappe.get_doc("User", user).add_roles("Accounts User")
        frappe.clear_cache(user=user)
        self.assertTrue({self.inv_a, self.inv_b, self.inv_unlinked} <= self._listed(user))

    def test_the_list_costs_no_more_than_a_handful_of_extra_queries(self):
        staff = self._staff_user("SiStaff", role="Verenigingen Staff")
        with count_queries() as staff_counter:
            self._listed(staff)
        with count_queries() as seat_counter:
            self._listed(self.seats["Admin"])
        self.assertLessEqual(len(seat_counter.queries) - len(staff_counter.queries), 12)
