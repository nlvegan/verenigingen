"""#1748 batch 1: hot sites that loaded a whole Member to read one or two columns.

A full ``frappe.get_doc("Member", x)`` costs one select per child table on top of the Member
row. Each test drives the REAL function and counts the queries that read ``tabMember`` or one
of its child tables (``_member_table_reads``): one row read after the fix, about ten before.
The count is scoped to Member tables because several of these functions also read other
doctypes; a whole-call ``assertQueryCount`` would pin unrelated queries.

Each site also pins its behaviour: same return value, and the same error for a missing Member
(``get_doc`` raised ``DoesNotExistError``; ``get_value`` alone would return ``None``).

Stand-ins (stated, per the probe-shortcut rule): ``SimpleNamespace`` for the schedule/doc the
function takes as input and reads one attribute of; ``frappe.db.set_value`` to give a member a
``user`` / Mollie ids / no customer, instead of the flows that set them.
"""

import re
from types import SimpleNamespace
from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_mollie_orchestrator_coverage_b2 import OrchestratorBase
from verenigingen.tests.payment.test_mollie_subscription_service_coverage import _FakeMollieClient

MISSING = "MEM-DOES-NOT-EXIST-1748"


def _member_table_reads(test, fn):
    """Run ``fn`` and return the number of queries reading Member or a Member child table."""
    meta = frappe.get_meta("Member")
    tables = ["tabMember"] + [f"tab{df.options}" for df in meta.get_table_fields()]
    pattern = re.compile(r"^\s*select\b.*?\bfrom\s+`(?:%s)`" % "|".join(map(re.escape, tables)), re.I | re.S)
    seen = []
    real_sql = frappe.db.__class__.sql

    def _sql(db, *args, **kwargs):
        out = real_sql(db, *args, **kwargs)
        seen.append(str(db.last_query))
        return out

    with patch.object(frappe.db.__class__, "sql", _sql):
        fn()
    test._member_queries = [q for q in seen if pattern.search(q)]
    return len(test._member_queries)


class _CountsMemberReads:
    def assertMemberReadsAtMost(self, fn, limit):
        fn()  # warm per-process metadata so the count is the lookup alone
        reads = _member_table_reads(self, fn)
        self.assertLessEqual(reads, limit, msg="Member reads:\n" + "\n".join(self._member_queries))


class TestDuplicateInvoiceDetector1748(_CountsMemberReads, EnhancedTestCase):
    def _detector(self, member):
        from verenigingen.services.billing.duplicate_invoice_detector import DuplicateInvoiceDetector

        return DuplicateInvoiceDetector(SimpleNamespace(member=member, billing_frequency="Monthly"))

    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="Dup1748")
        customer = frappe.get_doc(
            {
                "doctype": "Customer",
                "customer_name": f"Dup1748 {frappe.generate_hash(length=6)}",
                "customer_type": "Individual",
                "customer_group": "Individual",
            }
        ).insert(ignore_permissions=True)
        self.track_doc("Customer", customer.name)
        self.customer = customer.name
        frappe.db.set_value("Member", self.member.name, "customer", self.customer)

    def test_get_customer_value_missing_and_cost(self):
        det = self._detector(self.member.name)
        self.assertEqual(det._get_customer(), self.customer)
        with self.assertRaises(frappe.DoesNotExistError):
            self._detector(MISSING)._get_customer()
        self.assertMemberReadsAtMost(det._get_customer, 1)

    def test_validate_preconditions_value_missing_and_cost(self):
        det = self._detector(self.member.name)
        self.assertIsNone(det._validate_preconditions())
        frappe.db.set_value("Member", self.member.name, "customer", None)
        refusal = det._validate_preconditions()
        self.assertTrue(refusal.can_generate)
        self.assertIn("No customer", refusal.reason)
        with self.assertRaises(frappe.DoesNotExistError):
            self._detector(MISSING)._validate_preconditions()
        self.assertMemberReadsAtMost(det._validate_preconditions, 1)


