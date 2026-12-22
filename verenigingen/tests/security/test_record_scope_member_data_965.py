# -*- coding: utf-8 -*-
"""
#965: endpoints that return one member's records to a caller who has no relation to that member.

The security TIER decorators (standard / high) only ask "what kind of user is this"; nothing tied
the caller to the record. Each test here calls one endpoint as a realistic attacker and as a control:

* attacker 1 -- a user holding only the Verenigingen Member + Volunteer roles and NO Member link
  (reaches every MEDIUM-tier endpoint);
* attacker 2 -- a real chapter board member (role profile "Verenigingen Chapter Board Member", clears
  the HIGH tier) of a DIFFERENT chapter;
* control -- a board member of the victim's OWN chapter, who is allowed to see that chapter's members.

The victim has real rows of the kind each endpoint returns: an empty result would prove nothing.
Leak detection is "a marker unique to the victim's rows appears in the JSON of the response", so a
refusal as an exception, as ``success: false`` or as an empty list all count as "not leaked".
"""

import importlib
import json

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

MEMBER_MOD = "verenigingen.verenigingen.doctype."


class RecordScopeBase965(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.chapter_a = self.create_test_chapter()  # the attacker's chapter
        self.chapter_b = self.create_test_chapter()  # the victim's chapter
        self.victim = self.create_test_member(
            first_name="Victim", last_name=f"Scope965{self.uid[:6]}", birth_date="1990-01-01"
        )
        self.victim.db_set("status", "Active")
        self.add_member_to_test_chapter(self.victim.name, self.chapter_b.name)
        self.victim.reload()
        self.bystander = self.create_test_member(
            first_name="Bystander", last_name=f"Scope965{self.uid[:6]}", birth_date="1991-01-01"
        )
        self.bystander.db_set("status", "Active")
        self.add_member_to_test_chapter(self.bystander.name, self.chapter_a.name)
        self.bystander.reload()
        self.board_other = self.create_test_board_member(
            self.chapter_a.name, "Admin", role_name=f"Test 965 other {self.uid[:6]}"
        )
        self.board_own = self.create_test_board_member(
            self.chapter_b.name, "Admin", role_name=f"Test 965 own {self.uid[:6]}"
        )
        self.staff_user = self._staff_user_965()
        self.admin_user = self._admin_user_965()
        self.volunteer_user = self.create_test_user(
            f"vol965-{self.uid[:8]}0@example.com",
            roles=["Verenigingen Member", "Verenigingen Volunteer"],
        ).name

    def _staff_user_965(self):
        email = f"staff965-{self.uid[:8]}0@example.com"
        self.create_test_user(email, roles=["Verenigingen Member", "Verenigingen Staff"])
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        assign_role_profile_to_user(email, "Verenigingen Staff")
        return email

    def _admin_user_965(self):
        """Verenigingen Administrator: the role Donation / MijnRood Sync Event DocPerms name."""
        email = f"admin965-{self.uid[:8]}0@example.com"
        self.create_test_user(email, roles=["Verenigingen Member", "Verenigingen Administrator"])
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        assign_role_profile_to_user(email, "Verenigingen Administrator")
        return email

    # -- helpers ---------------------------------------------------------------------------
    def _blob(self, user, path, **kwargs):
        """JSON of the response, or None when the endpoint raised (a refusal)."""
        module, _, name = path.rpartition(".")
        fn = getattr(importlib.import_module(module), name)
        frappe.local.message_log = []  # Mock justified: per-request message queue
        with self.as_user(user):
            try:
                return json.dumps(fn(**kwargs), default=str)
            except Exception:
                return None

    def _assert_scoped_965(self, path, marker, attackers=None, control=None, **kwargs):
        """Attackers never see `marker`; the control (own-chapter board) does."""
        control_user = control or self.board_own.user
        got = self._blob(control_user, path, **kwargs)
        self.assertIsNotNone(got, f"control was refused by {path}")
        self.assertIn(marker, got, f"control did not get the victim's data from {path}")
        for label, user in attackers or (
            ("volunteer", self.volunteer_user),
            ("board of another chapter", self.board_other.user),
        ):
            blob = self._blob(user, path, **kwargs)
            self.assertTrue(
                blob is None or marker not in blob,
                f"{label} read the victim's data through {path}: {(blob or '')[:200]}",
            )

    # -- row seeding ------------------------------------------------------------------------
    def _seed_customer(self):
        if not self.victim.customer:
            self.link_member_to_customer(self.victim)
            self.victim.reload()
        return frappe._dict(name=self.victim.customer)

    def _seed_mandate(self):
        mandate = self.create_test_sepa_mandate(
            member_name=self.victim.name, account_holder_name=f"Holder965 {self.uid[:6]}"
        )
        self.factory.track_document("SEPA Mandate", mandate.name, priority=4)
        return mandate

    def _seed_membership(self):
        """Active membership; submitting it creates the member's dues schedule."""
        self._seed_customer()
        return self.create_test_membership(member_name=self.victim.name)

    def _seed_schedule(self):
        self._seed_membership()
        return self.get_active_schedule_for_member(self.victim.name)

    def _seed_termination(self):
        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": self.victim.name,
                # Expulsion, not Voluntary: a Voluntary quit is refused for a member inside the welcome-gift
                # commitment year, which the parity test's membership puts the victim in.
                "termination_type": "Expulsion",
                "disciplinary_documentation": "Board resolution",
                "termination_reason": f"Reason965 {self.uid[:6]}",
                "requested_by": "Administrator",
                "request_date": today(),
            }
        ).insert()
        self.track_doc("Membership Termination Request", request.name)
        return request

    def _seed_join_request(self, applicant, chapter):
        request = frappe.get_doc(
            {
                "doctype": "Chapter Join Request",
                "member": applicant.name,
                "chapter": chapter.name,
                "introduction": f"Intro965 {self.uid[:6]}",
                "request_date": today(),
            }
        )
        request.insert()
        request.submit()
        self.track_doc("Chapter Join Request", request.name)
        return request

    def _seed_amendment(self):
        membership = self._seed_membership()
        amendment = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "membership": membership.name,
                "member": self.victim.name,
                "amendment_type": "Fee Change",
                "requested_amount": 31.0,
                "reason": f"Reason965 {self.uid[:6]}",
                "effective_date": add_days(today(), 30),
                "status": "Draft",
            }
        ).insert()
        self.track_doc("Contribution Amendment Request", amendment.name)
        return amendment

    def _seed_expulsion(self):
        entry = frappe.get_doc(
            {
                "doctype": "Expulsion Report Entry",
                "member_name": self.victim.full_name,
                "member_id": self.victim.name,
                "chapter_involved": self.chapter_b.name,
                "expulsion_type": "Expulsion",
                "expulsion_date": today(),
                "initiated_by": "Administrator",
                "approved_by": "Administrator",
                "documentation": f"Doc965 {self.uid[:6]}",
            }
        ).insert()
        self.track_doc("Expulsion Report Entry", entry.name)
        return entry

    def _seed_mijnrood_event(self):
        mid = 7000000 + int(frappe.generate_hash(length=4), 16)
        event = frappe.get_doc(
            {
                "doctype": "MijnRood Sync Event",
                "mijnrood_table": "admin_member",
                "event_type": "Changed",
                "mijnrood_row_id": mid,
                "status": "Pending",
                "linked_member": self.victim.name,
                "new_data": json.dumps({"id": mid}),
                "old_data": json.dumps({"id": mid}),
            }
        ).insert()
        self.track_doc("MijnRood Sync Event", event.name)
        return event

    def _seed_donation(self, chapter=None):
        donor = self.create_test_donor(donor_name=f"Donor965 {self.uid[:6]}", donor_type="Individual")
        donation = self.create_test_donation(donor=donor.name, amount=15.0)
        if chapter:
            # Earmark after the build: the factory does not pass chapter_reference through.
            frappe.db.set_value(
                "Donation",
                donation.name,
                {"donation_purpose_type": "Chapter", "chapter_reference": chapter},
                update_modified=False,
            )
        return donor, donation


