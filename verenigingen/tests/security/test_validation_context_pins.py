"""Server-side validation contexts that are entered around a real save, each pinned through its flow.

A context that nothing observes can be deleted without any test noticing. Each test below drives the
production function that enters the context and asserts on the stored outcome the context decides;
where the outcome is a recorded error instead of a raised one, the control is the same failure on a
save made outside the flow.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin
from verenigingen.tests.payment import test_sepa_mandate_service as _sepa_service_tests
from verenigingen.tests.support.batcher_commit_release import ReleasesWhatTheBatcherCommitted
from verenigingen.tests.support.sepa_test_company import ensure_sepa_payment_terms_template, get_eur_test_company
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.status_transition_guard import MEMBER_CSV_IMPORT, MEMBER_SYSTEM_UPDATE


def _pins_fail_every_usage_lookup_while_a_batch_validates():
    """A driver-level failure (below ``frappe.db.sql``, no business logic replaced) of every SEPA Mandate
    Usage statement issued while a batch validates its sequence types; the batch validation records it as a
    critical sequence-type error. Yields the failures it caused, so a test can insist the fault fired."""
    return driver_fault(
        1054, frames={"validate_sequence_types"}, match="tabSEPA Mandate Usage", persistent=True
    )


class TestAutomatedCollectionRunRecordsInsteadOfRaising(ReleasesWhatTheBatcherCommitted, VereningingenTestCase):
    """``SEPABatchProcessor.create_dues_collection_batch`` saves its batch as an automated run: a critical
    sequence-type error is stored on the batch for review instead of aborting the whole monthly run."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        get_eur_test_company()

    def setUp(self):
        super().setUp()
        ensure_sepa_payment_terms_template()

    def _collectible_invoice(self):
        builder = _sepa_service_tests.TestGetSepaInvoicesWithMandatesCurrencyFilter._make_collectible_invoice
        invoice = builder(self, currency="EUR")
        # stand-in: the fixture's schedule carries no membership link, which the batch row needs
        member, schedule = frappe.db.get_value(
            "Sales Invoice", invoice.name, ["member", "membership_dues_schedule_display"]
        )
        membership = frappe.db.get_value("Membership", {"member": member, "docstatus": 1}, "name")
        self.assertTrue(membership, "setup: the fixture member holds a submitted membership")
        frappe.db.set_value("Membership Dues Schedule", schedule, "membership", membership)
        return invoice

    def test_a_critical_sequence_error_is_recorded_on_the_batch_of_the_collection_run(self):
        from verenigingen.verenigingen_payments.services.sepa_batch_processor import SEPABatchProcessor

        invoice = self._collectible_invoice()
        with _pins_fail_every_usage_lookup_while_a_batch_validates() as fired:
            batch = SEPABatchProcessor().create_dues_collection_batch(
                collection_date=today(), verify_invoicing=False
            )
        self.assertTrue(fired, "the injected lookup failure fired while the batch validated")
        self.assertIsNotNone(batch, "the run produced a batch")
        batch.reload()
        self.assertIn(invoice.name, [row.invoice for row in batch.invoices])
        self.assertEqual(batch.validation_status, "Critical Errors")
        self.assertIn(invoice.name, batch.validation_errors)

    def test_control_the_same_failure_is_refused_on_a_save_outside_the_run(self):
        """CONTROL: the injected failure is a real critical error; only the automated run records it."""
        from verenigingen.verenigingen_payments.services.sepa_batch_processor import SEPABatchProcessor

        self._collectible_invoice()
        processor = SEPABatchProcessor()
        invoices = processor.get_existing_unpaid_sepa_invoices(today())
        self.assertTrue(invoices, "setup: the seeded invoice is collectible")
        batch = processor.create_batch_from_invoices(invoices, today())
        processor.add_invoices_to_batch_optimized(batch, invoices)
        self.assertTrue(batch.invoices, "setup: the batch carries rows")
        batch.calculate_totals()
        with _pins_fail_every_usage_lookup_while_a_batch_validates() as fired:
            with self.assertRaises(frappe.ValidationError):
                batch.save()
        self.assertTrue(fired, "the injected lookup failure fired while the batch validated")


class TestImporterInsertNeedsNoImportContext(EnhancedTestCase):
    """A member the importer inserts gets the same application status as a member inserted any other way
    (the field's own default), and the importer sets no ``dues_rate`` on it, so the insert is not
    entered into the import context."""

    def _new_member_fields(self, label):
        return {
            "first_name": label,
            "last_name": "Importer",
            "email": f"pins.{frappe.generate_hash(length=8)}@example.com",
        }

    def test_an_imported_member_and_a_directly_inserted_member_get_the_same_application_status(self):
        from verenigingen.services.csv_import.member_import_service import get_member_import_service

        row = {**self._new_member_fields("PinsImported"), "membership_type": "lid", "row_number": 1}
        status, imported = get_member_import_service().create_or_update_member(row, "PINS-INSERT", False)
        self.assertEqual(status, "created", (status, imported))
        self.track_doc("Member", imported)
        direct = frappe.get_doc({"doctype": "Member", **self._new_member_fields("PinsDirect")}).insert()
        self.track_doc("Member", direct.name)
        self.assertEqual(frappe.db.get_value("Member", direct.name, "application_status"), "Pending")
        self.assertEqual(
            frappe.db.get_value("Member", imported, "application_status"),
            frappe.db.get_value("Member", direct.name, "application_status"),
        )
        self.assertFalse(frappe.db.get_value("Member", imported, "dues_rate"))