class TestPerformanceCacheHook1748(_CountsMemberReads, EnhancedTestCase):
    def test_on_chapter_member_update(self):
        from verenigingen.utils import performance_cache as pc

        member = self.create_test_member(first_name="Perf1748")
        # Stand-in: set `user` directly instead of running account creation.
        frappe.db.set_value("Member", member.name, "user", "Administrator")
        doc = SimpleNamespace(member=member.name)
        # The module cache is disabled on test sites, so observe the invalidation calls it receives.
        dropped = []
        real_cache = pc._cache
        pc._cache = SimpleNamespace(invalidate=lambda category, identifier=None: dropped.append((category, identifier)))
        self.addCleanup(setattr, pc, "_cache", real_cache)
        pc.on_chapter_member_update(doc, "on_update")
        self.assertIn(("chapter_access", "Administrator"), dropped)
        # A missing member is swallowed by the hook, as before.
        del dropped[:]
        pc.on_chapter_member_update(SimpleNamespace(member=MISSING), "on_update")
        self.assertEqual(dropped, [])
        self.assertMemberReadsAtMost(lambda: pc.on_chapter_member_update(doc, "on_update"), 1)


class TestSubscriptionServiceList1748(_CountsMemberReads, EnhancedTestCase):
    def test_list_member_subscriptions(self):
        from verenigingen.verenigingen_payments.mollie.services.subscription_service import (
            SubscriptionService,
        )

        member = self.create_test_member(first_name="Sub1748")
        frappe.db.set_value(
            "Member",
            member.name,
            {"mollie_customer_id": "cst_1748", "mollie_subscription_id": "sub_1748"},
            update_modified=False,
        )
        sub = SimpleNamespace(
            id="sub_1748", status="active", amount={"value": "5.00", "currency": "EUR"}, next_payment_date=None
        )
        service = SubscriptionService(client=_FakeMollieClient(subscription=sub))
        self.assertEqual(service.list_member_subscriptions(member.name)[0]["id"], "sub_1748")
        with self.assertRaises(frappe.DoesNotExistError):
            service.list_member_subscriptions(MISSING)
        self.assertMemberReadsAtMost(lambda: service.list_member_subscriptions(member.name), 1)


class TestDuesScheduleManagerHistory1748(_CountsMemberReads, EnhancedTestCase):
    def test_get_membership_payment_history(self):
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
        from frappe.utils import today

        from verenigingen.verenigingen.doctype.membership.dues_schedule_manager import (
            get_membership_payment_history,
        )

        mtype = self.create_test_membership_type(
            membership_type_name="DSM1748 Type", amount=50.0, contribution_mode="Fixed Amount"
        )
        member, _schedule = self.create_test_member_with_schedule(
            first_name="Dsm1748", last_name="Member", membership_type_name=mtype.name, start_date=today()
        )
        membership = frappe.get_doc(
            "Membership", frappe.db.get_value("Membership", {"member": member.name, "status": "Active"}, "name")
        )
        invoice = self.create_test_sales_invoice(member.customer, grand_total=50.0)
        pe = get_payment_entry("Sales Invoice", invoice.name)
        pe.reference_no = f"REF-{frappe.generate_hash(length=6)}"
        pe.reference_date = today()
        pe.insert()
        pe.submit()

        history = get_membership_payment_history(membership)
        self.assertEqual([h["invoice"] for h in history], [invoice.name])
        with self.assertRaises(frappe.DoesNotExistError):
            get_membership_payment_history(SimpleNamespace(name=membership.name, member=MISSING, start_date=today()))
        # 3 = this site's one-column read + two single-column reads the function makes elsewhere
        # (`current_dues_schedule`, a second `customer`); the full load added 1 + 9 child tables.
        self.assertMemberReadsAtMost(lambda: get_membership_payment_history(membership), 3)


class TestOrchestratorCreateInvoiceIfSafe1748(_CountsMemberReads, OrchestratorBase):
    def test_member_without_customer_and_missing(self):
        from frappe.utils import today

        from verenigingen.verenigingen_payments.services.mollie_payment_orchestrator import (
            MolliePaymentOrchestrator,
            PaymentProcessingResult,
        )

        orch = MolliePaymentOrchestrator()
        member = self.sepa.create_test_member(first_name="Orch1748")
        frappe.db.set_value("Member", member.name, "customer", None)

        def call():
            result = PaymentProcessingResult(payment_id=self.pid)
            return orch._create_invoice_if_safe(member.name, today(), 10.0, result), result

        invoice, result = call()
        self.assertIsNone(invoice)
        self.assertTrue(any("no customer" in a.lower() for a in result.actions_taken), result.actions_taken)
        with self.assertRaises(frappe.DoesNotExistError):
            orch._create_invoice_if_safe(MISSING, today(), 10.0, PaymentProcessingResult(payment_id=self.pid))
        # 3 = this site's read + the single-column reads `calculate_coverage_for_payment_date`
        # makes (`current_dues_schedule`, `customer`); the full load added 1 + 9 child tables.
        self.assertMemberReadsAtMost(call, 3)


