"""Server-side validation contexts: the helper itself, and the server paths that rely on them.

``status_transition_guard.server_context`` marks validation shortcuts for the server code that
legitimately needs them (termination, imports, system fee changes, automated batch processing,
dues-schedule maintenance, amendment apply). The first class pins the helper (restore on every
exit, nesting, subject scoping, closed name set, never readable from a document). The second
drives each legitimate server path through its real function and checks it still gets its
shortcut; where the caller is normally privileged the session is a user WITHOUT an admin role,
because an Administrator session would pass those checks with or without the context.

Stand-ins (stated, per the probe-shortcut rule): ``frappe.db.set_value`` puts an amendment into
Approved (the approval flow is not what is under test) and a membership into Expired.
"""

import json

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin
from verenigingen.utils import status_transition_guard as guard
from verenigingen.utils.constants import Roles
from verenigingen.utils.status_transition_guard import (
    AMENDMENT_FORCE_APPLY,
    ANY_DOCUMENT,
    AUTOMATED_BATCH_PROCESSING,
    DUES_SCHEDULE_SKIP_MEMBERSHIP_VALIDATION,
    MEMBER_CSV_IMPORT,
    MEMBER_SYSTEM_UPDATE,
    MEMBER_TERMINATION_FINAL_STATUS,
    SERVER_CONTEXT_NAMES,
    SUBJECT_REQUIRED_NAMES,
    in_server_context,
    server_context,
    server_context_value,
    status_flow,
)


class TestServerContextHelper(FrappeTestCase):
    def test_inactive_by_default_and_active_only_inside_the_block(self):
        self.assertFalse(in_server_context(AUTOMATED_BATCH_PROCESSING))
        with server_context(AUTOMATED_BATCH_PROCESSING):
            self.assertTrue(in_server_context(AUTOMATED_BATCH_PROCESSING))
            self.assertFalse(in_server_context(AMENDMENT_FORCE_APPLY), "control: another name stays off")
        self.assertFalse(in_server_context(AUTOMATED_BATCH_PROCESSING))

    def test_the_previous_state_is_restored_when_the_block_raises(self):
        with self.assertRaises(RuntimeError):
            with server_context(AUTOMATED_BATCH_PROCESSING):
                raise RuntimeError("boom")
        self.assertFalse(in_server_context(AUTOMATED_BATCH_PROCESSING))

    def test_nested_use_of_one_name_restores_the_outer_block(self):
        with server_context(AUTOMATED_BATCH_PROCESSING):
            with server_context(AUTOMATED_BATCH_PROCESSING):
                pass
            self.assertTrue(in_server_context(AUTOMATED_BATCH_PROCESSING), "inner exit must not end the outer")
        self.assertFalse(in_server_context(AUTOMATED_BATCH_PROCESSING))

    def test_nested_use_of_different_names_is_independent(self):
        with server_context(AUTOMATED_BATCH_PROCESSING):
            with server_context(AMENDMENT_FORCE_APPLY):
                self.assertTrue(in_server_context(AMENDMENT_FORCE_APPLY))
            self.assertFalse(in_server_context(AMENDMENT_FORCE_APPLY))
            self.assertTrue(in_server_context(AUTOMATED_BATCH_PROCESSING))

    def test_a_subject_limits_the_context_to_that_document_and_carries_a_value(self):
        with server_context(MEMBER_TERMINATION_FINAL_STATUS, subject="MEM-A", value="Banned"):
            self.assertEqual(server_context_value(MEMBER_TERMINATION_FINAL_STATUS, "MEM-A"), "Banned")
            self.assertIsNone(server_context_value(MEMBER_TERMINATION_FINAL_STATUS, "MEM-B"))
            self.assertIsNone(server_context_value(MEMBER_TERMINATION_FINAL_STATUS))
        self.assertIsNone(server_context_value(MEMBER_TERMINATION_FINAL_STATUS, "MEM-A"))

    def test_a_context_without_a_subject_covers_every_document(self):
        with server_context(AUTOMATED_BATCH_PROCESSING):
            self.assertTrue(in_server_context(AUTOMATED_BATCH_PROCESSING, "MEM-A"))

    def test_a_name_that_covers_one_document_refuses_to_be_entered_without_one(self):
        for name in SUBJECT_REQUIRED_NAMES:
            for missing in (None, ""):
                with self.subTest(name=name, subject=missing):
                    with self.assertRaises(ValueError):
                        with server_context(name, subject=missing):
                            self.fail("entered without a document name")
                    self.assertFalse(in_server_context(name, "DOC-A"), "the refused entry left nothing active")

    def test_any_document_is_the_explicit_way_to_cover_every_document(self):
        for name in SUBJECT_REQUIRED_NAMES:
            with server_context(name, subject=ANY_DOCUMENT):
                self.assertTrue(in_server_context(name, "DOC-A"), name)
                self.assertTrue(in_server_context(name, "DOC-B"), name)
            self.assertFalse(in_server_context(name, "DOC-A"), name)

    def test_a_name_that_may_be_global_is_still_enterable_without_a_subject(self):
        """CONTROL for the refusal above: it applies to the subject-required names only."""
        self.assertTrue(set(SERVER_CONTEXT_NAMES) - SUBJECT_REQUIRED_NAMES)
        for name in set(SERVER_CONTEXT_NAMES) - SUBJECT_REQUIRED_NAMES:
            with server_context(name):
                self.assertTrue(in_server_context(name, "DOC-A"), name)

    def test_an_unknown_name_is_refused_not_ignored(self):
        with self.assertRaises(ValueError):
            in_server_context("member_system_updat")
        with self.assertRaises(ValueError):
            with server_context("member_system_updat"):
                pass

    def test_nothing_on_a_document_activates_a_context(self):
        """A request can put attributes (and, on some routes, nothing in flags) on the document; neither
        the attribute, nor doc.flags carrying the context's own key, switches a context on."""
        doc = frappe.new_doc("Member")
        for name in SERVER_CONTEXT_NAMES:
            setattr(doc, name, True)
            setattr(doc, f"_{name}", True)
            doc.flags[name] = True
        doc.flags[guard._CONTEXT_KEY] = tuple((name, None, True) for name in SERVER_CONTEXT_NAMES)
        doc.flags[guard._FLAGS_KEY] = tuple(SERVER_CONTEXT_NAMES)
        for name in SERVER_CONTEXT_NAMES:
            self.assertFalse(in_server_context(name), name)


