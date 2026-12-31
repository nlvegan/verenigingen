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

from contextlib import contextmanager
from unittest import mock

import frappe
import MySQLdb
import MySQLdb.cursors

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin
from verenigingen.tests.utils.query_counter import count_queries

BOARD_PROFILE = "Verenigingen Chapter Board Member"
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
        self.inv_a = self._si_for_member(self.member_a.name, member=self.member_a.name, amount=111)
        self.inv_b = self._si_for_member(self.member_b.name, member=self.member_b.name, amount=222)
        self.inv_unlinked = self._si_for_member(self.member_a.name, member=None, amount=333)
        self.seats = {level: self._si_seat(level) for level in LEVELS}

    def _si_for_member(self, customer_ref, member, amount):
        invoice = self.create_test_sales_invoice(
            customer_ref,
            is_membership_invoice=1,
            grand_total=amount,
            posting_date=frappe.utils.add_days(frappe.utils.today(), -40),
            due_date=frappe.utils.add_days(frappe.utils.today(), -10),
        )
        frappe.db.set_value("Sales Invoice", invoice.name, "member", member, update_modified=False)
        return invoice.name

    def _si_seat(self, level, chapter=None):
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

    def _si_outstanding(self, invoice):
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
        user = self._si_seat("Admin", chapter=self.chapter_b.name)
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
        # What must be gone is the READ right; this test says nothing about other rights.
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
            "Outstanding Dues Invoices by Month": self._si_outstanding(self.inv_a),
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
        user = board.user
        # The profile no longer supplies Accounts User, and a User save would drop a role it does not
        # supply, so the role goes in as a Has Role row, as a hand-given one would be.
        self._give_role(user, "Accounts User")
        self.assertIn("Accounts User", frappe.get_roles(user), "setup")
        self.assertTrue({self.inv_a, self.inv_b, self.inv_unlinked} <= self._listed(user))

    def _give_role(self, user, role):
        frappe.get_doc(
            {"doctype": "Has Role", "parent": user, "parenttype": "User", "parentfield": "roles", "role": role}
        ).insert()
        frappe.clear_cache(user=user)

    # -- national seats: Staff does not widen a board-only reader ---------------------------------

    def _national_seat(self):
        user = self._si_seat("Admin")
        self._give_role(user, "Verenigingen Staff")
        roles = set(frappe.get_roles(user))
        self.assertTrue({"Verenigingen Staff", "Verenigingen Chapter Board Member"} <= roles, "setup")
        self.assertFalse(roles & set(ERPNEXT_ROLES), "setup: still holds an accounting role")
        return user

    def test_a_seat_that_also_holds_staff_is_still_limited_to_its_own_seats(self):
        user = self._national_seat()
        listed = self._listed(user) & {self.inv_a, self.inv_b, self.inv_unlinked}
        self.assertEqual(listed, {self.inv_a})
        self.assertFalse(self._can_read(user, self.inv_b))
        self.assertFalse(self._can_read(user, self.inv_unlinked))
        with self.as_user(user):
            counted = frappe.get_list("Sales Invoice", fields=[{"COUNT": "name", "as": "n"}], filters={"name": ["in", [self.inv_a, self.inv_b, self.inv_unlinked]]})
        self.assertEqual(counted[0].n, 1)

    def test_a_seat_that_also_holds_staff_charts_and_reports_its_own_chapter_only(self):
        user = self._national_seat()
        self.assertEqual(
            self._chart_total(user, "Dues Revenue by Payment Status"), self._grand_total(self.inv_a)
        )
        names = self._report_member_names(user)
        self.assertIn(self.member_a.name, names)
        self.assertNotIn(self.member_b.name, names)

    # -- who lifts the limit: only a row of unrestricted read -------------------------------------

    def test_only_an_unrestricted_row_of_a_role_not_every_seat_holds_lifts_the_limit(self):
        from verenigingen.permissions import _unrestricted_reader_roles

        row = frappe._dict
        rows = [
            row(role="Accounts User", read=1, permlevel=0, if_owner=0),
            row(role="Verenigingen Chapter Board Member", read=1, permlevel=0, if_owner=0),
            row(role="Employee", read=1, permlevel=0, if_owner=0),  # every seat holds it
            row(role="Verenigingen Auditor", read=1, permlevel=0, if_owner=1),  # owner only
            row(role="Projects Manager", read=1, permlevel=1, if_owner=0),  # another permlevel
            row(role="Sales User", read=0, permlevel=0, if_owner=0),  # no read
        ]
        self.assertEqual(_unrestricted_reader_roles(rows, {"All", "Employee"}), {"Accounts User"})

    def test_the_shipped_board_profile_roles_do_not_lift_the_limit(self):
        from verenigingen.permissions import _sales_invoice_unrestricted_readers

        profile_roles = set(
            frappe.get_all(
                "Has Role", {"parenttype": "Role Profile", "parent": "Verenigingen Chapter Board Member"}, pluck="role"
            )
        )
        self.assertFalse(_sales_invoice_unrestricted_readers() & profile_roles)

    # -- the seat's own member, and a chapter name that holds a percent sign ----------------------

    def test_a_seat_reads_the_invoices_of_its_own_member(self):
        board = self.create_test_board_member(self.chapter_a.name, permissions_level="Admin")
        user = self._without_erpnext_roles(board.user)
        own = self._si_for_member(board.member, member=board.member, amount=44)
        self.assertIn(own, self._listed(user))
        self.assertTrue(self._can_read(user, own))

    # An invoice that names no Member belongs to the one Member who holds its Customer (#2493).

    def _own_unnamed_invoice_si(self, member, amount=55):
        """An invoice on `member`'s own Customer that names no Member; the Customer is theirs alone."""
        invoice = self._si_for_member(member, member=None, amount=amount)
        customer = frappe.db.get_value("Member", member, "customer")
        self.assertTrue(customer)
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "customer"), customer)
        self.assertEqual(frappe.get_all("Member", {"customer": customer}, pluck="name"), [member])
        return invoice

    def _reaches_si(self, user, invoice):
        return invoice in self._listed(user), bool(self._can_read(user, invoice))

    def _limited_and_national_seats_si(self):
        yield "own chapters", self._seat_si(self.chapter_a.name, "Admin")
        yield "every chapter", self._seat_si(self._national_chapter_si().name, "Financial")

    def test_a_seat_reads_its_own_invoice_that_names_no_member(self):
        for label, seat in self._limited_and_national_seats_si():
            with self.subTest(scope=label):
                own = self._own_unnamed_invoice_si(seat.member)
                for blank in (None, ""):
                    frappe.db.set_value("Sales Invoice", own, "member", blank, update_modified=False)
                    self.assertEqual(self._reaches_si(seat.user, own), (True, True), repr(blank))
                self.assertEqual(self._reaches_si(seat.user, self.inv_unlinked), (False, False), "not theirs")
                with self.as_user(seat.user):
                    self.assertFalse(frappe.has_permission("Sales Invoice", "write", doc=own, user=seat.user))

    def test_an_invoice_that_names_no_member_is_not_read_through_a_shared_customer(self):
        for label, seat in self._limited_and_national_seats_si():
            with self.subTest(scope=label):
                own = self._own_unnamed_invoice_si(seat.member)
                self.assertEqual(self._reaches_si(seat.user, own), (True, True), "control: not shared yet")
                customer = frappe.db.get_value("Member", seat.member, "customer")
                frappe.db.set_value("Member", self.member_b.name, "customer", customer)
                self.assertEqual(self._reaches_si(seat.user, own), (False, False))

    def test_an_invoice_on_the_seats_customer_that_names_another_member_is_not_theirs(self):
        seat = self._seat_si(self.chapter_a.name, "Admin")
        other = self._si_for_member(seat.member, member=self.member_b.name, amount=66)
        self.assertEqual(self._reaches_si(seat.user, other), (False, False))

    def test_the_list_costs_no_more_than_a_handful_of_extra_queries(self):
        staff = self._staff_user("SiStaff", role="Verenigingen Staff")
        with count_queries() as staff_counter:
            self._listed(staff)
        with count_queries() as seat_counter:
            self._listed(self.seats["Admin"])
        self.assertLessEqual(len(seat_counter.queries) - len(staff_counter.queries), 12)

    # -- a seat in more than one chapter ----------------------------------------------------------

    def test_a_seat_in_two_chapters_reads_the_member_invoices_of_both(self):
        chapter_c = self.create_test_chapter()
        member_c = self.create_test_member(first_name="SiScopeC")
        self.add_member_to_test_chapter(member_c.name, chapter_c.name)
        inv_c = self._si_for_member(member_c.name, member=member_c.name, amount=444)
        board = self.create_test_board_member(self.chapter_a.name, permissions_level="Admin")
        user = self._without_erpnext_roles(board.user)
        self._create_second_seat(board, self.chapter_b)
        listed = self._listed(user) & {self.inv_a, self.inv_b, inv_c, self.inv_unlinked}
        self.assertEqual(listed, {self.inv_a, self.inv_b}, "both seat chapters, not the third")
        self.assertTrue(self._can_read(user, self.inv_a))
        self.assertTrue(self._can_read(user, self.inv_b))
        self.assertFalse(self._can_read(user, inv_c))
        self.assertEqual(self._chart_total(user, "Dues Revenue by Payment Status"),
                         self._grand_total(self.inv_a) + self._grand_total(self.inv_b))
        names = self._report_member_names(user)
        self.assertTrue({self.member_a.name, self.member_b.name} <= names)
        self.assertNotIn(member_c.name, names)

    def _create_second_seat(self, board, chapter):
        second = frappe.get_doc("Chapter", chapter.name)
        second.append(
            "board_members",
            {
                "volunteer": board.volunteer,
                "chapter_role": board.chapter_role,
                "from_date": frappe.utils.today(),
                "is_active": 1,
            },
        )
        second.save(ignore_permissions=True)

    # -- the limit holds when the profile lookup cannot say which roles every seat holds ----------

    def _make_row_for_a_role_every_seat_holds(self):
        """An unrestricted read row on Sales Invoice for a role the board profile gives every seat."""
        role = "Verenigingen Member"
        self.assertTrue(
            frappe.db.exists("Has Role", {"parenttype": "Role Profile", "parent": BOARD_PROFILE, "role": role}),
            "setup: the board profile no longer gives every seat this role",
        )
        frappe.get_doc(
            {
                "doctype": "Custom DocPerm",
                "parent": "Sales Invoice",
                "parenttype": "DocType",
                "parentfield": "permissions",
                "role": role,
                "permlevel": 0,
                "read": 1,
            }
        ).insert(ignore_permissions=True)
        frappe.clear_cache(doctype="Sales Invoice")
        # the rollback at teardown does not undo a cached Meta: clear it again once the row is gone
        self.addCleanup(frappe.clear_cache, doctype="Sales Invoice")

    def _assert_the_seat_reads_its_own_invoice_only(self, user):
        listed = self._listed(user) & {self.inv_a, self.inv_b, self.inv_unlinked}
        self.assertEqual(listed, {self.inv_a})
        self.assertFalse(self._can_read(user, self.inv_b))
        self.assertFalse(self._can_read(user, self.inv_unlinked))

    def test_a_row_for_a_role_every_seat_holds_does_not_lift_the_limit(self):
        self._make_row_for_a_role_every_seat_holds()
        self.assertIn("Verenigingen Member", frappe.get_roles(self.seats["Admin"]), "setup")
        self._assert_the_seat_reads_its_own_invoice_only(self.seats["Admin"])  # control

    def test_the_limit_holds_when_the_profile_lookup_returns_nothing(self):
        self._make_row_for_a_role_every_seat_holds()
        frappe.db.delete("Has Role", {"parenttype": "Role Profile", "parent": BOARD_PROFILE})
        self.assertFalse(
            frappe.get_all("Has Role", {"parenttype": "Role Profile", "parent": BOARD_PROFILE}),
            "setup: the lookup still returns roles",
        )
        self._assert_the_seat_reads_its_own_invoice_only(self.seats["Admin"])

    def test_administrator_is_never_limited_even_when_the_profile_lookup_returns_nothing(self):
        frappe.db.delete("Has Role", {"parenttype": "Role Profile", "parent": BOARD_PROFILE})
        self.assertLessEqual({self.inv_a, self.inv_b, self.inv_unlinked}, self._listed("Administrator"))

    def test_the_limit_holds_when_the_profile_lookup_raises(self):
        self._make_row_for_a_role_every_seat_holds()
        user = self.seats["Admin"]
        with self._profile_lookup_fails() as hits:
            # an error is closed; so is a narrow answer. Only a wide one is a leak.
            for read in (
                lambda: self._listed(user) & {self.inv_b, self.inv_unlinked},
                lambda: self._can_read(user, self.inv_b),
            ):
                try:
                    answer = read()
                except Exception:  # noqa: BLE001 - any error refuses the read, which is what is asserted
                    continue
                self.assertFalse(answer, "the limit was lifted")
            self.assertTrue(hits, "control: the injected fault never fired, so nothing was shown")
        self._assert_the_seat_reads_its_own_invoice_only(user)  # control: without the fault it works

    @contextmanager
    def _profile_lookup_fails(self):
        """Driver-level fault, only for the query that reads the board profile's roles."""
        real_execute = MySQLdb.cursors.BaseCursor.execute
        hits = []

        def execute(cursor, query, args=None):
            # the query builder inlines its values, a raw query passes them: look in both
            if "tabHas Role" in str(query) and BOARD_PROFILE in f"{query} {args!r}":
                hits.append(str(query)[:60])
                raise MySQLdb.OperationalError(1205, "Lock wait timeout exceeded")
            return real_execute(cursor, query, args)

        with mock.patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
            yield hits

    # -- a Financial or Admin seat on the national chapter sees every chapter; no other seat does ----

    def _set_national_chapter_si(self, chapter_name):
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", chapter_name)
        frappe.clear_cache(doctype="Verenigingen Settings")

    def _national_chapter_si(self):
        national = self.create_test_chapter()
        self._set_national_chapter_si(national.name)
        return national

    def _seat_si(self, chapter_name, level):
        """A seat of the given Chapter Role level, profiled by the app's own sync, plus a Basic seat on
        chapter A so the own-chapter figures are not empty."""
        from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile

        seat = self.create_test_board_member(chapter_name, permissions_level=level)
        if chapter_name != self.chapter_a.name:
            self._add_seat_si(seat, self.chapter_a.name, "Test Board Approver Basic")
        sync_user_role_profile(seat.user)
        self._without_erpnext_roles(seat.user)
        return seat

    def _add_seat_si(self, board, chapter_name, role_name):
        self._get_or_create_board_role(role_name, role_name.rsplit(" ", 1)[-1])
        chapter = frappe.get_doc("Chapter", chapter_name)
        chapter.append(
            "board_members",
            {"volunteer": board.volunteer, "chapter_role": role_name, "from_date": frappe.utils.today(), "is_active": 1},
        )
        chapter.save()
        frappe.clear_cache(user=board.user)

    def _view_si(self, user):
        """What `user` reaches of the OTHER chapter's invoice, through the list, a single read, the report
        and a chart: (listed, readable, in report, chart total)."""
        listed = self.inv_b in self._listed(user)
        readable = self._can_read(user, self.inv_b)
        in_report = self.member_b.name in self._report_member_names(user)
        return listed, readable, in_report, self._chart_total(user, "Dues Revenue by Payment Status")

    ALL_SEAT_CHARTS_SI = (
        "Dues Revenue by Payment Status",
        "Monthly Dues Revenue",
        "Dues Revenue by Quarter",
        "Outstanding Dues Invoices by Month",
        "Members with Outstanding Invoices",
    )

    def _assert_sees_all_si(self, user):
        listed, readable, in_report, chart = self._view_si(user)
        self.assertEqual((listed, readable, in_report), (True, True, True))
        self.assertGreaterEqual(chart, self._grand_total(self.inv_a) + self._grand_total(self.inv_b))
        # the invoices that belong to a member, of every chapter: not one without a member link
        self.assertIn(self.inv_a, self._listed(user))
        self.assertNotIn(self.inv_unlinked, self._listed(user))
        self.assertFalse(self._can_read(user, self.inv_unlinked))
        with self.as_user(user):
            counted = frappe.get_list(
                "Sales Invoice",
                fields=[{"COUNT": "name", "as": "n"}],
                filters={"name": ["in", [self.inv_a, self.inv_b, self.inv_unlinked]]},
            )
        self.assertEqual(counted[0].n, 2)

    def _assert_all_five_charts_si(self, user):
        """Every dues chart counts the member-linked invoices of every chapter and not the unlinked one."""
        staff = self._staff_user("SiStaffCharts", role="Verenigingen Staff")
        gap = {
            "Dues Revenue by Payment Status": self._grand_total(self.inv_unlinked),
            "Monthly Dues Revenue": self._grand_total(self.inv_unlinked),
            "Dues Revenue by Quarter": self._grand_total(self.inv_unlinked),
            "Outstanding Dues Invoices by Month": self._si_outstanding(self.inv_unlinked),
        }
        own_total = {chart: self._chart_total(self.seats["Admin"], chart) for chart in self.ALL_SEAT_CHARTS_SI}
        for chart in self.ALL_SEAT_CHARTS_SI:
            with self.subTest(chart=chart):
                seat_total = self._chart_total(user, chart)
                self.assertGreater(seat_total, own_total[chart], "chapter B adds to the own chapter")
                self.assertGreaterEqual(self._chart_total(staff, chart) - seat_total, gap.get(chart, 0) - 0.0001)

    def _assert_sees_own_only_si(self, user):
        listed, readable, in_report, chart = self._view_si(user)
        self.assertEqual((listed, readable, in_report), (False, False, False))
        self.assertEqual(chart, self._grand_total(self.inv_a))
        self.assertIn(self.inv_a, self._listed(user), "control: the own chapter is still read")

    def test_a_national_financial_seat_sees_every_chapter_through_list_read_report_and_charts(self):
        self._assert_sees_all_si(self._seat_si(self._national_chapter_si().name, "Financial").user)

    def test_a_national_admin_seat_sees_every_chapter_through_list_read_report_and_charts(self):
        self._assert_sees_all_si(self._seat_si(self._national_chapter_si().name, "Admin").user)

    def test_a_national_basic_seat_stays_limited_to_its_own_seats_chapters(self):
        self._assert_sees_own_only_si(self._seat_si(self._national_chapter_si().name, "Basic").user)

    def test_an_ordinary_chapters_admin_seat_stays_limited(self):
        self._national_chapter_si()
        self._assert_sees_own_only_si(self.seats["Admin"])

    def test_an_admin_seat_elsewhere_plus_a_basic_national_seat_is_limited_to_those_two_chapters(self):
        national = self._national_chapter_si()
        seat = self._seat_si(self.chapter_a.name, "Admin")  # Admin on chapter A
        self._add_seat_si(seat, national.name, "Test Board Approver Basic")  # Basic on the national one
        listed, readable, in_report, chart = self._view_si(seat.user)
        self.assertEqual((listed, readable, in_report), (False, False, False), "chapter B is not reached")
        self.assertIn(self.inv_a, self._listed(seat.user), "control: the ordinary chapter is read")

    def test_the_national_seats_read_stays_read_only(self):
        user = self._seat_si(self._national_chapter_si().name, "Admin").user
        for ptype in ("write", "create", "delete", "submit", "cancel", "print", "export", "email"):
            for invoice in (self.inv_a, self.inv_b):
                with self.subTest(ptype=ptype, invoice=invoice):
                    self.assertFalse(self._can_ptype(user, invoice, ptype))
        self.assertTrue(self._can_ptype(user, self.inv_b, "read"), "control: read is lifted")

    def test_a_national_financial_seat_without_the_staff_role_sees_every_chapter_in_the_report(self):
        seat = self._seat_si(self._national_chapter_si().name, "Financial")
        frappe.db.delete("Has Role", {"parent": seat.user, "role": "Verenigingen Staff"})
        frappe.clear_cache(user=seat.user)
        self.assertNotIn("Verenigingen Staff", frappe.get_roles(seat.user), "setup: Staff is gone")
        self.assertIn(self.member_b.name, self._report_member_names(seat.user))
        self._assert_sees_all_si(seat.user)

    def test_a_national_seat_that_sees_every_chapter_charts_all_five_dues_charts(self):
        seat = self._seat_si(self._national_chapter_si().name, "Admin")
        self._assert_all_five_charts_si(seat.user)

    def test_a_national_seat_that_sees_every_chapter_can_not_create_an_invoice(self):
        user = self._seat_si(self._national_chapter_si().name, "Financial").user
        with self.as_user(user):
            self.assertFalse(frappe.has_permission("Sales Invoice", "create", user=user))
            draft = frappe.new_doc("Sales Invoice")
            draft.customer = frappe.db.get_value("Member", self.member_a.name, "customer")
            with self.assertRaises(frappe.PermissionError):
                draft.insert()

    def test_an_ended_national_financial_seat_lifts_nothing(self):
        national = self._national_chapter_si()
        seat = self._seat_si(national.name, "Financial")
        self._assert_sees_all_si(seat.user)  # control: the live seat lifts
        chapter = frappe.get_doc("Chapter", national.name)
        for row in chapter.board_members:
            if row.volunteer == seat.volunteer:
                row.is_active = 0
                row.to_date = frappe.utils.today()
        chapter.save()
        frappe.clear_cache(user=seat.user)
        self._assert_sees_own_only_si(seat.user)

    def test_a_national_seat_on_a_deactivated_chapter_role_lifts_nothing(self):
        seat = self._seat_si(self._national_chapter_si().name, "Financial")
        self._assert_sees_all_si(seat.user)  # control
        # Probe shortcut: the role row is switched off directly; the rollback at teardown restores it.
        frappe.db.set_value("Chapter Role", seat.chapter_role, "is_active", 0)
        self._assert_sees_own_only_si(seat.user)

    def test_a_national_seat_with_an_empty_level_counts_as_basic(self):
        seat = self._seat_si(self._national_chapter_si().name, "Financial")
        self._assert_sees_all_si(seat.user)  # control
        # Probe shortcut: the level is blanked directly (the Select cannot be saved empty from the form).
        frappe.db.set_value("Chapter Role", seat.chapter_role, "permissions_level", "")
        self._assert_sees_own_only_si(seat.user)

    def test_with_no_national_chapter_set_a_financial_seat_lifts_nothing(self):
        seat = self._seat_si(self._national_chapter_si().name, "Financial")
        self._assert_sees_all_si(seat.user)  # control
        self._set_national_chapter_si(None)
        self._assert_sees_own_only_si(seat.user)

    def test_an_unreadable_national_chapter_setting_does_not_lift_the_limit(self):
        seat = self._seat_si(self._national_chapter_si().name, "Financial")
        real_execute = MySQLdb.cursors.BaseCursor.execute
        hits = []

        def execute(cursor, query, args=None):
            if "tabSingles" in str(query) and "national_board_chapter" in f"{query} {args!r}":
                hits.append(1)
                raise MySQLdb.OperationalError(1205, "Lock wait timeout exceeded")
            return real_execute(cursor, query, args)

        frappe.db.value_cache.clear()
        with mock.patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
            for read in (lambda: self.inv_b in self._listed(seat.user), lambda: self._can_read(seat.user, self.inv_b)):
                try:
                    answer = read()
                except Exception:  # noqa: BLE001 - any error refuses the read, which is what is asserted
                    continue
                self.assertFalse(answer, "the limit was lifted")
            self.assertTrue(hits, "control: the injected fault never fired, so nothing was shown")

    def test_the_national_seat_check_costs_few_queries_and_only_a_limited_user_pays(self):
        from verenigingen.permissions import _sales_invoice_access_is_board_scoped

        self._national_chapter_si()
        user = self.seats["Basic"]
        _sales_invoice_access_is_board_scoped(user)  # warm the caches
        with count_queries() as with_setting:
            _sales_invoice_access_is_board_scoped(user)
        self._set_national_chapter_si(None)
        _sales_invoice_access_is_board_scoped(user)
        with count_queries() as without_setting:
            _sales_invoice_access_is_board_scoped(user)
        self.assertLessEqual(len(with_setting.queries) - len(without_setting.queries), 4)
        staff = self._staff_user("SiStaff", role="Verenigingen Staff")
        self._national_chapter_si()
        frappe.get_roles(staff)
        _sales_invoice_access_is_board_scoped(staff)
        with count_queries() as unlimited:
            _sales_invoice_access_is_board_scoped("Administrator")
            _sales_invoice_access_is_board_scoped(staff)
        self.assertEqual(len(unlimited.queries), 0, "a user who is not board-only never pays for the check")