class TestChapterSubscribersBoardHooks1748(_CountsMemberReads, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="Board1748")
        self.volunteer = self.create_test_volunteer(member_name=self.member.name)

    def test_sync_board_role_profile(self):
        from verenigingen.events.subscribers import chapter_subscribers as cs

        # Stand-in: give the member a user directly instead of running account creation.
        frappe.db.set_value("Member", self.member.name, "user", "Administrator")
        target = "verenigingen.utils.user_role_profile_calculator.auto_sync_on_role_change"
        with patch(target) as sync:
            cs._sync_board_role_profile(self.volunteer.name)
        sync.assert_called_once_with("Administrator")
        # A volunteer pointing at a missing member raises as get_doc did.
        frappe.db.set_value("Volunteer", self.volunteer.name, "member", MISSING)
        with self.assertRaises(frappe.DoesNotExistError):
            cs._sync_board_role_profile(self.volunteer.name)
        frappe.db.set_value("Volunteer", self.volunteer.name, "member", self.member.name)
        with patch(target):
            self.assertMemberReadsAtMost(lambda: cs._sync_board_role_profile(self.volunteer.name), 1)

    def test_send_board_role_changed_notification(self):
        from verenigingen.events.subscribers import chapter_subscribers as cs

        sent = []
        service = SimpleNamespace(send_templated_email=lambda **kw: sent.append(kw))
        chapter = SimpleNamespace(name="Chapter 1748")
        member = frappe.db.get_value("Member", self.member.name, ["email", "full_name"], as_dict=True)
        target = "verenigingen.services.communication.email_service.get_email_service"

        def call():
            with patch(target, return_value=service):
                cs._send_board_role_changed_notification(chapter, self.volunteer.name, "Old", "New")

        call()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["recipients"], [member.email])
        self.assertEqual(sent[0]["context"]["member_name"], member.full_name)
        frappe.db.set_value("Volunteer", self.volunteer.name, "member", MISSING)
        with self.assertRaises(frappe.DoesNotExistError):
            call()
        frappe.db.set_value("Volunteer", self.volunteer.name, "member", self.member.name)
        self.assertMemberReadsAtMost(call, 1)


class TestSepaAddInvoiceToBatch1748(_CountsMemberReads, EnhancedTestCase):
    def test_add_invoice_to_batch(self):
        from verenigingen.verenigingen_payments.services.sepa_batch_processor import SEPABatchProcessor

        member = self.create_test_member(first_name="Sepa1748")
        processor = SEPABatchProcessor()
        mandate = SimpleNamespace(name="MND-1748", iban="NL91ABNA0417164300", mandate_id="M1748", sign_date=None)
        invoice = SimpleNamespace(name="SINV-1748", grand_total=12.5, outstanding_amount=12.5, currency="EUR")
        seq = "verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage.get_mandate_sequence_type"

        def run(member_name):
            rows = []
            batch = SimpleNamespace(batch_date=None, append=lambda table, row: rows.append(row))
            schedule = SimpleNamespace(name="SCH", member=member_name, membership="MS-1748")
            # Stand-ins: mandate lookup, sequence-type lookup and usage-record write are
            # the neighbouring steps; only the Member read is under test.
            with patch.object(processor, "get_active_mandate", return_value=mandate), patch(
                seq, return_value={"sequence_type": "RCUR"}
            ), patch.object(processor, "_create_mandate_usage_record"):
                processor.add_invoice_to_batch(batch, invoice, schedule)
            return rows

        rows = run(member.name)
        self.assertEqual(rows[0]["member_name"], frappe.db.get_value("Member", member.name, "full_name"))
        with self.assertRaises(frappe.DoesNotExistError):
            run(MISSING)
        self.assertMemberReadsAtMost(lambda: run(member.name), 1)