class TestNoDocumentStateOpensAGate(MemberOwnershipProbeMixin, EnhancedTestCase):
    """Reader-level: the check refuses a non-admin whatever the document carries."""

    def _carrying_everything(self, doc):
        for name in SERVER_CONTEXT_NAMES:
            setattr(doc, name, True)
            doc.flags[name] = True
        for old in (
            "_system_update",
            "_csv_import",
            "_skip_status_validation",
            "_termination_in_progress",
            "_ignore_permissions",
            "_skip_membership_validation",
            "_skip_minimum_validation",
            "_automated_processing",
            "_is_csv_import",
            "_force_apply",
        ):
            setattr(doc, old, True)
        doc.flags[guard._CONTEXT_KEY] = tuple((name, None, True) for name in SERVER_CONTEXT_NAMES)
        doc._termination_final_status = "Deceased"
        return doc

    def test_the_fee_permission_check_ignores_everything_a_document_carries(self):
        user, member = self._plain_member_linked_user("CtxHelperFee")
        doc = self._carrying_everything(frappe.get_doc("Member", member.name))
        doc.dues_rate = 3.5
        with self.set_user(user):
            with self.assertRaises(frappe.PermissionError):
                doc.save()

    def test_the_server_context_does_open_the_same_check(self):
        """CONTROL: the identical save goes through inside the real context (the check is not just broken)."""
        user, member = self._plain_member_linked_user("CtxHelperFeeOk")
        doc = frappe.get_doc("Member", member.name)
        doc.dues_rate = 3.5
        with self.set_user(user), server_context(MEMBER_SYSTEM_UPDATE, subject=ANY_DOCUMENT):
            doc.save()
        self.assertEqual(frappe.db.get_value("Member", member.name, "dues_rate"), 3.5)

    def test_the_dues_schedule_permission_check_ignores_everything_a_document_carries(self):
        from verenigingen.services.billing.dues_schedule_permission_service import (
            get_dues_schedule_permission_service,
        )

        user, member = self._plain_member_linked_user("CtxHelperSched")
        self.link_member_to_customer(member)
        self.create_test_membership(member_name=member.name)
        schedule = self._carrying_everything(self.get_active_schedule_for_member(member.name))
        schedule.status = "Paused"
        result = get_dues_schedule_permission_service().validate_permissions(schedule, user=user)
        self.assertFalse(result.allowed)

    def test_the_rate_boundary_check_ignores_everything_a_schedule_carries(self):
        from verenigingen.services.billing.dues_schedule_validation_service import (
            get_dues_schedule_validation_service,
        )
        from verenigingen.utils.exceptions import InvalidDuesRateError

        membership_type = self.create_test_membership_type("Ctx Rate Type", minimum_amount=30.0)
        schedule = frappe.new_doc("Membership Dues Schedule")
        schedule.membership_type = membership_type.name
        schedule.dues_rate = 5.0
        self._carrying_everything(schedule)
        with self.assertRaises(InvalidDuesRateError):
            get_dues_schedule_validation_service().validate_rate_boundaries(schedule)

    def test_the_membership_renewal_date_ignores_everything_a_membership_carries(self):
        member = self.create_test_member(first_name="CtxRenewalDoc")
        membership_type = self.create_test_membership_type()
        start = add_days(today(), -1100)
        membership = frappe.get_doc(
            {
                "doctype": "Membership",
                "member": member.name,
                "membership_type": membership_type.name,
                "start_date": start,
                "status": "Active",
            }
        )
        self._carrying_everything(membership).set_renewal_date()
        self.assertLess(getdate(membership.renewal_date), getdate(today()))

    def test_the_batch_validation_ignores_everything_a_batch_carries(self):
        batch = self._carrying_everything(frappe.new_doc("Direct Debit Batch"))
        batch.append("invoices", {"invoice": "ACC-SINV-CTX", "status": "Pending"})
        with self.assertRaises(frappe.ValidationError):
            batch.validate_sequence_types()