class TestRecordScopeMemberData965(RecordScopeBase965):
    # ---- member-keyed reads ---------------------------------------------------------------
    def test_get_member_termination_status(self):
        request = self._seed_termination()
        self._assert_scoped_965(
            MEMBER_MOD + "member.member_utils.get_member_termination_status",
            request.name,
            member=self.victim.name,
        )

    def test_get_member_termination_history(self):
        request = self._seed_termination()
        self._assert_scoped_965(
            MEMBER_MOD
            + "membership_termination_request.membership_termination_request.get_member_termination_history",
            request.name,
            member=self.victim.name,
        )

    def test_get_member_invoice_info(self):
        customer = self._seed_customer()
        self._seed_schedule()
        self._assert_scoped_965(
            "verenigingen.api.manual_invoice_generation.get_member_invoice_info",
            customer.name,
            member_name=self.victim.name,
        )

    def test_get_current_dues_schedule_details(self):
        schedule = self._seed_schedule()
        self._assert_scoped_965(
            "verenigingen.api.member.financial_api.get_current_dues_schedule_details",
            schedule.name,
            member=self.victim.name,
        )

    def test_get_active_sepa_mandate(self):
        mandate = self._seed_mandate()
        self._assert_scoped_965(
            "verenigingen.api.member.sepa_api.get_active_sepa_mandate",
            mandate.iban,
            member=self.victim.name,
        )

    def test_check_mandate_iban_mismatch(self):
        mandate = self._seed_mandate()
        self._assert_scoped_965(
            MEMBER_MOD + "member.member_utils.check_mandate_iban_mismatch",
            mandate.iban,
            member=self.victim.name,
            current_iban="NL91ABNA0417164300",
        )

    def test_get_member_chapter_join_requests(self):
        # The victim (a member of chapter B) asks to join a third chapter.
        request = self._seed_join_request(self.victim, self.create_test_chapter())
        self._assert_scoped_965(
            MEMBER_MOD + "chapter_join_request.chapter_join_request.get_member_chapter_join_requests",
            request.name,
            member_name=self.victim.name,
        )

    def test_get_member_pending_contribution_amendments(self):
        amendment = self._seed_amendment()
        self._assert_scoped_965(
            MEMBER_MOD
            + "contribution_amendment_request.contribution_amendment_request."
            + "get_member_pending_contribution_amendments",
            amendment.name,
            member_name=self.victim.name,
        )

    def test_get_member_expulsion_history(self):
        entry = self._seed_expulsion()
        self._assert_scoped_965(
            MEMBER_MOD + "expulsion_report_entry.expulsion_report_entry.get_member_expulsion_history",
            entry.name,
            member_id=self.victim.name,
        )

    def test_get_coverage_timeline_data(self):
        self._seed_membership()
        customer = self._seed_customer()
        invoice = self.create_test_sales_invoice(customer.name, grand_total=44.0)
        # custom_coverage_*: the coverage ledger the timeline is rebuilt from.
        invoice.db_set(
            {"custom_coverage_start_date": add_days(today(), -30), "custom_coverage_end_date": today()}
        )
        self._assert_scoped_965(
            "verenigingen.verenigingen.report.membership_dues_coverage_analysis."
            "membership_dues_coverage_analysis.get_coverage_timeline_data",
            invoice.name,
            member=self.victim.name,
        )

    def test_show_all_invoices(self):
        customer = self._seed_customer()
        invoice = self.create_test_sales_invoice(customer.name, grand_total=45.0)
        membership = self._seed_membership()
        self._assert_scoped_965(
            MEMBER_MOD + "membership.membership.show_all_invoices",
            invoice.name,
            membership_name=membership.name,
        )

    def test_get_audit_trail_details(self):
        request = self._seed_termination()
        request.append("audit_trail", {"timestamp": frappe.utils.now(), "action": f"Act965 {self.uid[:6]}",
                                       "user": "Administrator", "details": f"Det965 {self.uid[:6]}"})
        request.save()
        # Probe shortcut: get_audit_trail_details filters child rows on docstatus=1 and this parent is
        # not submittable (rows are docstatus 0), so on develop the endpoint answers [] to everybody.
        # Flip the row so the test can see what the endpoint would hand out. Not a real flow.
        frappe.db.sql(
            "UPDATE `tabTermination Audit Entry` SET docstatus = 1 WHERE parent = %s", request.name
        )
        self._assert_scoped_965(
            "verenigingen.verenigingen.report.termination_audit_report.termination_audit_report."
            "get_audit_trail_details",
            f"Det965 {self.uid[:6]}",
            request_id=request.name,
        )

    def test_diagnose_stuck_schedule(self):
        schedule = self._seed_schedule()
        self._assert_scoped_965(
            "verenigingen.api.fix_stuck_dues_schedule.diagnose_stuck_schedule",
            self.victim.name,
            schedule_name=schedule.name,
        )

    def test_fix_stuck_schedule(self):
        schedule = self._seed_schedule()
        self._assert_scoped_965(
            "verenigingen.api.fix_stuck_dues_schedule.fix_stuck_schedule",
            self.victim.name,
            schedule_name=schedule.name,
            force=0,
        )

    def test_get_member_comparison_data(self):
        event = self._seed_mijnrood_event()
        self._assert_scoped_965(
            MEMBER_MOD.replace("verenigingen.verenigingen.doctype.", "verenigingen.mijnrood_sync.doctype.")
            + "mijnrood_sync_event.mijnrood_sync_event.get_member_comparison_data",
            self.victim.first_name,
            control=self.admin_user,
            event_name=event.name,
        )

    def test_get_donor_summary(self):
        donor, donation = self._seed_donation()
        self._assert_scoped_965(
            "verenigingen.utils.donation_history_manager.get_donor_summary",
            "total_amount",
            control=self.admin_user,
            attackers=(
                ("volunteer", self.volunteer_user),
                ("board of another chapter", self.board_other.user),
            ),
            donor_name=donor.name,
        )

    # ---- donation reports (Donation is staff/admin-only, #1567) ----------------------------
    def test_get_donations_by_chapter(self):
        donor, donation = self._seed_donation(chapter=self.chapter_b.name)
        self._assert_scoped_965(
            "verenigingen.services.donation.reporting_service.get_donations_by_chapter",
            donation.name,
            control=self.admin_user,
            attackers=(
                ("board of another chapter", self.board_other.user),
                ("board of the chapter itself", self.board_own.user),
            ),
            chapter=self.chapter_b.name,
        )

    def test_create_donation_allocation_report(self):
        donor, donation = self._seed_donation(chapter=self.chapter_b.name)
        self._assert_scoped_965(
            "verenigingen.services.donation.reporting_service.create_donation_allocation_report",
            donation.name,
            control=self.admin_user,
            attackers=(
                ("board of another chapter", self.board_other.user),
                ("board of the chapter itself", self.board_own.user),
            ),
        )

    # ---- chapter-keyed reads --------------------------------------------------------------
    def test_get_chapter_join_requests(self):
        applicant = self.create_test_member(
            first_name="Applicant", last_name=f"Scope965{self.uid[:6]}", birth_date="1992-01-01"
        )
        applicant.db_set("status", "Active")
        request = self._seed_join_request(applicant, self.chapter_b)
        self._assert_scoped_965(
            MEMBER_MOD + "chapter_join_request.chapter_join_request.get_chapter_join_requests",
            request.name,
            attackers=(("board of another chapter", self.board_other.user),),
            chapter_name=self.chapter_b.name,
        )

    def test_get_contactable_members(self):
        self._assert_scoped_965(
            MEMBER_MOD + "event_contact_campaign.event_contact_campaign.get_contactable_members",
            self.victim.email,
            attackers=(("board of another chapter", self.board_other.user),),
            chapter=self.chapter_b.name,
        )

    # ---- lists: rows scoped, own-chapter rows kept -----------------------------------------
    def test_get_members_with_chapter_info_lists_only_own_chapter(self):
        path = "verenigingen.api.member_management.get_members_with_chapter_info"
        mine = self._blob(self.board_other.user, path, limit=500)
        self.assertIsNotNone(mine)
        self.assertIn(self.bystander.email, mine, "own-chapter member must stay listed")
        for label, user in (("board", self.board_other.user), ("volunteer", self.volunteer_user)):
            blob = self._blob(user, path, limit=500)
            self.assertTrue(blob is None or self.victim.email not in blob, f"{label} listed the victim")

    def test_search_members_optimized_lists_only_own_chapter(self):
        path = "verenigingen.utils.member_performance_optimizer.search_members_optimized"
        mine = self._blob(self.board_other.user, path, limit=500)
        self.assertIsNotNone(mine)
        self.assertIn(self.bystander.email, mine, "own-chapter member must stay listed")
        self.assertNotIn(self.victim.email, mine)

    def _seed_membership_with_gap(self):
        """An Active membership that started 90 days ago and was never invoiced: a coverage gap."""
        self._seed_customer()
        return self.create_test_membership(member_name=self.victim.name, start_date=add_days(today(), -90))

    def test_get_coverage_data_lists_only_own_chapter(self):
        self._seed_membership_with_gap()
        path = "verenigingen.www.dues_coverage_manager.get_coverage_data"
        got = self._blob(self.board_own.user, path, filters={})
        self.assertIsNotNone(got)
        self.assertIn(self.victim.name, got, "control: the victim's own chapter board sees the row")
        for label, user in (("board", self.board_other.user), ("volunteer", self.volunteer_user)):
            blob = self._blob(user, path, filters={})
            self.assertTrue(blob is None or self.victim.name not in blob, f"{label} saw the victim")

    def test_export_gap_analysis_exports_only_own_chapter(self):
        self._seed_membership_with_gap()
        path = (
            "verenigingen.verenigingen.report.membership_dues_coverage_analysis."
            "membership_dues_coverage_analysis.export_gap_analysis"
        )
        self.assertIn(self.victim.full_name, self._exported_text(self.board_own.user, path), "control")
        self.assertNotIn(self.victim.full_name, self._exported_text(self.board_other.user, path))

    def _exported_text(self, user, path):
        """Every cell of the xlsx the endpoint saved for `user` ('' if it refused)."""
        from io import BytesIO

        from openpyxl import load_workbook

        blob = self._blob(user, path, filters={})
        if blob is None:
            return ""
        file_url = json.loads(blob)["file_url"]
        content = frappe.get_doc("File", {"file_url": file_url}).get_content()
        sheet = load_workbook(BytesIO(content)).active
        return " ".join(str(c) for row in sheet.iter_rows(values_only=True) for c in row if c)

    def test_find_all_stuck_schedules_lists_only_own_chapter(self):
        schedule = self._seed_schedule()
        frappe.db.set_value(
            "Membership Dues Schedule",
            schedule.name,
            {"last_invoice_date": today(), "next_invoice_date": today()},
        )
        path = "verenigingen.api.fix_stuck_dues_schedule.find_all_stuck_schedules"
        got = self._blob(self.board_own.user, path)
        self.assertIsNotNone(got)
        self.assertIn(schedule.name, got, "control: own chapter board sees its member's stuck schedule")
        for label, user in (("board", self.board_other.user), ("volunteer", self.volunteer_user)):
            blob = self._blob(user, path)
            self.assertTrue(blob is None or schedule.name not in blob, f"{label} saw the schedule")

    def test_create_member_subscription_needs_write_on_that_member(self):
        # A Mollie customer id and an unsupported interval: a permitted caller is stopped by the interval
        # check (no gateway call), so the only thing that differs between callers is the permission gate.
        frappe.db.set_value("Member", self.victim.name, "mollie_customer_id", "cst_965test")
        self._assert_scoped_965(
            "verenigingen.verenigingen_payments.utils.payment_gateways.create_member_subscription",
            "Unsupported subscription interval",
            member_id=self.victim.name,
            amount=10,
            interval="5 fortnights",
        )

    def test_get_contactable_members_keeps_own_chapter_rows(self):
        """Control for the row scoping: a board member still gets their OWN chapter's members."""
        path = MEMBER_MOD + "event_contact_campaign.event_contact_campaign.get_contactable_members"
        got = self._blob(self.board_other.user, path, chapter=self.chapter_a.name)
        self.assertIsNotNone(got)
        self.assertIn(self.bystander.email, got)
        self.assertNotIn(self.victim.email, got)

    def test_join_request_list_keeps_own_chapter_rows(self):
        applicant = self.create_test_member(
            first_name="Applicant", last_name=f"Own965{self.uid[:6]}", birth_date="1993-01-01"
        )
        applicant.db_set("status", "Active")
        request = self._seed_join_request(applicant, self.chapter_a)
        path = MEMBER_MOD + "chapter_join_request.chapter_join_request.get_chapter_join_requests"
        got = self._blob(self.board_other.user, path, chapter_name=self.chapter_a.name)
        self.assertIsNotNone(got)
        self.assertIn(request.name, got)

    # ---- no existence oracle -------------------------------------------------------------------
    def _refusal_signature(self, user, path, **kwargs):
        """Everything a caller can observe of a refusal: outcome, exception, messages, Error Log rows."""
        module, _, name = path.rpartition(".")
        fn = getattr(importlib.import_module(module), name)
        frappe.local.message_log = []  # Mock justified: per-request message queue
        errors_before = frappe.db.count("Error Log")
        with self.as_user(user):
            try:
                result = fn(**kwargs)
                outcome = ("returned", type(result).__name__)
            except Exception as exc:
                outcome = ("raised", type(exc).__name__, str(exc))
        # __frappe_exc_id is a fresh random token per raised exception, not part of what a refusal says.
        log = [
            {k: v for k, v in m.items() if k != "__frappe_exc_id"} if isinstance(m, dict) else m
            for m in frappe.local.message_log
        ]
        return outcome, log, frappe.db.count("Error Log") - errors_before

    def test_refusal_is_identical_for_a_foreign_and_an_unknown_id(self):
        membership = self._seed_membership()
        schedule = self.get_active_schedule_for_member(self.victim.name)
        request = self._seed_termination()
        donor, _donation = self._seed_donation()
        event = self._seed_mijnrood_event()
        mod = MEMBER_MOD
        cases = [
            (mod + "member.member_utils.get_member_termination_status", "member", self.victim.name, {}),
            (
                mod + "membership_termination_request.membership_termination_request."
                "get_member_termination_history",
                "member",
                self.victim.name,
                {},
            ),
            ("verenigingen.api.manual_invoice_generation.get_member_invoice_info", "member_name",
             self.victim.name, {}),
            ("verenigingen.api.member.financial_api.get_current_dues_schedule_details", "member",
             self.victim.name, {}),
            ("verenigingen.api.member.sepa_api.get_active_sepa_mandate", "member", self.victim.name, {}),
            (mod + "member.member_utils.check_mandate_iban_mismatch", "member", self.victim.name,
             {"current_iban": "NL91ABNA0417164300"}),
            (mod + "chapter_join_request.chapter_join_request.get_member_chapter_join_requests",
             "member_name", self.victim.name, {}),
            (
                mod + "contribution_amendment_request.contribution_amendment_request."
                "get_member_pending_contribution_amendments",
                "member_name",
                self.victim.name,
                {},
            ),
            (mod + "expulsion_report_entry.expulsion_report_entry.get_member_expulsion_history",
             "member_id", self.victim.name, {}),
            (
                "verenigingen.verenigingen.report.membership_dues_coverage_analysis."
                "membership_dues_coverage_analysis.get_coverage_timeline_data",
                "member",
                self.victim.name,
                {},
            ),
            (mod + "membership.membership.show_all_invoices", "membership_name", membership.name, {}),
            (
                "verenigingen.verenigingen.report.termination_audit_report.termination_audit_report."
                "get_audit_trail_details",
                "request_id",
                request.name,
                {},
            ),
            ("verenigingen.api.fix_stuck_dues_schedule.diagnose_stuck_schedule", "schedule_name",
             schedule.name, {}),
            ("verenigingen.api.fix_stuck_dues_schedule.fix_stuck_schedule", "schedule_name",
             schedule.name, {"force": 0}),
            ("verenigingen.utils.donation_history_manager.get_donor_summary", "donor_name", donor.name, {}),
            (
                "verenigingen.mijnrood_sync.doctype.mijnrood_sync_event.mijnrood_sync_event."
                "get_member_comparison_data",
                "event_name",
                event.name,
                {},
            ),
            (
                "verenigingen.verenigingen_payments.utils.payment_gateways.create_member_subscription",
                "member_id",
                self.victim.name,
                {"amount": 10, "interval": "5 fortnights"},
            ),
        ]
        for path, arg, foreign_id, extra in cases:
            for label, user in (("volunteer", self.volunteer_user), ("board", self.board_other.user)):
                with self.subTest(endpoint=path.rsplit(".", 1)[1], caller=label):
                    foreign = self._refusal_signature(user, path, **{arg: foreign_id}, **extra)
                    unknown = self._refusal_signature(user, path, **{arg: "ZZ-NOPE-0001"}, **extra)
                    self.assertEqual(foreign[0][0], "raised", f"foreign id was not refused: {foreign}")
                    self.assertEqual(foreign, unknown)
