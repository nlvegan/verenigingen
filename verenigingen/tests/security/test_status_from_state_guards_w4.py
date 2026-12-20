"""W4 (private advisory): statuses that other code treats as PROOF can be hand-set by a role
that is only allowed to edit the form.

- Membership Termination Request: a chapter board member who passes the app's own
  can_terminate_member gate inserts status 'Executed'. validate_termination_request returns at
  once for 'Executed', so the disciplinary-documentation check is skipped, and the next Member
  save lets update_termination_status_display force Member.status to Banned/Quit although no
  termination step ever ran.
- Member.status / Member.application_status: `read_only` is a UI hint (Frappe does not enforce
  DocField.read_only on write) and Member.validate has no from-state guard, so a board member
  (Member DocPerm write at permlevel 0) or staff can set a Pending applicant Active/Approved with
  no Membership, dues schedule or invoice.
- Contribution Amendment Request: Staff set 'Approved'/'Applied' by hand, skipping
  approve_amendment (Pending-only check, approved_by stamp, conflict cancellation, notification).

These tests are RED on develop: the "refused" assertions fail because the write persists. Each has
a CONTROL that passes today (an adjacent legitimate write is allowed, a caller without access is
refused, the proper service path works) so the red cannot become vacuous.

PROBE SHORTCUTS: none for the writes under test (real doc.save / frappe.client.set_value as the
caller). Fixtures: the applicant is built with create_test_member(status="Pending") and placed in
the board member's chapter via add_member_to_test_chapter. The amendment is inserted as
Administrator and then taken to 'Pending Approval' with db_set (the real member self-service flow
forces that status, not exercised here). Tests run in-process, so frappe.local.request is unset:
a fix scoped to web requests (as #1811/#1850 are) would NOT turn these green, which is itself a
design finding recorded in .investigation-W4.md.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin


class TestStatusFromStateGuardsW4(MemberOwnershipProbeMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.chapter_w4 = self.create_test_chapter()
        self.board_w4 = self.create_test_board_member(self.chapter_w4.name)
        self.staff_w4 = self._staff_user("W4Staff", role="Verenigingen Staff")
        self.admin_w4 = self._staff_user("W4Admin")
        self.norole_w4 = self.create_test_user(
            f"w4.norole.{frappe.generate_hash(length=6)}@example.com", roles=["Verenigingen Member"]
        ).name

    # ----- helpers -------------------------------------------------------

    def _member_in_chapter_w4(self, **kwargs):
        member = self.create_test_member(
            first_name="W4", last_name=f"Target{frappe.generate_hash(length=5)}", **kwargs
        )
        self.add_member_to_test_chapter(member.name, self.chapter_w4.name)
        return member

    def _termination_w4(self, member, status, ttype="Expulsion"):
        return frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": member.name,
                "termination_type": ttype,
                "requested_by": frappe.session.user,
                "request_date": today(),
                "termination_date": add_days(today(), 1),
                "termination_reason": "W4 probe",
                "status": status,
            }
        )

    def _status_of_w4(self, member):
        frappe.clear_document_cache("Member", member.name)
        return frappe.db.get_value(
            "Member", member.name, ["status", "application_status", "member_end_date"], as_dict=True
        )

    # ----- Membership Termination Request --------------------------------

    def test_board_cannot_insert_executed_termination_request(self):
        member = self._member_in_chapter_w4(status="Active")
        with self.set_user(self.board_w4.user):
            doc = self._termination_w4(member, "Executed")
            with self.assertRaises(
                (frappe.ValidationError, frappe.PermissionError), msg="Executed inserted by a board member"
            ):
                doc.insert()
        self.assertFalse(
            frappe.db.exists("Membership Termination Request", {"member": member.name, "status": "Executed"})
        )

    def test_executed_request_by_board_never_bans_the_member(self):
        """Outcome, not mechanism: whatever happens to the insert, the member must not end Banned."""
        member = self._member_in_chapter_w4(status="Active")
        with self.set_user(self.board_w4.user):
            try:
                self._termination_w4(member, "Executed").insert()
            except (frappe.ValidationError, frappe.PermissionError):
                pass
        frappe.get_doc("Member", member.name).save()  # an ordinary later save (job, edit)
        self.assertEqual(self._status_of_w4(member).status, "Active")

    def test_control_board_draft_expulsion_still_needs_documentation(self):
        member = self._member_in_chapter_w4(status="Active")
        with self.set_user(self.board_w4.user):
            doc = self._termination_w4(member, "Draft")
            with self.assertRaises(frappe.ValidationError) as ctx:
                doc.insert()
        self.assertIn("Documentation is required", str(ctx.exception))

    def test_control_user_without_termination_access_cannot_insert_executed(self):
        member = self._member_in_chapter_w4(status="Active")
        with self.set_user(self.norole_w4):
            with self.assertRaises(frappe.PermissionError):
                self._termination_w4(member, "Executed").insert()

    def test_control_administrator_can_insert_executed_request(self):
        """Today's behaviour for the trusted caller (the owning service runs as system)."""
        member = self._member_in_chapter_w4(status="Active")
        doc = self._termination_w4(member, "Executed").insert()
        self.track_doc("Membership Termination Request", doc.name)
        self.assertEqual(doc.status, "Executed")

    # ----- Member.status / application_status ----------------------------

    def _pending_applicant_w4(self):
        member = self._member_in_chapter_w4(status="Pending")
        frappe.db.set_value("Member", member.name, "application_status", "Pending")
        self.assertEqual(self._status_of_w4(member).status, "Pending")
        return member

    def _hand_set_w4(self, user, member, **changes):
        with self.set_user(user):
            doc = frappe.get_doc("Member", member.name)
            for k, v in changes.items():
                doc.set(k, v)
            doc.save()

    def test_board_cannot_hand_set_pending_applicant_active(self):
        member = self._pending_applicant_w4()
        with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
            self._hand_set_w4(self.board_w4.user, member, status="Active")
        self.assertEqual(self._status_of_w4(member).status, "Pending")

    def test_board_cannot_set_status_via_client_set_value(self):
        member = self._pending_applicant_w4()
        with self.set_user(self.board_w4.user):
            with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
                frappe.client.set_value("Member", member.name, "status", "Active")
        self.assertEqual(self._status_of_w4(member).status, "Pending")

    def test_board_cannot_hand_set_application_status_approved(self):
        member = self._pending_applicant_w4()
        with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
            self._hand_set_w4(self.board_w4.user, member, application_status="Approved")
        self.assertEqual(self._status_of_w4(member).application_status, "Pending")

    def test_staff_cannot_hand_set_pending_applicant_active(self):
        member = self._pending_applicant_w4()
        with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
            self._hand_set_w4(self.staff_w4, member, status="Active")
        self.assertEqual(self._status_of_w4(member).status, "Pending")

    def test_board_cannot_revive_suspended_member_by_hand(self):
        member = self._member_in_chapter_w4(status="Active")
        frappe.db.set_value("Member", member.name, "status", "Suspended")
        with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
            self._hand_set_w4(self.board_w4.user, member, status="Active")
        self.assertEqual(self._status_of_w4(member).status, "Suspended")

    def test_control_board_can_edit_other_fields_of_chapter_member(self):
        """A guard on status must not freeze the whole record for the board."""
        member = self._member_in_chapter_w4(status="Active")
        self._hand_set_w4(self.board_w4.user, member, pronouns="she/her")
        frappe.clear_document_cache("Member", member.name)
        self.assertEqual(frappe.db.get_value("Member", member.name, "pronouns"), "she/her")
        self.assertEqual(self._status_of_w4(member).status, "Active")

    def test_control_user_without_member_access_cannot_write_status(self):
        member = self._pending_applicant_w4()
        with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
            self._hand_set_w4(self.norole_w4, member, status="Active")
        self.assertEqual(self._status_of_w4(member).status, "Pending")

    def test_control_administrator_can_write_member_status(self):
        member = self._pending_applicant_w4()
        with self.set_user("Administrator"):
            doc = frappe.get_doc("Member", member.name)
            doc.status = "Active"
            doc.save()
        self.assertEqual(self._status_of_w4(member).status, "Active")

    # ----- Contribution Amendment Request --------------------------------

    def _pending_amendment_w4(self):
        member = self.create_test_member(
            first_name="W4Amend", last_name=f"T{frappe.generate_hash(length=5)}", status="Active"
        )
        mtype = self.create_test_membership_type(
            membership_type_name=f"W4Type{frappe.generate_hash(length=6)}"
        )
        membership = self.create_test_membership(member=member.name, membership_type=mtype.name)
        membership.submit()
        amendment = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "membership": membership.name,
                "member": member.name,
                "amendment_type": "Fee Change",
                "requested_amount": 60.0,
                "reason": "W4 probe",
                "effective_date": add_days(today(), 30),
                "status": "Draft",
            }
        ).insert()
        self.track_doc("Contribution Amendment Request", amendment.name)
        amendment.db_set("status", "Pending Approval")
        return amendment

    def _amendment_state_w4(self, name):
        frappe.clear_document_cache("Contribution Amendment Request", name)
        return frappe.db.get_value(
            "Contribution Amendment Request", name, ["status", "approved_by", "approved_date"], as_dict=True
        )

    def test_staff_cannot_hand_set_amendment_approved(self):
        amendment = self._pending_amendment_w4()
        with self.set_user(self.staff_w4):
            doc = frappe.get_doc("Contribution Amendment Request", amendment.name)
            doc.status = "Approved"
            with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
                doc.save()
        state = self._amendment_state_w4(amendment.name)
        self.assertEqual(state.status, "Pending Approval")

    def test_staff_cannot_hand_set_amendment_applied(self):
        amendment = self._pending_amendment_w4()
        with self.set_user(self.staff_w4):
            doc = frappe.get_doc("Contribution Amendment Request", amendment.name)
            doc.status = "Applied"
            with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
                doc.save()
        self.assertEqual(self._amendment_state_w4(amendment.name).status, "Pending Approval")

    def test_control_staff_approve_service_stamps_approver(self):
        from verenigingen.services.approval import ContributionAmendmentApprovalService

        amendment = self._pending_amendment_w4()
        with self.set_user(self.staff_w4):
            doc = frappe.get_doc("Contribution Amendment Request", amendment.name)
            ContributionAmendmentApprovalService(doc).approve_amendment()
        state = self._amendment_state_w4(amendment.name)
        self.assertEqual(state.status, "Approved")
        self.assertEqual(state.approved_by, self.staff_w4)

    def test_control_board_cannot_write_amendment(self):
        amendment = self._pending_amendment_w4()
        with self.set_user(self.board_w4.user):
            doc = frappe.get_doc("Contribution Amendment Request", amendment.name)
            doc.status = "Approved"
            with self.assertRaises(frappe.PermissionError):
                doc.save()
        self.assertEqual(self._amendment_state_w4(amendment.name).status, "Pending Approval")

    # ----- Payment Plan ---------------------------------------------------

    def _member_user_w4(self):
        user, member = self._plain_member_linked_user("W4Plan")
        return user, member

    def _request_plan_w4(self, user, member):
        from verenigingen.api import payment_plan_management as ppm

        with self.set_user(user):
            result = ppm.request_payment_plan(member=member.name, total_amount=120.0, preferred_installments=3)
        self.assertTrue(result["success"], msg=result)
        return result["data"]["payment_plan_id"]

    def _plan_state_w4(self, name):
        frappe.clear_document_cache("Payment Plan", name)
        return frappe.db.get_value("Payment Plan", name, ["status", "total_amount"], as_dict=True)

    def test_control_request_flow_creates_plan_in_initial_status(self):
        user, member = self._member_user_w4()
        name = self._request_plan_w4(user, member)
        self.track_doc("Payment Plan", name)
        self.assertEqual(self._plan_state_w4(name).status, "Draft")

    def test_member_cannot_self_activate_plan(self):
        user, member = self._member_user_w4()
        name = self._request_plan_w4(user, member)
        self.track_doc("Payment Plan", name)
        with self.set_user(user):
            doc = frappe.get_doc("Payment Plan", name)
            doc.status = "Active"
            with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
                doc.save()
        self.assertEqual(self._plan_state_w4(name).status, "Draft")

    def test_member_cannot_edit_plan_amounts(self):
        user, member = self._member_user_w4()
        name = self._request_plan_w4(user, member)
        self.track_doc("Payment Plan", name)
        with self.set_user(user):
            doc = frappe.get_doc("Payment Plan", name)
            doc.total_amount = 1.0
            with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
                doc.save()
        self.assertEqual(self._plan_state_w4(name).total_amount, 120.0)

    def test_member_cannot_insert_plan_outside_request_flow(self):
        user, member = self._member_user_w4()
        with self.set_user(user):
            doc = frappe.get_doc(
                {
                    "doctype": "Payment Plan",
                    "member": member.name,
                    "plan_type": "Equal Installments",
                    "total_amount": 1.0,
                    "number_of_installments": 2,
                    "frequency": "Monthly",
                    "start_date": today(),
                    "status": "Draft",
                }
            )
            with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
                doc.insert()
        self.assertFalse(frappe.db.exists("Payment Plan", {"member": member.name}))

    def test_control_application_plan_starts_pending_and_approve_flow_activates_it(self):
        from verenigingen.verenigingen_payments.doctype.payment_plan import payment_plan as ppm

        user, member = self._member_user_w4()
        with self.set_user(self.admin_w4):
            name = ppm.create_payment_plan_from_application(member.name, 120.0, 3, "Monthly")
        self.track_doc("Payment Plan", name)
        self.assertEqual(self._plan_state_w4(name).status, "Pending Approval")
        with self.set_user(self.admin_w4):
            ppm.approve_payment_plan(name)
        self.assertEqual(self._plan_state_w4(name).status, "Active")

    def test_control_activate_flow_moves_draft_plan_to_active_for_staff(self):
        user, member = self._member_user_w4()
        name = self._request_plan_w4(user, member)
        self.track_doc("Payment Plan", name)
        with self.set_user(self.staff_w4):
            self.assertTrue(frappe.get_doc("Payment Plan", name).activate_plan())
        self.assertEqual(self._plan_state_w4(name).status, "Active")

    def test_staff_cannot_hand_set_plan_status(self):
        user, member = self._member_user_w4()
        name = self._request_plan_w4(user, member)
        self.track_doc("Payment Plan", name)
        with self.set_user(self.staff_w4):
            doc = frappe.get_doc("Payment Plan", name)
            doc.status = "Active"
            with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
                doc.save()
        self.assertEqual(self._plan_state_w4(name).status, "Draft")

    # ----- review round 1 -------------------------------------------------

    def test_board_cannot_hand_set_termination_request_approved(self):
        member = self._member_in_chapter_w4(status="Active")
        request = self._termination_w4(member, "Draft", ttype="Voluntary").insert()
        self.track_doc("Membership Termination Request", request.name)
        with self.set_user(self.board_w4.user):
            doc = frappe.get_doc("Membership Termination Request", request.name)
            doc.status = "Approved"
            with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
                doc.save()
        frappe.clear_document_cache("Membership Termination Request", request.name)
        self.assertEqual(frappe.db.get_value("Membership Termination Request", request.name, "status"), "Draft")

    def test_staff_cannot_hand_set_amendment_failed_or_cancelled(self):
        for value in ("Failed", "Cancelled"):
            amendment = self._pending_amendment_w4()
            with self.set_user(self.staff_w4):
                doc = frappe.get_doc("Contribution Amendment Request", amendment.name)
                doc.status = value
                with self.assertRaises((frappe.ValidationError, frappe.PermissionError), msg=value):
                    doc.save()
            self.assertEqual(self._amendment_state_w4(amendment.name).status, "Pending Approval", value)

    def test_csv_import_status_update_works_for_non_administrator_import_user(self):
        """update_member_fields (CSV import / MijnRood apply_changed_member) is an owning flow."""
        from verenigingen.services.csv_import.member_import_service import MemberImportService

        member = self._member_in_chapter_w4(status="Active")
        frappe.db.set_value("Member", member.name, "status", "Suspended")
        with self.set_user(self.admin_w4):
            doc = frappe.get_doc("Member", member.name)
            MemberImportService().update_member_fields(doc, {"membership_type": "lid"}, "W4-IMPORT")
            doc.save()
        self.assertEqual(self._status_of_w4(member).status, "Active")

    def _overdue_plan_w4(self):
        user, member = self._member_user_w4()
        plan = frappe.get_doc(
            {
                "doctype": "Payment Plan",
                "member": member.name,
                "plan_type": "Equal Installments",
                "total_amount": 90.0,
                "installment_amount": 30.0,
                "number_of_installments": 3,
                "frequency": "Monthly",
                "start_date": add_days(today(), -120),
                "status": "Active",
            }
        ).insert()
        self.track_doc("Payment Plan", plan.name)
        return plan

    def test_staff_overdue_marking_may_suspend_the_plan(self):
        plan = self._overdue_plan_w4()
        with self.set_user(self.staff_w4):
            for number in (1, 2, 3):
                frappe.get_doc("Payment Plan", plan.name).mark_installment_overdue(number)
        self.assertEqual(self._plan_state_w4(plan.name).status, "Suspended")

    def test_process_payment_ignores_forged_client_doc(self):
        """run_doc_method(docs=...) builds the doc from client JSON: booking must re-read the DB row."""
        plan = self._overdue_plan_w4()
        forged = frappe.get_doc(plan.as_dict())
        forged.total_amount = 1.0
        forged.status = "Completed"
        with self.set_user(self.admin_w4):
            try:
                forged.process_payment(1, 30.0)
            except Exception:  # noqa: BLE001 - the Payment Entry step may refuse; only the persisted row matters
                pass
        state = self._plan_state_w4(plan.name)
        self.assertEqual(state.total_amount, 90.0)
        self.assertNotEqual(state.status, "Completed")

    # ----- combined-branch review ----------------------------------------

    def _owned_plan_w4(self, member):
        plan = frappe.get_doc(
            {
                "doctype": "Payment Plan",
                "member": member.name,
                "plan_type": "Equal Installments",
                "total_amount": 90.0,
                "installment_amount": 30.0,
                "number_of_installments": 3,
                "frequency": "Monthly",
                "start_date": today(),
                "status": "Active",
            }
        ).insert()
        self.track_doc("Payment Plan", plan.name)
        return plan

    def test_board_tier_owner_cannot_book_own_payment_via_run_doc_method(self):
        """process_payment carries the booking mark that skips both plan guards; a browser must not reach it."""
        import json

        from frappe.handler import run_doc_method

        user, member = self._board_member_linked_user("W4Book")
        plan = self._owned_plan_w4(member)
        from types import SimpleNamespace

        request = SimpleNamespace(  # Mock justified: Infrastructure (the security decorator reads it)
            method="POST",
            path="/api/method/run_doc_method",
            headers={},
            remote_addr="127.0.0.1",
            environ={},
            args={},
            form={},
            get_data=lambda *a, **k: b"{}",
            content_length=2,
        )
        previous_request = getattr(frappe.local, "request", None)
        previous_response = frappe.local.response
        frappe.local.request = request  # Mock justified: Infrastructure
        frappe.local.response = frappe._dict(docs=[])  # Mock justified: Infrastructure
        self.addCleanup(setattr, frappe.local, "request", previous_request)
        self.addCleanup(setattr, frappe.local, "response", previous_response)
        with self.set_user(user):
            self.assertTrue(frappe.has_permission("Payment Plan", "read", plan.name))  # control: read access
            with self.assertRaises(frappe.PermissionError):
                run_doc_method(
                    method="process_payment",
                    dt="Payment Plan",
                    dn=plan.name,
                    args=json.dumps({"installment_number": 1, "payment_amount": 30.0}),
                )
        frappe.clear_document_cache("Payment Plan", plan.name)
        statuses = frappe.get_all("Payment Plan Installment", {"parent": plan.name}, pluck="status")
        self.assertNotIn("Paid", statuses)
        self.assertEqual(self._plan_state_w4(plan.name).status, "Active")

    def test_member_cannot_replace_installment_rows(self):
        user, member = self._member_user_w4()
        name = self._request_plan_w4(user, member)
        self.track_doc("Payment Plan", name)
        with self.set_user(user):
            doc = frappe.get_doc("Payment Plan", name)
            replaced = doc.installments[1]
            doc.remove(replaced)
            doc.append(
                "installments",
                {"installment_number": 2, "due_date": add_days(today(), 3650), "amount": 0.01, "status": "Pending"},
            )
            with self.assertRaises(frappe.PermissionError):
                doc.save()
        amounts = frappe.get_all("Payment Plan Installment", {"parent": name}, pluck="amount")
        self.assertNotIn(0.01, [float(a) for a in amounts])
        self.assertEqual(len(amounts), 3)