class TestMembershipImportPlanUpdateChangesNoFeeField(EnhancedTestCase):
    """``create_membership_from_csv`` saves the (reloaded) member once more to point it at the new
    membership. No fee field differs from the stored row at that save, so the fee permission check has
    nothing to judge and the save needs no server context."""

    def test_every_member_save_of_the_import_outside_a_context_carries_the_stored_dues_rate(self):
        from verenigingen.services.csv_import.membership_import_service import get_membership_import_service
        from verenigingen.utils import status_transition_guard as guard
        from verenigingen.verenigingen.doctype.member.member import Member

        member = self.create_test_member(first_name="PinsMsImport")
        membership_type = self.create_test_membership_type("Pins Ms Type", minimum_amount=24)
        row = {
            "member_id": member.name,
            "membership_type": membership_type.name,
            "dues_rate": 31.0,
            "member_since": add_days(today(), -1100),
            "payment_period": "Jaarlijks",  # as the type: an amount for another period is refused (#4908)
        }
        outside_a_context = []
        real_validate = Member.validate

        def _recording_validate(doc, *args, **kwargs):
            if doc.name == member.name and not any(
                name in (MEMBER_SYSTEM_UPDATE, MEMBER_CSV_IMPORT)
                for name, _subject, _value in (frappe.flags.get(guard._CONTEXT_KEY) or ())
            ):
                outside_a_context.append((doc.dues_rate, frappe.db.get_value("Member", member.name, "dues_rate")))
            return real_validate(doc, *args, **kwargs)

        with patch.object(Member, "validate", _recording_validate):
            membership = get_membership_import_service().create_membership_from_csv(
                frappe.get_doc("Member", member.name), row
            )
        self.assertTrue(membership, "the import created the membership")
        self.assertEqual(frappe.db.get_value("Member", member.name, "current_membership_plan"), membership)
        self.assertTrue(outside_a_context, "control: the plan-update save runs outside a context")
        self.assertTrue(all(doc_rate == stored for doc_rate, stored in outside_a_context), outside_a_context)


class TestPaymentPlanActivationPausesTheScheduleWithoutTheMinimumCheck(MemberOwnershipProbeMixin, EnhancedTestCase):
    """Activating a payment plan changes only the schedule's status. The template-minimum check is not
    judged on that save, so a schedule whose template is configured below the membership type's minimum
    can still be paused for the plan."""

    def _plan_for(self, member, schedule):
        plan = frappe.new_doc("Payment Plan")
        plan.member = member.name
        plan.membership_dues_schedule = schedule.name
        plan.plan_type = "Equal Installments"
        plan.total_amount = schedule.dues_rate * 3
        plan.number_of_installments = 3
        plan.frequency = "Monthly"
        plan.start_date = today()
        plan.status = "Pending Approval"
        plan.approval_required = 1
        plan.reason = "Financial hardship"
        plan.save()
        self.track_doc("Payment Plan", plan.name)
        return plan

    def _schedule_with_a_template_below_the_type_minimum(self):
        member = self.create_test_member(first_name="PinsPlan")
        self.link_member_to_customer(member)
        membership_type = self.create_test_membership_type("Pins Plan Type", minimum_amount=24)
        self.create_test_membership(member_name=member.name, membership_type=membership_type.name)
        schedule = self.get_active_schedule_for_member(member.name)
        template = frappe.db.get_value("Membership Type", membership_type.name, "dues_schedule_template")
        # stand-in: a template misconfigured below the type's minimum, written directly
        frappe.db.set_value(
            "Membership Dues Schedule", template, {"minimum_amount": 5, "dues_rate": 10, "suggested_amount": 10}
        )
        return member, frappe.get_doc("Membership Dues Schedule", schedule.name)

    def test_approving_the_plan_pauses_a_schedule_whose_template_is_below_the_type_minimum(self):
        from verenigingen.verenigingen_payments.doctype.payment_plan.payment_plan import approve_payment_plan

        member, schedule = self._schedule_with_a_template_below_the_type_minimum()
        plan = self._plan_for(member, schedule)
        self.assertTrue(approve_payment_plan(plan.name))
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule.name, "status"), "Payment Plan Active")
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule.name, "payment_plan"), plan.name)

    def test_control_a_save_of_that_schedule_outside_the_activation_is_refused_by_the_template_check(self):
        """CONTROL: the misconfigured template is a real refusal for any other save of the schedule."""
        _member, schedule = self._schedule_with_a_template_below_the_type_minimum()
        schedule.notes = "touched"
        with self.assertRaises(frappe.ValidationError):
            schedule.save()

    def test_a_chapter_board_seat_cannot_activate_the_plan_and_the_schedule_stays_as_it_was(self):
        from verenigingen.verenigingen_payments.doctype.payment_plan.payment_plan import approve_payment_plan

        member, schedule = self._schedule_with_a_template_below_the_type_minimum()
        plan = self._plan_for(member, schedule)
        seat, _seat_member = self._board_member_linked_user("PinsPlanSeat")
        self.expectErrorLog("Error approving payment plan")
        with self.set_user(seat):
            with self.assertRaises(frappe.ValidationError):
                approve_payment_plan(plan.name)
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule.name, "status"), "Active")
        self.assertEqual(frappe.db.get_value("Payment Plan", plan.name, "status"), "Pending Approval")