class TestServerPathsKeepTheirShortcuts(MemberOwnershipProbeMixin, EnhancedTestCase):
    def _ctxp_member_with_membership(self, label, with_login=False):
        if with_login:
            user, member = self._plain_member_linked_user(label)
        else:
            user, member = None, self.create_test_member(first_name=label)
        self.link_member_to_customer(member)
        self.create_test_membership(member_name=member.name)
        member.reload()
        return user, member

    # ---- imports --------------------------------------------------------------------------

    def test_the_member_importer_does_not_default_the_application_status_of_an_imported_member(self):
        """A CSV/MijnRood member is backend-created, not application-created: the importer's save runs in
        the member_csv_import context, which skips the application-status default (an existing member
        without one is otherwise defaulted to Approved)."""
        from verenigingen.services.csv_import.member_import_service import get_member_import_service

        member = self.create_test_member(first_name="CtxImportStatus")
        frappe.db.set_value("Member", member.name, "application_status", "")  # stand-in: a legacy row without one
        row = {"member_id": member.name, "email": member.email, "membership_type": "lid", "row_number": 1}
        status, name = get_member_import_service().create_or_update_member(row, "CTX-IMPORT-STATUS", False)
        self.assertEqual((status, name), ("updated", member.name))
        self.assertFalse(frappe.db.get_value("Member", member.name, "application_status"))

    def test_control_a_plain_save_defaults_the_application_status_of_that_member(self):
        """CONTROL: the same legacy row IS defaulted outside the import context (the skip is real)."""
        member = self.create_test_member(first_name="CtxPlainStatus")
        frappe.db.set_value("Member", member.name, "application_status", "")
        doc = frappe.get_doc("Member", member.name)
        doc.save()
        self.assertEqual(frappe.db.get_value("Member", member.name, "application_status"), "Approved")

    def test_the_importer_save_enters_only_the_import_context_and_only_for_its_member(self):
        """The fee readers honour member_csv_import on its own and a CSV import never changes
        ``dues_rate``, so the importer enters no second (system-update) context; an update names its member."""
        from verenigingen.services.csv_import.member_import_service import _import_save_contexts

        with _import_save_contexts("MEMBER-A"):
            self.assertTrue(in_server_context(MEMBER_CSV_IMPORT, "MEMBER-A"))
            self.assertFalse(in_server_context(MEMBER_CSV_IMPORT, "MEMBER-B"))
            self.assertFalse(in_server_context(MEMBER_SYSTEM_UPDATE, "MEMBER-A"))
        self.assertFalse(in_server_context(MEMBER_CSV_IMPORT, "MEMBER-A"))

    def _import_row_with_custom_fee_and_old_start(self, member, membership_type):
        return {
            "member_id": member.name,
            "membership_type": membership_type.name,
            "dues_rate": 31.0,
            "member_since": add_days(today(), -1100),
            "payment_period": "Jaarlijks",  # as the type: an amount for another period is refused (#4908)
        }

    def _assert_imported_membership_is_current(self, member_name):
        membership = frappe.db.get_value(
            "Membership", {"member": member_name}, ["name", "status", "renewal_date", "docstatus"], as_dict=True
        )
        self.assertIsNotNone(membership, "the import created a membership")
        self.assertEqual(membership.docstatus, 1)
        self.assertEqual(membership.status, "Active")
        self.assertGreaterEqual(getdate(membership.renewal_date), getdate(today()))
        rate = frappe.db.get_value(
            "Membership Dues Schedule", {"member": member_name, "is_template": 0, "status": "Active"}, "dues_rate"
        )
        self.assertEqual(rate, 31.0, "the custom fee became the schedule rate")

    def test_csv_import_keeps_a_backdated_membership_current_with_a_custom_fee(self):
        from verenigingen.services.csv_import.membership_import_service import get_membership_import_service

        member = self.create_test_member(first_name="CtxCsvBackdated")
        membership_type = self.create_test_membership_type("Ctx Csv Type", minimum_amount=24)
        row = self._import_row_with_custom_fee_and_old_start(member, membership_type)
        get_membership_import_service().create_membership_from_csv(frappe.get_doc("Member", member.name), row)
        self._assert_imported_membership_is_current(member.name)

    def test_mijnrood_import_keeps_a_backdated_membership_current_with_a_custom_fee(self):
        from verenigingen.verenigingen.doctype.mijnrood_csv_import.mijnrood_csv_import import (
            MijnroodCSVImport,
        )

        member = self.create_test_member(first_name="CtxMijnroodBackdated")
        membership_type = self.create_test_membership_type("Ctx Mijnrood Type", minimum_amount=24)
        row = self._import_row_with_custom_fee_and_old_start(member, membership_type)
        doc = frappe.get_doc({"doctype": "Mijnrood CSV Import", "encoding": "utf-8", "import_date": today()})
        self.assertIsInstance(doc, MijnroodCSVImport)
        failed = doc._create_related_records_via_services(member.name, row)
        self.assertNotIn("membership", failed)
        self._assert_imported_membership_is_current(member.name)

    def test_mijnrood_sync_keeps_a_backdated_membership_current_with_a_custom_fee(self):
        from verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator import (
            get_related_records_orchestrator,
        )

        orchestrator = get_related_records_orchestrator()
        orchestrator.discard_pending_alerts()
        member = self.create_test_member(first_name="CtxSyncBackdated")
        membership_type = self.create_test_membership_type("Ctx Sync Type", minimum_amount=24)
        row = self._import_row_with_custom_fee_and_old_start(member, membership_type)
        outcome = orchestrator._ensure_membership_and_dues(member.name, row)
        self.assertIn("created", outcome or "", "the sync step did not create the membership")
        self._assert_imported_membership_is_current(member.name)

    def test_approval_creates_a_backdated_membership_that_is_current(self):
        from verenigingen.services.member.approval.membership_creation_service import (
            get_membership_creation_service,
        )

        member = self.create_test_member(first_name="CtxApprovalBackdated")
        membership_type = self.create_test_membership_type("Ctx Approval Type", minimum_amount=24)
        membership = get_membership_creation_service()._create_new_membership(
            frappe.get_doc("Member", member.name), membership_type, add_days(today(), -1100), True
        )
        self.assertEqual(membership.status, "Active")
        self.assertGreaterEqual(getdate(membership.renewal_date), getdate(today()))

    def test_control_without_the_import_context_a_backdated_membership_lapses(self):
        from verenigingen.services.member.approval.membership_creation_service import (
            get_membership_creation_service,
        )

        member = self.create_test_member(first_name="CtxNotImport")
        membership_type = self.create_test_membership_type("Ctx Plain Type", minimum_amount=24)
        membership = get_membership_creation_service()._create_new_membership(
            frappe.get_doc("Member", member.name), membership_type, add_days(today(), -1100), False
        )
        self.assertLess(getdate(membership.renewal_date), getdate(today()))

    # ---- amendments -----------------------------------------------------------------------

    def _create_approved_fee_amendment(self, member, effective_date):
        membership = frappe.db.get_value("Membership", {"member": member.name, "docstatus": 1}, "name")
        amendment = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "membership": membership,
                "member": member.name,
                "amendment_type": "Fee Change",
                "requested_amount": 141.0,
                "reason": "ctx server path",
                "effective_date": add_days(today(), 30),
                "status": "Draft",
            }
        ).insert(ignore_permissions=True)
        self.track_doc("Contribution Amendment Request", amendment.name)
        amendment.db_set("status", "Approved")  # stand-in for the approval flow
        amendment.db_set("effective_date", effective_date)
        amendment.reload()
        return amendment

    def test_applying_an_amendment_changes_the_fee_and_records_history(self):
        """The fee write of the amendment flow runs in the member_system_update context and leaves its
        history row. (The service is called as the scheduler does: an Administrator session passes the
        fee-permission check either way; the check itself is pinned in
        TestNoDocumentStateOpensAGate.test_the_server_context_does_open_the_same_check.)"""
        from verenigingen.services.approval import ContributionAmendmentApprovalService

        _user, member = self._ctxp_member_with_membership("CtxAmendOwn")
        amendment = self._create_approved_fee_amendment(member, today())
        service = ContributionAmendmentApprovalService(
            frappe.get_doc("Contribution Amendment Request", amendment.name)
        )
        result = service.apply_amendment()
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(frappe.db.get_value("Member", member.name, "dues_rate"), 141.0)
        history = frappe.get_all(
            "Member Fee Change History",
            filters={"parent": member.name},
            fields=["new_dues_rate", "amendment_request"],
        )
        self.assertIn(141.0, [row.new_dues_rate for row in history], "the fee change recorded its history row")

    def test_a_board_member_applying_their_own_fee_amendment_gets_the_fee_write_through_when_the_mirror_is_stale(
        self,
    ):
        """The amendment flow saves the member inside the member_system_update context. The schedule save
        normally mirrors the new rate onto ``Member.dues_rate`` first, so the member save then changes
        nothing; when that mirror write fails (it is logged and swallowed) the member save carries the
        change itself, and a chapter board member (writes their own record, holds no admin role) gets
        through only because of the context. The mirror write is failed at the driver (1205), nothing is
        mocked. (The flow's own last step, saving the request as that user, is outside what is under test
        here, but a refusal there undoes the member write as well (#4855). So the request is shared with
        that user.)"""
        from verenigingen.tests.fixtures.driver_lock_fault import driver_fault

        self.expectErrorLog("Member Dues Rate Update")
        user, member = self._board_member_linked_user("CtxAmendSelf")  # may write own record, holds no admin role
        self.link_member_to_customer(member)
        self.create_test_membership(member_name=member.name)
        member.reload()
        amendment = self._create_approved_fee_amendment(member, today())
        amendment.db_set("owner", user)  # stand-in: the member filed it themselves
        frappe.share.add(amendment.doctype, amendment.name, user, write=1)
        self.assertNotEqual(frappe.db.get_value("Member", member.name, "dues_rate"), 141.0)
        doc = frappe.get_doc("Contribution Amendment Request", amendment.name)
        with self.set_user(user), driver_fault(1205, frames={"update_member_dues_rate"}, write_only=True) as fired:
            self.assertFalse(set(frappe.get_roles()) & Roles.ADMIN_ROLES)
            doc.apply_amendment()
        self.assertTrue(fired, "the mirror write was never failed, so the member save carried no change")
        self.assertEqual(frappe.db.get_value(amendment.doctype, amendment.name, "status"), "Applied")
        self.assertEqual(frappe.db.get_value("Member", member.name, "dues_rate"), 141.0)

    def test_the_amendment_service_applies_a_future_dated_amendment_only_when_forced(self):
        from verenigingen.services.approval import ContributionAmendmentApprovalService

        _user, member = self._ctxp_member_with_membership("CtxForce")
        amendment = self._create_approved_fee_amendment(member, add_days(today(), 20))
        service = ContributionAmendmentApprovalService(frappe.get_doc("Contribution Amendment Request", amendment.name))
        self.assertEqual(service.apply_amendment()["status"], "warning")
        with server_context(AMENDMENT_FORCE_APPLY):
            self.assertEqual(service.apply_amendment()["status"], "success")

    # ---- termination ----------------------------------------------------------------------

    def test_termination_sets_the_final_status_for_every_status_it_ends_on(self):
        """The real status write, as a staff user (not exempt from the transition guard)."""
        from verenigingen.services.termination.termination_integration import update_member_status_safe

        staff = self._staff_user("CtxTermStaff", role="Verenigingen Staff")
        expected = {"Voluntary": "Quit", "Deceased": "Deceased", "Expulsion": "Banned"}
        for termination_type, status in expected.items():
            with self.subTest(termination_type=termination_type):
                member = self.create_test_member(first_name=f"CtxTerm{termination_type}")
                with self.set_user(staff):
                    self.assertTrue(update_member_status_safe(member.name, termination_type, today()))
                self.assertEqual(frappe.db.get_value("Member", member.name, "status"), status)
                self.assertEqual(
                    str(frappe.db.get_value("Member", member.name, "member_end_date")), str(getdate(today()))
                )

    def test_the_termination_status_write_pins_the_final_status_while_it_saves(self):
        """update_member_status_safe saves the member inside the final-status context for that member
        (observed with a pass-through spy on the save, not replaced)."""
        from unittest.mock import patch

        from verenigingen.services.termination import termination_integration as integration

        seen = []
        real = integration.secure_document_operation

        def spy(*args, **kwargs):
            seen.append(server_context_value(MEMBER_TERMINATION_FINAL_STATUS, kwargs["doc"].name))
            return real(*args, **kwargs)

        member = self.create_test_member(first_name="CtxPinSeen")
        # Mock justified: pass-through observer of the save inside the flow (wraps the real function)
        with patch.object(integration, "secure_document_operation", side_effect=spy):
            self.assertTrue(integration.update_member_status_safe(member.name, "Deceased", today()))
        self.assertEqual(seen, ["Deceased"])

    def test_the_final_status_rewrite_is_judged_by_the_transition_guard(self):
        """The termination hook rewrites the status after validate; the guard sees that final value too:
        outside the termination flow a non-admin save that gets a status pinned is refused, inside it the
        pinned status is saved."""
        user, member = self._plain_member_linked_user("CtxPinGuard")
        with self.set_user(user):
            doc = frappe.get_doc("Member", member.name)
            with server_context(MEMBER_TERMINATION_FINAL_STATUS, subject=member.name, value="Banned"):
                with self.assertRaises(frappe.PermissionError):
                    doc.save()
            self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Active")
            doc = frappe.get_doc("Member", member.name)
            with status_flow("member_termination"), server_context(
                MEMBER_TERMINATION_FINAL_STATUS, subject=member.name, value="Banned"
            ):
                doc.save()
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Banned")

    # ---- dues schedules -------------------------------------------------------------------

    def test_the_repository_rate_update_with_ignore_permissions_works_for_a_basic_board_seat_session(self):
        """System maintenance runs the rate update with ignore_permissions in whatever session called it.
        A Basic board seat may not edit a chapter member's schedule: the update goes through only with
        the opt-in, whose server context the dues-schedule permission service honours."""
        from verenigingen.repositories.dues_schedule_repository import DuesScheduleRepository

        chapter = self.create_test_chapter()
        seat = self.create_test_board_member(chapter.name, permissions_level="Basic", first_name="CtxRepoSeat")
        _user, member = self._ctxp_member_with_membership("CtxRepoRate")
        frappe.get_doc("Chapter", chapter.name).add_member(member.name)
        schedule = self.get_active_schedule_for_member(member.name).name
        with self.set_user(seat.user):
            with self.assertRaises(frappe.ValidationError):
                frappe.get_doc("Membership Dues Schedule", schedule).save()
            refused = DuesScheduleRepository().update_schedule_rate(schedule, 177.0, "ctx", ignore_permissions=False)
            self.assertFalse(refused.success, "control: without the opt-in the seat is refused")
            allowed = DuesScheduleRepository().update_schedule_rate(schedule, 177.0, "ctx", ignore_permissions=True)
        self.assertTrue(allowed.success, allowed.message)
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule, "dues_rate"), 177.0)

    def test_the_skip_membership_validation_context_lets_a_lapsed_member_schedule_through(self):
        _user, member = self._ctxp_member_with_membership("CtxLapsedSched")
        schedule = self.get_active_schedule_for_member(member.name)
        frappe.db.set_value("Membership", {"member": member.name}, "status", "Expired")  # stand-in for the lapse flow
        with self.assertRaises(frappe.ValidationError):
            schedule.validate_member_membership()
        with server_context(DUES_SCHEDULE_SKIP_MEMBERSHIP_VALIDATION, subject=ANY_DOCUMENT):
            schedule.validate_member_membership()  # must not raise

    def test_pausing_and_cancelling_a_schedule_work_for_a_lapsed_member(self):
        from verenigingen.services.billing.dues_schedule_lifecycle_service import (
            get_dues_schedule_lifecycle_service,
        )

        _user, member = self._ctxp_member_with_membership("CtxLifecycle")
        schedule = self.get_active_schedule_for_member(member.name)
        frappe.db.set_value("Membership", {"member": member.name}, "status", "Expired")
        service = get_dues_schedule_lifecycle_service()
        service.pause_schedule(schedule, "ctx pause")
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule.name, "status"), "Paused")
        schedule.reload()
        service.cancel_schedule(schedule, "ctx cancel")
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule.name, "status"), "Cancelled")

    # ---- batches --------------------------------------------------------------------------

    def test_the_batch_validation_records_a_critical_error_only_in_the_automated_context(self):
        batch = frappe.new_doc("Direct Debit Batch")
        batch.append("invoices", {"invoice": "ACC-SINV-CTX", "status": "Pending"})
        with self.assertRaises(frappe.ValidationError):
            batch.validate_sequence_types()
        with server_context(AUTOMATED_BATCH_PROCESSING):
            batch.validate_sequence_types()
        self.assertEqual(batch.validation_status, "Critical Errors")
        self.assertTrue(json.loads(batch.validation_errors))

