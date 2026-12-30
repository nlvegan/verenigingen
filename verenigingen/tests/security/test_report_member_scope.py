# -*- coding: utf-8 -*-
"""Reports, charts and dashboard data return a chapter board seat only the members (and the member
invoices) of the chapters where it holds an active seat.

The rule is the Member list's own (`get_member_permission_query`) and the Sales Invoice scope
(`_sales_invoice_scope_condition`); the reports below used to read with `get_all` or raw SQL, which skips both.
Staff, administrators and a national seat that also holds Staff keep what those two rules give them.

Personas come through the app's own provisioning (`create_test_board_member`). Expectations come from the
fixture: two chapters, one member in each, one member in none, one applicant per chapter.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin

ERPNEXT_ROLES = ("Accounts User", "Sales User", "Purchase User")
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

PAYMENT_INFO = "verenigingen.verenigingen.report.members_without_payment_info.members_without_payment_info"
CHANGES = "verenigingen.verenigingen.report.recent_chapter_changes.recent_chapter_changes"
EXPIRING = "verenigingen.verenigingen.report.expiring_memberships.expiring_memberships"
NO_CHAPTER = "verenigingen.verenigingen.report.members_without_chapter.members_without_chapter"
TAGS = "verenigingen.verenigingen.report.volunteer_activity_by_tag.volunteer_activity_by_tag"


class TestReportMemberScope(MemberOwnershipProbeMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.chapter_x = self.create_test_chapter()
        self.chapter_y = self.create_test_chapter()
        self.member_x = self._rms_member("RmsX", self.chapter_x)
        self.member_y = self._rms_member("RmsY", self.chapter_y)
        self.member_none = self._rms_member("RmsNone", None)
        self.applicant_x = self._rms_applicant("RmsApplX", self.chapter_x)
        self.applicant_y = self._rms_applicant("RmsApplY", self.chapter_y)
        self.basic = self.create_test_board_member(self.chapter_x.name, permissions_level="Basic")
        self.admin = self.create_test_board_member(self.chapter_x.name, permissions_level="Admin")
        self.staff = self._staff_user("RmsStaff", role="Verenigingen Staff")
        self.expiring = {
            m.name: self._rms_membership(m) for m in (self.member_x, self.member_y, self.member_none)
        }

    # -- fixtures ---------------------------------------------------------------------------------

    def _rms_member(self, first_name, chapter):
        member = self.create_test_member(first_name=first_name)
        if chapter:
            self.add_member_to_test_chapter(member.name, chapter.name)
        return member

    def _rms_applicant(self, first_name, chapter):
        """A member whose only chapter row is a Pending applicant row. The two states are written directly
        (the application flow is not under test); the Member list shows such a row to the chapter's seat."""
        member = self._rms_member(first_name, chapter)
        frappe.db.set_value("Chapter Member", {"parent": chapter.name, "member": member.name}, "status", "Pending")
        frappe.db.set_value("Member", member.name, "application_status", "Pending")
        return member

    def _rms_membership(self, member):
        membership = self.create_test_membership(
            member=member.name, membership_type=self.create_test_membership_type().name
        )
        membership.submit()
        frappe.db.set_value(
            "Membership", membership.name, {"status": "Active", "renewal_date": today()}, update_modified=False
        )
        schedule = frappe.db.get_value(
            "Membership Dues Schedule", {"member": member.name, "is_template": 0}, "name", order_by="creation desc"
        )
        if schedule:
            frappe.db.set_value(
                "Membership Dues Schedule", schedule, "next_invoice_date", today(), update_modified=False
            )
        return membership.name

    def _rms_volunteer_activity(self, member, tag):
        volunteer = self.create_test_volunteer(member.name)
        activity = frappe.get_doc(
            {
                "doctype": "Volunteer Activity",
                "volunteer": volunteer.name,
                "activity_type": "Project",
                "role": "Helper",
                "status": "Active",
                "start_date": today(),
                "tags": [{"tag": tag}],
            }
        )
        activity.insert()
        self.track_doc("Volunteer Activity", activity.name)
        return volunteer.name

    def _rms_national_seat(self):
        """An Admin seat on the national chapter that also holds Staff, as a national seat does."""
        national = self.create_test_chapter()
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", national.name)
        frappe.clear_cache(doctype="Verenigingen Settings")
        seat = self.create_test_board_member(national.name, permissions_level="Admin")
        self.assertIn("Verenigingen Staff", frappe.get_roles(seat.user), "setup: a national seat holds Staff")
        return seat.user

    def _rms_seat_without_chapter(self):
        """The board role and a Member link, and no seat on any chapter."""
        return self._user_linked_to_own_member("RmsNoSeat", "Verenigingen Chapter Board Member", None)[0]

    # -- running ----------------------------------------------------------------------------------

    def _rms_rows(self, user, module, filters=None):
        import importlib

        with self.as_user(user):
            result = importlib.import_module(module).execute(frappe._dict(filters or {}))
        return result[1]

    def _rms_who(self, rows):
        """Every member name a result mentions, whatever the column is called."""
        known = {self.member_x.name, self.member_y.name, self.member_none.name,
                 self.applicant_x.name, self.applicant_y.name}
        return {value for row in rows for value in (row.values() if isinstance(row, dict) else row) if value in known}

    def _rms_expiring(self, user):
        return self._rms_rows(user, EXPIRING, {"month": MONTHS[frappe.utils.getdate().month - 1],
                                               "fiscal_year": str(frappe.utils.getdate().year)})

    def _rms_run(self, user, module):
        if module == EXPIRING:
            return self._rms_who(self._rms_expiring(user))
        return self._rms_who(self._rms_rows(user, module))

    # -- member-level reports ---------------------------------------------------------------------

    def test_a_seat_reads_its_own_chapters_members_and_no_other_in_the_member_reports(self):
        for level, seat in (("Basic", self.basic), ("Admin", self.admin)):
            for module in (PAYMENT_INFO, CHANGES, EXPIRING):
                with self.subTest(level=level, report=module.rsplit(".", 1)[-1]):
                    who = self._rms_run(seat.user, module)
                    self.assertIn(self.member_x.name, who, "control: the seat's own chapter member")
                    self.assertNotIn(self.member_y.name, who, "a member of another chapter")
                    self.assertNotIn(self.member_none.name, who, "a member of no chapter")
                    self.assertNotIn(self.applicant_y.name, who, "an applicant of another chapter")

    def test_members_without_chapter_shows_a_seat_only_its_own_chapters_applicants(self):
        for level, seat in (("Basic", self.basic), ("Admin", self.admin)):
            with self.subTest(level=level):
                who = self._rms_run(seat.user, NO_CHAPTER)
                self.assertIn(self.applicant_x.name, who, "control: an applicant of the seat's chapter")
                self.assertNotIn(self.applicant_y.name, who)
                self.assertNotIn(self.member_none.name, who, "a member of no chapter")

    def test_the_chapter_filter_does_not_reach_another_chapter(self):
        for module in (PAYMENT_INFO, CHANGES):
            for key in ("chapter", "current_chapter"):
                with self.subTest(report=module.rsplit(".", 1)[-1], filter=key):
                    rows = self._rms_rows(self.admin.user, module, {key: self.chapter_y.name})
                    self.assertFalse(self._rms_who(rows) - {self.member_x.name, self.applicant_x.name})
                    self.assertNotIn(self.member_y.name, self._rms_who(rows))

    def test_a_seat_that_changed_chapter_is_listed_for_the_chapter_it_sits_on(self):
        frappe.db.set_value("Member", self.member_x.name, "previous_chapter", self.chapter_y.name)
        frappe.db.set_value("Member", self.member_y.name, "previous_chapter", self.chapter_x.name)
        who = self._rms_run(self.admin.user, CHANGES)
        self.assertIn(self.member_x.name, who, "control: a member of the seat's chapter")
        self.assertNotIn(self.member_y.name, who, "listed for the other chapter's seat, whatever the previous chapter")

    def test_staff_administrator_and_a_national_seat_keep_every_row(self):
        national = self._rms_national_seat()
        everyone = {self.member_x.name, self.member_y.name, self.member_none.name}
        for user in (self.staff, "Administrator", national):
            for module in (PAYMENT_INFO, CHANGES, EXPIRING):
                with self.subTest(user=user, report=module.rsplit(".", 1)[-1]):
                    self.assertEqual(self._rms_run(user, module) & everyone, everyone)
            with self.subTest(user=user, report="members_without_chapter"):
                self.assertTrue(
                    {self.member_none.name, self.applicant_x.name, self.applicant_y.name}
                    <= self._rms_run(user, NO_CHAPTER)
                )

    def test_a_board_role_without_a_seat_gets_an_empty_result_and_no_error(self):
        user = self._rms_seat_without_chapter()
        for module in (PAYMENT_INFO, CHANGES, EXPIRING, NO_CHAPTER):
            with self.subTest(report=module.rsplit(".", 1)[-1]):
                rows = self._rms_expiring(user) if module == EXPIRING else self._rms_rows(user, module)
                self.assertEqual(list(rows), [])

    def test_a_plain_member_reads_no_other_members_row(self):
        user = self._user_linked_to_own_member("RmsPlain", "Verenigingen Member", None)[0]
        for module in (PAYMENT_INFO, CHANGES, EXPIRING):
            with self.subTest(report=module.rsplit(".", 1)[-1]):
                self.assertFalse(self._rms_run(user, module))

    def test_the_board_seat_runs_the_registered_reports_through_the_report_runner(self):
        from frappe.desk.query_report import run

        for report in ("Members Without Payment Info", "Recent Chapter Changes", "Members Without Chapter"):
            with self.subTest(report=report):
                with self.as_user(self.basic.user):
                    result = run(report, filters={})
                who = self._rms_who(result["result"])
                self.assertNotIn(self.member_y.name, who)
                self.assertNotIn(self.member_none.name, who)

    # -- volunteer activity by tag ----------------------------------------------------------------

    def test_volunteer_activity_by_tag_lists_a_seat_only_its_chapters_volunteers(self):
        tag = f"rms-{frappe.generate_hash(length=6)}"
        frappe.get_doc({"doctype": "Activity Tag", "tag_name": tag}).insert()
        self.track_doc("Activity Tag", tag)
        vol_x = self._rms_volunteer_activity(self.member_x, tag)
        vol_y = self._rms_volunteer_activity(self.member_y, tag)
        seen = lambda user: {row["volunteer"] for row in self._rms_rows(user, TAGS, {"tag": tag})}  # noqa: E731
        self.assertEqual(seen(self.admin.user), {vol_x})
        self.assertEqual(seen(self.basic.user), {vol_x})
        self.assertEqual(seen(self.staff), {vol_x, vol_y})
        self.assertEqual(seen("Administrator"), {vol_x, vol_y})
        self.assertEqual(seen(self._rms_seat_without_chapter()), set())

    # -- age chart --------------------------------------------------------------------------------

    def test_the_age_distribution_counts_only_the_members_the_seat_may_read(self):
        from verenigingen.api.dashboard_charts import get_member_age_distribution_chart

        def counted(user):
            with self.as_user(user):
                return sum(get_member_age_distribution_chart()["data"]["datasets"][0]["values"])

        with self.as_user(self.admin.user):
            readable = len(
                frappe.get_list(
                    "Member",
                    filters={"status": ["in", ["Active", "Pending"]], "birth_date": ["is", "set"]},
                    pluck="name",
                    limit_page_length=0,
                )
            )
        self.assertGreater(readable, 0, "fixture: the seat's member has a birth date")
        self.assertEqual(counted(self.admin.user), readable)
        self.assertGreater(counted(self.staff), readable, "control: staff counts every chapter")

    # -- Sales Invoice sources --------------------------------------------------------------------

    def _rms_invoice(self, member, chapter, amount):
        invoice = self.create_test_sales_invoice(
            member.name,
            is_membership_invoice=1,
            grand_total=amount,
            posting_date=add_days(today(), -40),
            due_date=add_days(today(), -10),
        )
        frappe.db.set_value(
            "Sales Invoice", invoice.name, {"member": member.name, "custom_member_chapter": chapter.name},
            update_modified=False,
        )
        return invoice.name

    def _rms_without_erpnext_roles(self, user):
        frappe.db.delete("Has Role", {"parent": user, "role": ["in", ERPNEXT_ROLES]})
        frappe.clear_cache(user=user)

    def _rms_chart_total(self, user, chart):
        from frappe.desk.doctype.dashboard_chart.dashboard_chart import get

        key = f"chart-data:{chart}"
        frappe.cache.delete_key(key)
        self.addCleanup(frappe.cache.delete_key, key)
        with self.as_user(self.staff):
            get(chart_name=chart)  # a staff user opens the dashboard first, filling the shared cache
        with self.as_user(user):
            data = get(chart_name=chart)
        return sum(data["datasets"][0]["values"])

    def test_a_chart_read_after_staff_has_filled_the_cache_still_shows_the_seat_its_own_figures(self):
        inv_x = self._rms_invoice(self.member_x, self.chapter_x, 111)
        self._rms_invoice(self.member_y, self.chapter_y, 222)
        own = frappe.db.get_value("Sales Invoice", inv_x, "grand_total")
        for seat in (self.basic, self.admin):
            self._rms_without_erpnext_roles(seat.user)
            self.assertEqual(self._rms_chart_total(seat.user, "Dues Revenue by Payment Status"), own)

    def test_a_member_chart_read_after_staff_has_filled_the_cache_counts_the_seats_members(self):
        with self.as_user(self.admin.user):
            readable = len(frappe.get_list("Member", filters={"status": "Active"}, pluck="name", limit_page_length=0))
        self.assertGreater(readable, 0, "fixture")
        self.assertEqual(self._rms_chart_total(self.admin.user, "Member Status Distribution"), readable)

    def test_staff_still_reads_the_all_chapter_figure_from_the_chart(self):
        inv_x = self._rms_invoice(self.member_x, self.chapter_x, 111)
        inv_y = self._rms_invoice(self.member_y, self.chapter_y, 222)
        both = sum(frappe.db.get_value("Sales Invoice", i, "grand_total") for i in (inv_x, inv_y))
        self.assertGreaterEqual(self._rms_chart_total(self.staff, "Dues Revenue by Payment Status"), both)

    def _rms_preview(self, user):
        from verenigingen.verenigingen.page.chapter_dues_allocation.chapter_dues_allocation import (
            get_allocation_preview,
        )

        with self.as_user(user):
            result = get_allocation_preview(from_date=add_days(today(), -90), to_date=today())
        return {row["chapter"] for row in result["allocations"]}

    def test_the_allocation_preview_groups_only_the_invoices_the_seat_may_read(self):
        self._rms_invoice(self.member_x, self.chapter_x, 111)
        self._rms_invoice(self.member_y, self.chapter_y, 222)
        self._rms_without_erpnext_roles(self.admin.user)
        national = self._rms_national_seat()
        self.assertEqual(self._rms_preview(self.admin.user) & {self.chapter_x.name, self.chapter_y.name},
                         {self.chapter_x.name})
        both = {self.chapter_x.name, self.chapter_y.name}
        self.assertEqual(self._rms_preview(self.staff) & both, both)
        self.assertEqual(self._rms_preview(national) & both, both)

    def test_the_overdue_report_still_lists_the_seats_own_chapter_only(self):
        from frappe.desk.query_report import run

        self._rms_invoice(self.member_x, self.chapter_x, 111)
        self._rms_invoice(self.member_y, self.chapter_y, 222)
        for seat in (self.basic, self.admin):
            self._rms_without_erpnext_roles(seat.user)
            with self.as_user(seat.user):
                rows = run("Overdue Member Payments", filters={})["result"]
            who = {row.get("member_name") for row in rows if isinstance(row, dict)}
            self.assertIn(self.member_x.name, who)
            self.assertNotIn(self.member_y.name, who)
