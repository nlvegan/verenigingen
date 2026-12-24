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
from verenigingen.utils.security.api_security_framework import high_security_api

MEMBER_MOD = "verenigingen.verenigingen.doctype."


def _admit_all_965(**_ignored):
    return True


def _admit_boom_965(**_ignored):
    raise ValueError("predicate blew up")


def _admit_deadlock_965(**_ignored):
    raise frappe.QueryDeadlockError("predicate deadlocked")


# Opt-in probes for the decorator's alternative admission: the tier is HIGH, which a Member-only user fails.
@high_security_api(alternative_admission=_admit_all_965)
def alt_admit_all_probe_965(x=None):
    return "reached"


@high_security_api(alternative_admission=_admit_boom_965)
def alt_admit_boom_probe_965(x=None):
    return "reached"


@high_security_api(alternative_admission=_admit_deadlock_965)
def alt_admit_deadlock_probe_965(x=None):
    return "reached"


@high_security_api()
def alt_not_opted_in_probe_965(x=None):
    return "reached"


class RecordScopeBase965(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.last_error_965 = None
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
            except Exception as exc:
                self.last_error_965 = f"{type(exc).__name__}: {exc}"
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
        if not hasattr(self, "_membership_965"):
            self._membership_965 = self.create_test_membership(member_name=self.victim.name)
        return self._membership_965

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

    def _seed_donation(self, chapter=None, amount=15.0):
        donor = self.create_test_donor(donor_name=f"Donor965 {self.uid[:6]}", donor_type="Individual")
        donation = self.create_test_donation(donor=donor.name, amount=amount)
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

    def test_get_member_termination_status_controller_twin(self):
        # membership_termination_request.py defines a whitelisted function of the same name that
        # forwards to member_utils; the forward must land on the guarded one.
        request = self._seed_termination()
        self._assert_scoped_965(
            MEMBER_MOD + "membership_termination_request.membership_termination_request."
            "get_member_termination_status",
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

    LINKED_DONATION_PATHS_965 = (
        "verenigingen.api.member.general_api.get_linked_donations",
        MEMBER_MOD + "member.member_utils.get_linked_donations",
        MEMBER_MOD + "member.member.get_linked_donations",  # the path the member form calls
    )

    def _donor_linked_to_victim_965(self):
        donor, _donation = self._seed_donation(amount=77.31)
        donor.db_set("member", self.victim.name)
        return donor

    def test_get_linked_donations_reads_by_member_record_scope(self):
        """Both copies (and the path the form calls): own-chapter board, staff and admin get the donor; a board
        of another chapter and a plain volunteer are refused. The member themselves is refused too, by the
        endpoint's HIGH tier (unchanged by this fix: a plain member never clears it)."""
        donor = self._donor_linked_to_victim_965()
        owner = self._member_user_965(self.victim, "linkeddonor")  # PROBE SHORTCUT: Member.user set directly
        for path in self.LINKED_DONATION_PATHS_965:
            for label, user in (
                ("own-chapter board", self.board_own.user),
                ("staff", self.staff_user),
                ("admin", self.admin_user),
            ):
                with self.subTest(endpoint=path, allowed=label):
                    got = self._blob(user, path, member=self.victim.name)
                    self.assertIsNotNone(got, f"{label} refused: {self.last_error_965}")
                    self.assertEqual(json.loads(got), {"success": True, "donor": donor.name})
            for label, user in (
                ("board of another chapter", self.board_other.user),
                ("volunteer", self.volunteer_user),
                ("the member (tier)", owner),
            ):
                with self.subTest(endpoint=path, refused=label):
                    self.assertIsNone(self._blob(user, path, member=self.victim.name), f"{label} was answered")
                    self.assertIn("PermissionError", self.last_error_965)

    def test_get_linked_donations_refuses_a_forbidden_and_an_unknown_member_alike(self):
        self._donor_linked_to_victim_965()
        for path in self.LINKED_DONATION_PATHS_965:
            for label, user in (("board of another chapter", self.board_other.user), ("volunteer", self.volunteer_user)):
                with self.subTest(endpoint=path, caller=label):
                    foreign = self._refusal_signature(user, path, member=self.victim.name)
                    unknown = self._refusal_signature(user, path, member="ZZ-NOPE-0001")
                    self.assertEqual(foreign[0][0], "raised", foreign)
                    self.assertEqual(foreign, unknown)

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
        donor, donation = self._seed_donation(amount=4321.17)
        self._assert_scoped_965(
            "verenigingen.utils.donation_history_manager.get_donor_summary",
            "4321.17",
            control=self.admin_user,
            attackers=(
                ("volunteer", self.volunteer_user),
                ("board of another chapter", self.board_other.user),
            ),
            donor_name=donor.name,
        )

    # ---- donation reports (Donation is staff/admin-only, #1567; a board sees its OWN chapter's) ------
    # Every report exists twice: in services/donation/reporting_service.py and as a whitelisted twin of
    # the same name in the Donation controller. Both are exercised, because the controller twins never
    # reach the service module's whitelisted functions.
    DONATION_TWINS_965 = (
        "verenigingen.services.donation.reporting_service.",
        "verenigingen.verenigingen.doctype.donation.donation.",
    )
    ORG_WIDE_REPORTS_965 = (
        ("get_anbi_donations_for_reporting", {"from_date": "2000-01-01", "to_date": "2100-01-01"}),
        ("get_donations_by_campaign", {"campaign": "No such campaign 965"}),
        ("get_donation_summary_by_purpose", {}),
        ("get_donation_accounting_summary", {}),
        ("create_donation_allocation_report", {}),
    )

    def _permission_refused_965(self, user, path, **kwargs):
        """True when the call was refused FOR PERMISSION: a PermissionError, or the runner's wrapped one."""
        module, _, name = path.rpartition(".")
        fn = getattr(importlib.import_module(module), name)
        with self.as_user(user):
            try:
                result = fn(**kwargs)
            except frappe.PermissionError:
                return True
            except Exception:
                return False
        return "permission to read donations" in json.dumps(result, default=str)

    def test_get_donations_by_chapter_board_of_that_chapter_only(self):
        donor, donation = self._seed_donation(chapter=self.chapter_b.name)
        for prefix in self.DONATION_TWINS_965:
            path = prefix + "get_donations_by_chapter"
            for label, user in (
                ("board of the chapter itself", self.board_own.user),
                ("staff", self.staff_user),
                ("administrator", self.admin_user),
            ):
                blob = self._blob(user, path, chapter=self.chapter_b.name)
                self.assertIsNotNone(blob, f"{label} refused by {path}")
                self.assertIn(donation.name, blob)
            for label, user in (
                ("board of another chapter", self.board_other.user),
                ("volunteer", self.volunteer_user),
            ):
                self.assertTrue(
                    self._permission_refused_965(user, path, chapter=self.chapter_b.name),
                    f"{label} was not refused by {path}",
                )

    def test_get_donations_by_chapter_refuses_foreign_and_unknown_chapter_alike(self):
        self._seed_donation(chapter=self.chapter_b.name)
        for prefix in self.DONATION_TWINS_965:
            path = prefix + "get_donations_by_chapter"
            foreign = self._refusal_signature(self.board_other.user, path, chapter=self.chapter_b.name)
            unknown = self._refusal_signature(self.board_other.user, path, chapter="No such chapter 965")
            self.assertEqual(foreign, unknown, path)

    def test_org_wide_donation_reports_stay_staff_only(self):
        self._seed_donation(chapter=self.chapter_b.name)
        for prefix in self.DONATION_TWINS_965:
            for name, kwargs in self.ORG_WIDE_REPORTS_965:
                path = prefix + name
                for label, user in (("staff", self.staff_user), ("administrator", self.admin_user)):
                    self.assertFalse(
                        self._permission_refused_965(user, path, **kwargs),
                        f"{label} was refused for permission by {path}",
                    )
                for label, user in (
                    ("board of the victim's chapter", self.board_own.user),
                    ("board of another chapter", self.board_other.user),
                ):
                    self.assertTrue(
                        self._permission_refused_965(user, path, **kwargs),
                        f"{label} was not refused by {path}",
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

    # ---- a member reads their OWN record (the Member DocPerm is if_owner; owner is staff here) ------
    def _member_user_965(self, member, tag):
        """A plain member's login: Member+profile, linked through Member.user. The Member row was
        created by Administrator, so ``owner`` differs from this user, as for staff-created members."""
        email = f"own965-{tag}-{self.uid[:6]}0@example.com"
        # A member who also volunteers: the plain member role is refused by the MEDIUM tier before any
        # ownership logic, which is why the attacker persona above holds the Volunteer role as well.
        self.create_test_user(email, roles=["Verenigingen Member", "Verenigingen Volunteer"])
        member.db_set("user", email)
        self.assertNotEqual(frappe.db.get_value("Member", member.name, "owner"), email)
        return email

    def test_member_reads_own_record_but_not_another_members(self):
        """Each member-keyed endpoint a plain member can reach: own id answers, another member's id does not."""
        self._seed_customer()
        schedule = self._seed_schedule()
        request = self._seed_termination()
        amendment = self._seed_amendment()
        join_request = self._seed_join_request(self.victim, self.create_test_chapter())
        donor, _donation = self._seed_donation(amount=4321.17)
        donor.db_set("member", self.victim.name)
        owner = self._member_user_965(self.victim, "owner")
        other = self._member_user_965(self.bystander, "other")
        cases = [
            (MEMBER_MOD + "member.member_utils.get_member_termination_status", {"member": self.victim.name}, request.name),
            ("verenigingen.api.manual_invoice_generation.get_member_invoice_info", {"member_name": self.victim.name}, self.victim.customer),
            ("verenigingen.api.member.financial_api.get_current_dues_schedule_details", {"member": self.victim.name}, schedule.name),
            (MEMBER_MOD + "chapter_join_request.chapter_join_request.get_member_chapter_join_requests", {"member_name": self.victim.name}, join_request.name),
            (MEMBER_MOD + "contribution_amendment_request.contribution_amendment_request.get_member_pending_contribution_amendments", {"member_name": self.victim.name}, amendment.name),
            ("verenigingen.utils.donation_history_manager.get_donor_summary", {"donor_name": donor.name}, "4321.17"),
        ]
        for path, kwargs, marker in cases:
            with self.subTest(endpoint=path.rsplit(".", 1)[1]):
                got = self._blob(owner, path, **kwargs)
                self.assertIsNotNone(got, f"the member was refused their own record: {self.last_error_965}")
                self.assertIn(marker, got)
                foreign = self._blob(other, path, **kwargs)
                self.assertTrue(foreign is None or marker not in foreign, "another member read it")

    def test_own_record_pass_is_read_only(self):
        """Owning the Member record grants read through the shared helper, never write."""
        from verenigingen.utils.security.permission_existence_guard import require_record_permission

        owner = self._member_user_965(self.victim, "ro")
        with self.as_user(owner):
            require_record_permission("Member", self.victim.name)  # read: passes
            with self.assertRaises(frappe.PermissionError):
                require_record_permission("Member", self.victim.name, "write")

    def test_member_reads_own_coverage_timeline(self):
        self._seed_membership()
        owner = self._member_user_965(self.victim, "cov")
        path = (
            "verenigingen.verenigingen.report.membership_dues_coverage_analysis."
            "membership_dues_coverage_analysis.get_coverage_timeline_data"
        )
        self.assertIsNotNone(self._blob(owner, path, member=self.victim.name))

    # ---- a % in a scope fragment (a member's login is free text) -----------------------------
    def test_scoped_raw_sql_survives_a_percent_sign_in_the_callers_login(self):
        """Control (green on the previous commit too): the own-record arm of the Member scope quotes the login.

        Review round 1 asked for escaping of a literal % in a scope fragment. Measured: frappe.db.escape
        already doubles it, so the fragment is correct for the params queries that use it, and doubling it
        again would stop matching the own row, which this test would catch. Chapter names cannot hold a %
        (Chapter validation refuses it), so the e-mail is the only way in."""
        from verenigingen.utils.member_performance_optimizer import member_optimizer

        email = f"pct%965-{self.uid[:6]}0@example.com"
        self.create_test_user(email, roles=["Verenigingen Member"])
        member = self.create_test_member(
            first_name="Pct", last_name=f"Scope965{self.uid[:6]}", birth_date="1994-01-01"
        )
        member.db_set({"status": "Active", "user": email})
        with self.as_user(email):
            rows = member_optimizer.bulk_load_members_optimized({}, 500)
        self.assertEqual([r["name"] for r in rows], [member.name], "the member sees their own row only")

    # ---- team-owned contact campaigns (ruling 2026-12-22) --------------------------------------
    def _campaign_965(self, owner_type, owner_reference):
        campaign = frappe.get_doc(
            {
                "doctype": "Event Contact Campaign",
                "campaign_name": f"Campaign965 {self.uid[:6]}",
                "chapter": self.chapter_b.name,
                "event_type": "Other",
                "status": "Active",
                "owner_type": owner_type,
                "owner_reference": owner_reference,
            }
        ).insert()
        self.track_doc("Event Contact Campaign", campaign.name)
        return campaign

    def _team_with_member_965(self, user):
        """A Team whose only active member is the volunteer behind ``user``."""
        team = self.create_test_team()
        volunteer = frappe.db.get_value(
            "Volunteer", {"member": frappe.db.get_value("Member", {"user": user}, "name")}, "name"
        )
        self.create_test_team_member(team.name, volunteer)
        return team

    def test_owning_team_member_gets_name_email_phone_of_the_campaigns_contactable_members(self):
        path = MEMBER_MOD + "event_contact_campaign.event_contact_campaign.get_contactable_members"
        team = self._team_with_member_965(self.board_other.user)  # board of ANOTHER chapter, on the team
        other_team = self._team_with_member_965(self.board_own.user)
        campaign = self._campaign_965("Team", team.name)
        got = json.loads(
            self._blob(self.board_other.user, path, chapter=self.chapter_b.name, campaign=campaign.name)
        )
        row = next(r for r in got if r["member"] == self.victim.name)
        self.assertEqual(set(row), {"member", "member_name", "email", "phone"})
        self.assertEqual(row["email"], self.victim.email)
        # Not on the owning team: a user on another team, and one on no team, get the ordinary scope.
        self.assertNotIn(
            self.victim.email, self._blob(self.volunteer_user, path, chapter=self.chapter_b.name, campaign=campaign.name) or ""
        )
        other_campaign = self._campaign_965("Team", other_team.name)
        self.assertNotIn(
            self.victim.email,
            self._blob(self.board_other.user, path, chapter=self.chapter_b.name, campaign=other_campaign.name) or "",
            "a member of ANOTHER team read this campaign's contactable members",
        )
        # No campaign named: the ordinary scope, team membership counts for nothing.
        self.assertNotIn(
            self.victim.email, self._blob(self.board_other.user, path, chapter=self.chapter_b.name) or ""
        )

    def test_chapter_owned_campaign_does_not_open_the_team_path(self):
        path = MEMBER_MOD + "event_contact_campaign.event_contact_campaign.get_contactable_members"
        team = self._team_with_member_965(self.board_other.user)
        campaign = self._campaign_965("Chapter", self.chapter_b.name)
        self.assertNotIn(
            self.victim.email,
            self._blob(self.board_other.user, path, chapter=self.chapter_b.name, campaign=campaign.name) or "",
        )
        self.assertIsNotNone(team)

    def test_import_contactable_members_serves_the_owning_team_only(self):
        path = MEMBER_MOD + "event_contact_campaign.event_contact_campaign.import_contactable_members"
        team = self._team_with_member_965(self.board_other.user)
        campaign = self._campaign_965("Team", team.name)
        stranger_team = self._team_with_member_965(self.board_own.user)
        stranger_campaign = self._campaign_965("Team", stranger_team.name)
        self._blob(self.board_other.user, path, docname=campaign.name)
        members = frappe.get_all("Event Contact Campaign Member", filters={"parent": campaign.name}, pluck="member") if frappe.db.exists("DocType", "Event Contact Campaign Member") else [r.member for r in frappe.get_doc("Event Contact Campaign", campaign.name).contact_list]
        self.assertIn(self.victim.name, members)
        self._blob(self.board_other.user, path, docname=stranger_campaign.name)
        self.assertNotIn(
            self.victim.name,
            [r.member for r in frappe.get_doc("Event Contact Campaign", stranger_campaign.name).contact_list],
        )

    # ---- who may point a campaign at a chapter (review round 2, finding 1) -----------------------
    ECC_MOD_965 = MEMBER_MOD + "event_contact_campaign.event_contact_campaign."

    def _campaign_doc_965(self, chapter, owner_type, owner_reference, tag="x"):
        return frappe.get_doc(
            {
                "doctype": "Event Contact Campaign",
                "campaign_name": f"Campaign965{tag} {self.uid[:6]}",
                "chapter": chapter,
                "event_type": "Other",
                "status": "Draft",
                "owner_type": owner_type,
                "owner_reference": owner_reference,
            }
        )

    def _insert_as_user_965(self, user, doc):
        """Insert ``doc`` as ``user`` through the normal permission path; tracks it for teardown."""
        with self.as_user(user):
            doc.insert()
        self.track_doc("Event Contact Campaign", doc.name)
        return doc

    def test_a_team_member_cannot_create_a_team_campaign_naming_a_chapter_they_have_no_seat_on(self):
        team = self._team_with_member_965(self.board_other.user)  # board of chapter A, on the team
        doc = self._campaign_doc_965(self.chapter_b.name, "Team", team.name, "self")
        with self.as_user(self.board_other.user):
            with self.assertRaises(frappe.PermissionError):
                doc.insert()
        self.assertFalse(frappe.db.exists("Event Contact Campaign", {"campaign_name": doc.campaign_name}))

    def test_a_team_member_cannot_repoint_a_legitimate_campaign_at_another_chapter(self):
        team = self._team_with_member_965(self.board_other.user)
        own = self._insert_as_user_965(
            self.board_other.user, self._campaign_doc_965(self.chapter_a.name, "Team", team.name, "own")
        )
        self.assertTrue(own.name)
        with self.as_user(self.board_other.user):
            doc = frappe.get_doc("Event Contact Campaign", own.name)
            doc.chapter = self.chapter_b.name
            with self.assertRaises(frappe.PermissionError):
                doc.save()
        self.assertEqual(frappe.db.get_value("Event Contact Campaign", own.name, "chapter"), self.chapter_a.name)
        # ... and neither the read path nor the import serves the victim chapter through it.
        self.assertNotIn(
            self.victim.email,
            self._blob(
                self.board_other.user,
                self.ECC_MOD_965 + "get_contactable_members",
                chapter=self.chapter_b.name,
                campaign=own.name,
            )
            or "",
        )

    def test_changing_owner_type_or_reference_is_checked_too(self):
        """A team member who may write a campaign of a chapter they have no seat on (staff made it, their
        team owns it) cannot hand it to ANOTHER team they sit on: the owner fields are checked like chapter.
        The write stays allowed by the document rule (they are on the new team too), so only the owner
        check can refuse it."""
        team = self._team_with_member_965(self.board_other.user)
        second_team = self._team_with_member_965(self.board_other.user)
        campaign = self._campaign_965("Team", team.name)  # chapter B, staff-made
        with self.as_user(self.board_other.user):
            doc = frappe.get_doc("Event Contact Campaign", campaign.name)
            doc.owner_reference = second_team.name
            with self.assertRaises(frappe.PermissionError):
                doc.save()
        self.assertEqual(frappe.db.get_value("Event Contact Campaign", campaign.name, "owner_reference"), team.name)

    def test_legitimate_creators_still_create_and_edit_campaigns(self):
        team_other = self._team_with_member_965(self.board_other.user)
        # staff: any chapter, any owner
        made = self._insert_as_user_965(
            self.staff_user, self._campaign_doc_965(self.chapter_b.name, "Team", team_other.name, "staff")
        )
        self.assertEqual(made.chapter, self.chapter_b.name)
        # a board member: their OWN chapter, owned by the chapter, by a team they sit on, or by themselves
        for owner_type, ref in (
            ("Chapter", self.chapter_a.name),
            ("Team", team_other.name),
            ("User", self.board_other.user),
        ):
            doc = self._insert_as_user_965(
                self.board_other.user, self._campaign_doc_965(self.chapter_a.name, owner_type, ref, owner_type)
            )
            self.assertEqual(doc.chapter, self.chapter_a.name)
        # the form's save path: a later edit that leaves chapter and owner alone is not re-checked
        with self.as_user(self.board_other.user):
            doc = frappe.get_doc("Event Contact Campaign", doc.name)
            doc.campaign_name = f"Renamed965 {self.uid[:6]}"
            doc.save()
        # staff may re-point
        with self.as_user(self.staff_user):
            doc = frappe.get_doc("Event Contact Campaign", doc.name)
            doc.chapter = self.chapter_b.name
            doc.save()
        # system saves are exempt
        sys_doc = self._campaign_doc_965(self.chapter_b.name, "Team", team_other.name, "sys")
        sys_doc.flags.ignore_permissions = True
        with self.as_user(self.board_other.user):
            sys_doc.insert()
        self.track_doc("Event Contact Campaign", sys_doc.name)

    def test_import_contactable_members_refuses_a_foreign_and_an_unknown_campaign_alike(self):
        path = self.ECC_MOD_965 + "import_contactable_members"
        foreign = self._campaign_965("Chapter", self.chapter_b.name)
        self.assertTrue(frappe.db.exists("Event Contact Campaign", foreign.name))
        for label, user in (("board of another chapter", self.board_other.user),):
            with self.subTest(caller=label):
                signature_foreign = self._refusal_signature(user, path, docname=foreign.name)
                signature_unknown = self._refusal_signature(user, path, docname="ECC-NOPE-0001")
                self.assertEqual(signature_foreign[0][0], "raised", signature_foreign)
                self.assertEqual(signature_foreign, signature_unknown)

    # ---- plain team volunteers and running campaigns (rulings 2026-12-22) ------------------------------
    def _plain_member_user_965(self, tag, volunteer=True):
        """A login with Member (+ Volunteer) roles, a linked Member, and (optionally) a Volunteer row.
        No board or staff profile, so the HIGH tier refuses it on develop."""
        member = self.create_test_member(
            first_name=tag, last_name=f"Plain965{self.uid[:6]}", birth_date="1992-01-01"
        )
        email = f"plain965-{tag.lower()}-{frappe.generate_hash(length=6)}0@example.com"
        roles = ["Verenigingen Member"] + (["Verenigingen Volunteer"] if volunteer else [])
        self.create_test_user(email, roles=roles)
        member.db_set({"status": "Active", "user": email})
        vol = self.create_test_volunteer(member.name) if volunteer else None
        return email, vol

    def _plain_team_volunteer_965(self, team=None):
        email, vol = self._plain_member_user_965("TeamVol")
        team = team or self.create_test_team()
        row = self.create_test_team_member(team.name, vol.name)
        return email, team, row

    def _list_965(self, user, campaign, chapter=None):
        return self._blob(
            user, self.ECC_MOD_965 + "get_contactable_members",
            chapter=chapter or self.chapter_b.name, campaign=campaign,
        )

    def test_a_plain_team_volunteer_reads_the_running_campaigns_list_and_nothing_else(self):
        email, team, _row = self._plain_team_volunteer_965()
        campaign = self._campaign_965("Team", team.name)
        campaign.db_set("status", "Active")
        got = json.loads(self._list_965(email, campaign.name))
        row = next(r for r in got if r["member"] == self.victim.name)
        self.assertEqual(set(row), {"member", "member_name", "email", "phone"})
        # Without the campaign, or for another chapter, the same login is refused as on develop.
        module = importlib.import_module(self.ECC_MOD_965.rstrip("."))
        with self.as_user(email):
            with self.assertRaises(frappe.PermissionError):
                module.get_contactable_members(chapter=self.chapter_b.name)
            with self.assertRaises(frappe.PermissionError):
                module.get_contactable_members(chapter=self.chapter_a.name, campaign=campaign.name)

    def test_a_plain_team_volunteer_cannot_trigger_the_import_write(self):
        """KEPT RULE: import writes the contact list onto the campaign, and a plain volunteer holds no
        DocPerm on Event Contact Campaign, so the import stays refused for them; only the read opens."""
        email, team, _row = self._plain_team_volunteer_965()
        campaign = self._campaign_965("Team", team.name)
        campaign.db_set("status", "Active")
        module = importlib.import_module(self.ECC_MOD_965.rstrip("."))
        with self.as_user(email):
            with self.assertRaises(frappe.PermissionError):
                module.import_contactable_members(docname=campaign.name)
        self.assertEqual(frappe.get_doc("Event Contact Campaign", campaign.name).contact_list, [])

    def test_only_a_running_campaign_serves_the_team_path(self):
        email, team, _row = self._plain_team_volunteer_965()
        outsider, _vol = self._plain_member_user_965("Outsider")
        campaign = self._campaign_965("Team", team.name)
        for status in ("Draft", "Completed", "Cancelled"):
            campaign.db_set("status", status)
            with self.subTest(status=status):
                member_sig = self._refusal_signature(
                    email, self.ECC_MOD_965 + "get_contactable_members",
                    chapter=self.chapter_b.name, campaign=campaign.name,
                )
                outsider_sig = self._refusal_signature(
                    outsider, self.ECC_MOD_965 + "get_contactable_members",
                    chapter=self.chapter_b.name, campaign=campaign.name,
                )
                self.assertEqual(member_sig[0][0], "raised", member_sig)
                self.assertEqual(member_sig, outsider_sig, "a non-running campaign must look like 'not on the team'")
        campaign.db_set("status", "Active")
        self.assertIn(self.victim.email, self._list_965(email, campaign.name))
        campaign.db_set("status", "Cancelled")  # moved back: stops serving
        self.assertIsNone(self._list_965(email, campaign.name))
        # The ordinary path is untouched by the status: a board member of the chapter still reads it.
        self.assertIn(self.victim.email, self._list_965(self.board_own.user, campaign.name))

    def test_team_path_needs_an_active_row_on_the_owning_team(self):
        email, team, row = self._plain_team_volunteer_965()
        other_email, _other_team, _ = self._plain_team_volunteer_965()  # on ANOTHER team
        campaign = self._campaign_965("Team", team.name)
        campaign.db_set("status", "Active")
        self.assertIsNone(self._list_965(other_email, campaign.name), "a member of another team was admitted")
        frappe.db.set_value("Team Member", row.name, "is_active", 0)  # Mock justified: probe shortcut for leaving the team
        self.assertIsNone(self._list_965(email, campaign.name), "an inactive Team Member row was admitted")

    NON_TEAM_ADMISSION_965 = {
        # caller -> does the call get past the HIGH tier (PermissionError means refused at the door)?
        "member only": False,
        "volunteer on no team": False,
        "volunteer on another team": False,
        "board of another chapter": True,
        "basic seat of another chapter": True,
        "staff": True,
        "administrator": True,
    }

    def test_callers_outside_the_owning_team_are_admitted_exactly_as_before(self):
        """The admission table of the endpoint for every caller who is NOT on the owning team. Run on the
        branch and on the tree before the team rule (08573028d): identical rows, because the tier bypass
        answers False for all of them."""
        team = self.create_test_team()
        self._plain_team_volunteer_965(team)
        campaign = self._campaign_965("Team", team.name)
        campaign.db_set("status", "Active")
        member_only, _ = self._plain_member_user_965("MemberOnly", volunteer=False)
        no_team, _ = self._plain_member_user_965("NoTeam")
        other_team_user, _other_team, _ = self._plain_team_volunteer_965()
        basic = self.create_test_board_member(self.chapter_a.name, "Basic", role_name=f"Test 965 basic {self.uid[:6]}")
        callers = {
            "member only": member_only,
            "volunteer on no team": no_team,
            "volunteer on another team": other_team_user,
            "board of another chapter": self.board_other.user,
            "basic seat of another chapter": basic.user,
            "staff": self.staff_user,
            "administrator": self.admin_user,
        }
        module = importlib.import_module(self.ECC_MOD_965.rstrip("."))
        observed = {}
        for label, user in callers.items():
            with self.as_user(user):
                try:
                    module.get_contactable_members(chapter=self.chapter_b.name, campaign=campaign.name)
                    observed[label] = True
                except frappe.PermissionError:
                    observed[label] = False
        self.assertEqual(observed, self.NON_TEAM_ADMISSION_965)

    def test_foreign_and_unknown_campaign_look_alike_to_callers_outside_the_team(self):
        path = self.ECC_MOD_965 + "get_contactable_members"
        no_team, _ = self._plain_member_user_965("NoTeam2")
        team = self.create_test_team()
        campaign = self._campaign_965("Team", team.name)
        campaign.db_set("status", "Active")
        for label, user in (("volunteer on no team", no_team), ("board of another chapter", self.board_other.user)):
            with self.subTest(caller=label):
                foreign = self._refusal_signature(user, path, chapter=self.chapter_b.name, campaign=campaign.name)
                unknown = self._refusal_signature(user, path, chapter=self.chapter_b.name, campaign="ECC-NOPE-0001")
                self.assertEqual(foreign, unknown)

    def test_a_plain_team_volunteer_cannot_create_repoint_or_reactivate_a_campaign(self):
        email, team, _row = self._plain_team_volunteer_965()
        with self.as_user(email):
            with self.assertRaises(frappe.PermissionError):
                self._campaign_doc_965(self.chapter_b.name, "Team", team.name, "vol").insert()
        campaign = self._campaign_965("Team", team.name)
        campaign.db_set("status", "Cancelled")
        for field, value in (("chapter", self.chapter_a.name), ("owner_type", "User"), ("status", "Active")):
            with self.as_user(email):
                try:
                    doc = frappe.get_doc("Event Contact Campaign", campaign.name)
                except frappe.PermissionError:
                    continue  # cannot even open it: nothing to edit
                setattr(doc, field, value)
                with self.assertRaises(frappe.PermissionError, msg=field):
                    doc.save()
        stored = frappe.db.get_value("Event Contact Campaign", campaign.name, ["chapter", "owner_type", "status"], as_dict=True)
        self.assertEqual(
            (stored.chapter, stored.owner_type, stored.status), (self.chapter_b.name, "Team", "Cancelled")
        )

    def test_a_board_member_on_the_team_cannot_reactivate_a_campaign_of_a_foreign_chapter(self):
        team = self._team_with_member_965(self.board_other.user)
        campaign = self._campaign_965("Team", team.name)  # chapter B, staff-made
        campaign.db_set("status", "Cancelled")
        with self.as_user(self.board_other.user):
            doc = frappe.get_doc("Event Contact Campaign", campaign.name)
            doc.status = "Active"
            with self.assertRaises(frappe.PermissionError):
                doc.save()
            doc = frappe.get_doc("Event Contact Campaign", campaign.name)
            doc.status = "Completed"  # closing it is not an opening: still allowed
            doc.save()

    # ---- the donation report runner: a refusal is a real PermissionError on both twins ----------------
    def test_the_donation_runner_raises_the_refusal_on_both_entry_points(self):
        self._seed_donation(chapter=self.chapter_b.name)
        for prefix in self.DONATION_TWINS_965:
            for name, kwargs in self.ORG_WIDE_REPORTS_965 + (("get_donations_by_chapter", {"chapter": self.chapter_b.name}),):
                path = prefix + name
                module, _, fn_name = path.rpartition(".")
                fn = getattr(importlib.import_module(module), fn_name)
                with self.as_user(self.board_other.user):
                    with self.assertRaises(frappe.PermissionError, msg=path):
                        fn(**kwargs)

    # ---- the alternative admission is not a back door (review of a2521dcbf) --------------------------
    def _member_only_965(self, tag):
        email, _vol = self._plain_member_user_965(tag, volunteer=False)
        return email

    def test_a_disabled_user_is_not_admitted_by_the_alternative_rule(self):
        """PROBE SHORTCUT: the User row is disabled with a direct write; a real login would be refused before
        this point, the point is that a direct call must not rely on that."""
        email, team, _row = self._plain_team_volunteer_965()
        campaign = self._campaign_965("Team", team.name)
        self.assertIn(self.victim.email, self._list_965(email, campaign.name))  # control: admitted while enabled
        frappe.db.set_value("User", email, "enabled", 0)
        self.assertIsNone(self._list_965(email, campaign.name), "a disabled user was admitted")

    def test_guest_is_not_admitted_by_the_alternative_rule(self):
        user = self._member_only_965("GuestCtl")
        with self.as_user(user):
            self.assertEqual(alt_admit_all_probe_965(), "reached")  # control: the rule admits a plain user
        with self.as_user("Guest"):
            with self.assertRaises(frappe.PermissionError):
                alt_admit_all_probe_965()

    def test_a_predicate_that_raises_leaves_the_caller_with_the_tier_refusal(self):
        user = self._member_only_965("Boom")
        errors_before = frappe.db.count("Error Log", {"method": "API alternative admission check failed"})
        with self.as_user(user):
            with self.assertRaises(frappe.PermissionError):
                alt_admit_boom_probe_965()
        self.assertEqual(
            frappe.db.count("Error Log", {"method": "API alternative admission check failed"}), errors_before + 1
        )

    # A name that cannot be encoded (a lone surrogate) is refused like an unknown name, before any lookup.
    MALFORMED_NAME_965 = "\ud800"

    def _malformed_vs_unknown_965(self, user, **fixed):
        """Refusal signatures (outcome, message_log, Error Log rows added) for a malformed and an unknown campaign."""
        path = self.ECC_MOD_965 + "get_contactable_members"
        unknown = self._refusal_signature(user, path, campaign="ECC-NO-SUCH-CAMPAIGN-965", **fixed)
        malformed = self._refusal_signature(user, path, campaign=self.MALFORMED_NAME_965, **fixed)
        return malformed, unknown

    def test_a_malformed_campaign_name_is_refused_like_an_unknown_one_and_is_not_logged(self):
        """Caller without tier access: the admission check must not raise (and so not log) on bad input."""
        user, _team, _row = self._plain_team_volunteer_965()
        malformed, unknown = self._malformed_vs_unknown_965(user, chapter=self.chapter_b.name)
        self.assertEqual(unknown[0][0], "raised", unknown)  # control: the unknown name is refused
        self.assertEqual(unknown[2], 0, "control: an unknown name writes no Error Log row")
        self.assertEqual(malformed, unknown)

    def test_a_malformed_campaign_name_reads_like_an_unknown_one_for_a_caller_who_clears_the_tier(self):
        """The endpoint body's own team check shares the lookup: no 500 for a caller the tier admits."""
        malformed, unknown = self._malformed_vs_unknown_965(self._staff_user_965(), chapter=self.chapter_b.name)
        self.assertEqual(unknown[0][0], "returned", unknown)  # control: staff get a list for an unknown name
        self.assertEqual(malformed, unknown)

    def test_a_malformed_chapter_name_reads_like_an_unknown_one(self):
        user, team, _row = self._plain_team_volunteer_965()
        campaign = self._campaign_965("Team", team.name)
        path = self.ECC_MOD_965 + "get_contactable_members"
        for who in (user, self._staff_user_965()):
            with self.subTest(who=who):
                unknown = self._refusal_signature(who, path, chapter="No Such Chapter 965", campaign=campaign.name)
                malformed = self._refusal_signature(
                    who, path, chapter=self.MALFORMED_NAME_965, campaign=campaign.name
                )
                self.assertEqual(malformed, unknown)

    def test_a_name_of_the_wrong_type_is_not_admitted_by_the_owning_team_rule(self):
        from verenigingen.verenigingen.doctype.event_contact_campaign import event_contact_campaign as ecc

        user, team, _row = self._plain_team_volunteer_965()
        campaign = self._campaign_965("Team", team.name)
        with self.as_user(user):
            self.assertTrue(ecc._admits_owning_team_member(chapter=self.chapter_b.name, campaign=campaign.name))
            for bad in (["x"], {"name": campaign.name}, 5, b"x", self.MALFORMED_NAME_965):
                with self.subTest(bad=repr(bad)):
                    self.assertFalse(ecc._admits_owning_team_member(chapter=self.chapter_b.name, campaign=bad))
                    self.assertFalse(ecc._caller_is_on_owning_team(bad, self.chapter_b.name))
                    self.assertFalse(ecc._caller_is_on_owning_team(campaign.name, bad))

    def test_a_database_deadlock_in_the_predicate_propagates(self):
        user = self._member_only_965("Dead")
        with self.as_user(user):
            with self.assertRaises(frappe.QueryDeadlockError):
                alt_admit_deadlock_probe_965()

    def test_an_endpoint_that_did_not_opt_in_still_refuses_the_same_caller(self):
        user = self._member_only_965("NoOptIn")
        with self.as_user(user):
            self.assertEqual(alt_admit_all_probe_965(), "reached")  # control: the opted-in sibling admits
            with self.assertRaises(frappe.PermissionError):
                alt_not_opted_in_probe_965()

    def test_the_audit_row_of_an_admitted_call_says_how_it_was_admitted(self):
        from unittest.mock import patch

        from verenigingen.utils.security.api_security_framework import APISecurityFramework

        user = self._member_only_965("Audit")
        original = APISecurityFramework.log_audit_event
        seen = []

        def spy(framework, profile, func, success, *args, **kwargs):  # Mock justified: spy, forwards to the real call
            seen.append((func.__name__, success, kwargs))
            return original(framework, profile, func, success, *args, **kwargs)

        with patch.object(APISecurityFramework, "log_audit_event", spy):
            with self.as_user(user):
                alt_admit_all_probe_965()
            with self.as_user(self.board_other.user):
                alt_not_opted_in_probe_965()
        by_name = {name: kwargs for name, _ok, kwargs in seen}
        self.assertEqual(by_name["alt_admit_all_probe_965"].get("admitted_via"), "alternative_admission")
        self.assertNotIn("admitted_via", by_name["alt_not_opted_in_probe_965"])
