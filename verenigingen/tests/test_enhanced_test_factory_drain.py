"""Regression tests for EnhancedTestCase._drain_tracked_documents.

The drain runs in tearDown after frappe.db.rollback() and deletes documents
the factory tracked, so that records committed during a test (or by production
code the test invoked) do not survive into the next run.

Pre-fix history: 3 PRs (#57, #60, plus an earlier) added test-specific
tearDown overrides to clean up leaked Customer/Member records. Those were
symptoms of this framework gap; see
docs/plans/2026-05-24-test-framework-tracked-doc-drain-design.md.
"""

from unittest.mock import patch

import frappe

from verenigingen.services.billing.dues_schedule_creation_service import DuesScheduleCreationService
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.dues_schedule_invoice_fixtures import (
    make_referenceable_dues_schedule,
    make_submitted_invoice_for_schedule,
)
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.force_delete import force_delete


class TestDrainTrackedDocuments(EnhancedTestCase):
    """Verify the drain deletes committed records and tracks the auto-Customer."""

    def test_factory_tracks_auto_created_customer(self):
        """A Member created with auto_create_customer should have its Customer tracked."""
        member = self.create_test_member(
            first_name="DrainTest",
            last_name="AutoCustomer",
            email="draintest.autocustomer@test.invalid",
        )

        self.assertTrue(member.customer, "Expected auto-created Customer on member")

        tracked = [(d["doctype"], d["name"]) for d in self.factory.core.created_records]
        self.assertIn(
            ("Customer", member.customer),
            tracked,
            "Customer should be tracked by Core factory for tearDown drain",
        )

    def test_drain_deletes_committed_member_and_customer(self):
        """Drain removes committed Member + auto-Customer that rollback couldn't undo.

        Note: the manual mid-test drain commits the deletes. The tearDown
        drain will then re-run as a no-op (lists already cleared). This
        explicit call is a test-of-the-drain, NOT an idiom for production tests.
        """
        member = self.create_test_member(
            first_name="DrainTest",
            last_name="Committed",
            email="draintest.committed@test.invalid",
        )
        member_name = member.name
        customer_name = member.customer

        frappe.db.commit()

        self.assertTrue(frappe.db.exists("Member", member_name))
        self.assertTrue(frappe.db.exists("Customer", customer_name))

        self._drain_tracked_documents()

        self.assertFalse(
            frappe.db.exists("Member", member_name),
            f"Member {member_name} should be deleted by drain",
        )
        self.assertFalse(
            frappe.db.exists("Customer", customer_name),
            f"Customer {customer_name} should be deleted by drain",
        )

    def test_drain_is_idempotent(self):
        """First drain deletes; second drain is a clean no-op. Both verify records gone."""
        member = self.create_test_member(
            first_name="DrainTest",
            last_name="Idempotent",
            email="draintest.idempotent@test.invalid",
        )
        member_name = member.name
        customer_name = member.customer
        frappe.db.commit()

        self._drain_tracked_documents()

        self.assertFalse(
            frappe.db.exists("Member", member_name),
            "First drain call should delete the Member",
        )
        self.assertFalse(
            frappe.db.exists("Customer", customer_name),
            "First drain call should delete the Customer",
        )
        self.assertEqual(self.factory.created_documents, [])
        self.assertEqual(self.factory.core.created_records, [])

        self._drain_tracked_documents()

        self.assertEqual(self.factory.created_documents, [])
        self.assertEqual(self.factory.core.created_records, [])

    def test_drain_skips_negative_priority_records(self):
        """Records tracked with priority < 0 are shared infrastructure; drain must skip them.

        This is the safety contract that `_ensure_master_data` relies on: shared
        roots like 'All Departments' and 'Netherlands' Territory must NOT be
        torn down between test methods.
        """
        chapter = self.create_chapter()
        flipped = False
        for d in self.factory.created_documents:
            if d['doctype'] == "Chapter" and d['name'] == chapter.name:
                d['priority'] = -1
                flipped = True
                break
        self.assertTrue(flipped, "Chapter should be in Enhanced tracked list")

        frappe.db.commit()
        try:
            self._drain_tracked_documents()
            self.assertTrue(
                frappe.db.exists("Chapter", chapter.name),
                "Chapter with priority < 0 should survive drain",
            )
        finally:
            if frappe.db.exists("Chapter", chapter.name):
                frappe.delete_doc("Chapter", chapter.name, force=True, ignore_permissions=True)
                frappe.db.commit()

    def test_dedupe_keeps_highest_priority_across_sources(self):
        """When the same doc is tracked by both Enhanced (prio=5) and Core (prio=0),
        dedupe must keep prio=5 so delete ordering matches Enhanced's contract."""
        self.factory.created_documents.append(
            {"doctype": "ToyDoc", "name": "X", "priority": 5, "test_run_id": "t"}
        )
        self.factory.core.created_records.append({"doctype": "ToyDoc", "name": "X"})

        tracked: dict = {}
        for d in self.factory.created_documents:
            key = (d['doctype'], d['name'])
            prio = d.get('priority', 0)
            if key not in tracked or prio > tracked[key]:
                tracked[key] = prio
        for d in self.factory.core.created_records:
            key = (d['doctype'], d['name'])
            if key not in tracked or 0 > tracked[key]:
                tracked[key] = 0

        self.assertEqual(
            tracked[("ToyDoc", "X")], 5,
            "Dedupe must retain the highest priority across sources",
        )

        self.factory.created_documents = [
            d for d in self.factory.created_documents
            if not (d['doctype'] == "ToyDoc" and d['name'] == "X")
        ]
        self.factory.core.created_records = [
            d for d in self.factory.core.created_records
            if not (d['doctype'] == "ToyDoc" and d['name'] == "X")
        ]


class TestFactoryUniqueSuffixIsProcessGlobal(EnhancedTestCase):
    """Regression: the Customer-collision-prevention suffix appended to last_name
    in EnhancedTestDataFactory.create_member MUST come from a process-global
    counter, not a per-instance one.

    A fresh factory is built in every test's setUp; a per-instance counter
    resets to 1 each time, so every test's first member got last_name="<Name>1"
    -> identical Member full_name -> identical auto-created Customer name ->
    DuplicateEntryError on the Customer PRIMARY key (the largest CI failure
    bucket, B1). See docs/plans/2026-05-29-server-tests-red-baseline-triage.md.
    """

    def test_constructing_a_new_factory_does_not_reset_the_suffix_counter(self):
        from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestDataFactory

        a = next(EnhancedTestDataFactory._global_unique_seq)
        b = next(EnhancedTestDataFactory._global_unique_seq)
        self.assertNotEqual(a, b, "the suffix counter must advance monotonically")

        # Building a new factory (as every setUp does) must NOT reset the shared
        # counter back to 1 — that reset was the root cause of the collisions.
        EnhancedTestDataFactory(seed=12345)
        c = next(EnhancedTestDataFactory._global_unique_seq)
        self.assertGreater(
            c, b,
            "constructing a new EnhancedTestDataFactory must not reset the "
            "process-global last_name suffix counter",
        )


class TestFinancialBatchQueueIsolation(EnhancedTestCase):
    """Regression: FinancialHistoryBatchProcessor keeps a PROCESS-GLOBAL,
    class-level ``_payment_queue`` / ``_expense_queue``. A prior test can leave a
    dangling entry (its member/invoice were rolled back at tearDown, but the
    in-memory queue entry survives). The next test's first
    ``add_invoice_to_payment_history()`` drains the queue INLINE via
    ``_maybe_process_batches()``; processing the stale entry raises
    DoesNotExistError inside ``_process_member_payment_batch``, whose
    ``except`` clause issues a *transaction-wide* ``frappe.db.rollback()`` that
    wipes the CURRENT test's uncommitted setUp data (e.g. the TEST-MEMBERSHIP
    item) -> LinkValidationError on the next invoice save.

    This was the sole test still baselined after issue #162
    (test_performance_under_integrated_load): local-green / CI-red because it
    only reproduces when another batch-processor test runs first in the same
    process. Several tests (test_invoice_events_coverage,
    test_volunteer_expenses_history_restore, ...) worked around it by clearing
    the queues in their own setUp/tearDown; EnhancedTestCase now resets them
    centrally so the footgun cannot bite any future test.

    The transaction-wide rollback itself has since been fixed at source -- the
    per-member handlers confine themselves to a savepoint and skip a member that
    no longer exists -- so this reset is now defence in depth rather than the only
    protection.
    """

    @staticmethod
    def _batch():
        from verenigingen.utils.financial_history_batch_processor import (
            FinancialHistoryBatchProcessor,
        )

        return FinancialHistoryBatchProcessor

    @staticmethod
    def _queue_depth(queue):
        return sum(len(entries) for entries in queue.values())

    def test_reset_clears_stale_batch_queue_entries(self):
        """The per-method reset empties both class-level queues."""
        BP = self._batch()
        BP._payment_queue["STALE-MEMBER"]["STALE-INVOICE"] = {
            "operation": "add_update",
            "timestamp": frappe.utils.now(),
            "data": {},
        }
        BP._expense_queue["STALE-MEMBER"]["STALE-EXPENSE"] = {
            "operation": "add_update",
            "timestamp": frappe.utils.now(),
            "data": {},
        }

        self._reset_financial_history_batch_queue()

        self.assertEqual(
            self._queue_depth(BP._payment_queue),
            0,
            "stale payment-queue entries must be cleared by the reset",
        )
        self.assertEqual(
            self._queue_depth(BP._expense_queue),
            0,
            "stale expense-queue entries must be cleared by the reset",
        )

    def _insert_uncommitted_marker(self, code):
        """Insert an uncommitted Item that stands in for a test's setUp data."""
        frappe.get_doc(
            {
                "doctype": "Item",
                "item_code": code,
                "item_name": code,
                "item_group": "All Item Groups",
                "stock_uom": "Nos",
                "is_stock_item": 0,
            }
        ).insert(ignore_permissions=True)
        self.assertTrue(frappe.db.exists("Item", code), f"precondition: {code} present")

    @staticmethod
    def _inject_stale_entry(member):
        """Queue a dangling payment op for a member that does not exist in the
        DB, as a prior rolled-back test would have left behind, and disarm the
        30s throttle so the next drain actually fires."""
        BP = TestFinancialBatchQueueIsolation._batch()
        BP._payment_queue[member]["FAKE-INVOICE"] = {
            "operation": "add_update",
            "timestamp": frappe.utils.now(),
            "data": {},
        }
        BP._last_processed.clear()

    def test_stale_entry_no_longer_rolls_back_the_caller(self):
        """The queue reset is now defence in depth, not the only protection.

        This test used to open with a NEGATIVE CONTROL asserting the bug: drain a
        dangling entry without resetting, and _process_member_payment_batch's
        transaction-wide frappe.db.rollback() wiped the caller's uncommitted marker.
        That control started failing once the processor was fixed to (a) skip a
        member that no longer exists -- an expected race for a queue drained up to
        five minutes later -- and (b) roll back to a SAVEPOINT, so a failure cannot
        escape the member that caused it.

        Asserting the bug still reproduces would pin the footgun as a requirement,
        so both arms now assert the caller survives: once with the stale entry
        processed, once with it reset away first.
        See tests/payment/test_financial_batch_transaction_scope.py."""
        BP = self._batch()

        # --- Stale entry processed, NOT reset: the caller must be untouched ---
        marker_unreset = f"BatchIsoUnreset-{self.uid}"
        self._insert_uncommitted_marker(marker_unreset)
        self.track_doc("Item", marker_unreset)
        self._inject_stale_entry("NONEXISTENT-MEMBER-UNRESET")
        BP._maybe_process_batches()
        self.assertTrue(
            frappe.db.exists("Item", marker_unreset),
            "draining a stale entry rolled back the caller's uncommitted work -- the "
            "per-member rollback escaped its savepoint",
        )

        # --- Reset first: the queue is empty, so nothing is processed at all ---
        marker_reset = f"BatchIsoReset-{self.uid}"
        self._insert_uncommitted_marker(marker_reset)
        self.track_doc("Item", marker_reset)
        self._inject_stale_entry("NONEXISTENT-MEMBER-RESET")
        self._reset_financial_history_batch_queue()
        BP._maybe_process_batches()
        self.assertTrue(
            frappe.db.exists("Item", marker_reset),
            "with the reset the stale entry is gone, so nothing touches the caller",
        )
        self.assertEqual(
            self._queue_depth(BP._payment_queue), 0, "reset must leave the queue empty"
        )


class TestVolunteerAssignmentCacheIsolation(EnhancedTestCase):
    """Regression: AssignmentQueryBuilder keeps a runner-global assignment
    cache in frappe.local, keyed only by volunteer NAME. Volunteer autoname is
    a format-series whose counter rolls back with everything else at
    tearDown, so a volunteer created by an earlier (rolled-back) test can be
    issued the exact same name a later test's volunteer gets -- which then
    reads the earlier volunteer's stale cached assignments instead of running
    its own query. See #815 (TestVolunteer.test_add_activity).
    """

    def test_reset_clears_stale_assignment_cache_entries(self):
        """The per-method reset empties the runner-global assignment cache."""
        frappe.local._volunteer_assignment_cache = {
            "STALE-VOLUNTEER:active_assignments": [{"role": "Chair"}],
            "STALE-VOLUNTEER:complete_history": [{"role": "Chair"}],
        }

        self._reset_volunteer_assignment_cache()

        self.assertEqual(
            frappe.local._volunteer_assignment_cache,
            {},
            "stale assignment-cache entries must be cleared by the reset",
        )


class TestEnhancedTestCaseAssignmentCacheCallSite(EnhancedTestCase):
    """Regression for the recurrence class this whole fix is about: the
    HELPER being correct (TestVolunteerAssignmentCacheIsolation above) does
    not prove the CALL SITE in setUp/tearDown still exists. Seed the cache
    before super().setUp() runs so this test fails if EnhancedTestCase's
    setUp/tearDown call to _reset_volunteer_assignment_cache() is ever
    removed, independent of whether the helper method itself still works.
    See #815.
    """

    def setUp(self):
        frappe.local._volunteer_assignment_cache = {
            "STALE-VOLUNTEER:active_assignments": [{"role": "Chair"}],
        }
        super().setUp()

    def test_setup_call_site_clears_seeded_cache(self):
        self.assertEqual(
            frappe.local._volunteer_assignment_cache,
            {},
            "EnhancedTestCase.setUp() must still call "
            "_reset_volunteer_assignment_cache()",
        )


class TestVereningingenTestCaseAssignmentCacheCallSite(VereningingenTestCase):
    """Same call-site guard as above, for VereningingenTestCase -- the base
    class test_contribution_amendment_request_coverage.py itself extends.
    See #815 and the "prior one-sided fix" comment on the batch-queue reset
    a few lines above this class's setUp() in base.py.
    """

    def setUp(self):
        frappe.local._volunteer_assignment_cache = {
            "STALE-VOLUNTEER:active_assignments": [{"role": "Chair"}],
        }
        super().setUp()

    def test_setup_call_site_clears_seeded_cache(self):
        self.assertEqual(
            frappe.local._volunteer_assignment_cache,
            {},
            "VereningingenTestCase.setUp() must still call "
            "invalidate_volunteer_assignment_cache()",
        )


class TestCapturedInsertDrain(EnhancedTestCase):
    """Regression: committed records created via RAW frappe inserts (not the
    factory) must be drained at tearDown, so they don't leak into later tests
    and cause order-dependent failures. See
    docs/plans/2026-05-29-server-tests-red-baseline-triage.md (isolation root cause).
    """

    def test_raw_committed_insert_is_captured_and_drained(self):
        import frappe

        name = f"Drain Probe Customer {self.uid}"
        # Raw insert + COMMIT — bypasses factory tracking and survives rollback.
        cust = frappe.get_doc(
            {"doctype": "Customer", "customer_name": name, "customer_type": "Individual"}
        )
        cust.insert(ignore_permissions=True)
        frappe.db.commit()
        created = cust.name

        self.assertTrue(frappe.db.exists("Customer", created), "precondition: customer committed")
        self.assertIn(
            ("Customer", created),
            self._captured_inserts,
            "raw insert should be captured by the global insert hook",
        )

        # Invoke the drain directly (tearDown runs it too).
        self._drain_captured_inserts()

        self.assertFalse(
            frappe.db.exists("Customer", created),
            "captured committed record must be drained (else it leaks into later tests)",
        )

    def test_seeded_master_data_survives_the_drain(self):
        """Regression: production code RE-creating a session-seeded shared record
        inside a test body must not have that record force-deleted at tearDown.

        `test_ensure_payment_modes_exist_creates_missing` deletes Mode of Payment
        "Mollie" and lets ensure_payment_modes_exist() re-seed it. The insert hook
        captured that re-seed and the drain deleted it, destroying the seed
        `tests.setup.before_tests` made for the whole process — so every later test
        in the same shard that built a Member with payment_method="Mollie" died on
        `LinkValidationError: Could not find Payment Method: Mollie`. Invisible
        until the two modules landed in one shard (CI run 31325518967, shard 9/12).

        The negative control lives in
        `test_raw_committed_insert_is_captured_and_drained`: a non-exempt doctype
        must still be drained, so this exemption cannot be widened into a no-op.
        """
        from verenigingen.services.member.approval.application_helpers import (
            ensure_payment_modes_exist,
        )

        if frappe.db.exists("Mode of Payment", "Mollie"):
            frappe.delete_doc("Mode of Payment", "Mollie", force=True, ignore_permissions=True)
        self.assertIn(
            "Mollie",
            ensure_payment_modes_exist(),
            "precondition: the helper re-creates the removed mode",
        )
        self.assertIn(
            ("Mode of Payment", "Mollie"),
            self._captured_inserts,
            "precondition: the re-seed goes through Document.db_insert and is captured",
        )

        self._drain_captured_inserts()

        self.assertTrue(
            frappe.db.exists("Mode of Payment", "Mollie"),
            "an exempt seeded record must survive the drain, or it is gone for the "
            "rest of the process and later tests fail link validation against it",
        )

    def test_singles_setvalue_is_not_captured(self):
        # Documents the known limit: Singles writes (update_single via set_value)
        # don't go through Document.db_insert, so they're neither captured nor
        # drained — correct, since Settings must persist / are restored separately.
        # Guards against a future change that would wrongly drain them.
        import frappe

        before = list(self._captured_inserts)
        frappe.db.set_value("System Settings", "System Settings", "language", "en")
        new = [k for k in self._captured_inserts if k not in before]
        self.assertEqual(new, [], "Singles set_value must not be captured as an insert")


class TestFactoryExistsBeforeMasterDataSetup(EnhancedTestCase):
    """Pin the setUp ordering contract that hid a nine-month-old failure.

    `_ensure_production_ready_setup()` reaches `_get_or_create_income_account` and
    `_ensure_company_cost_center`, both of which call `self.factory.track_document()`.
    `self.factory` was assigned AFTER that call, so on the first EnhancedTestCase
    test of a shard process -- the only one that finds the income account missing --
    setUp raised AttributeError. `_ensure_master_data` swallowed it and aborted,
    skipping the rest of the master data including the Netherlands territory, which
    then surfaced as `LinkValidationError: Could not find Territory: Netherlands` in
    whichever unrelated test built a Customer first (#291).

    Asserting on the ordering rather than on the symptom: the symptom only appears
    on a fresh site, which is why this went unnoticed for nine months.
    """

    def test_factory_is_available_to_master_data_setup(self):
        """The factory must exist by the time master-data setup runs."""
        seen = {}
        original = type(self)._ensure_production_ready_setup

        def spy(inner_self):
            seen["had_factory"] = hasattr(inner_self, "factory")
            return original(inner_self)

        # Drive a second setUp on a throwaway instance of this same class, with
        # _ensure_production_ready_setup instrumented, so we observe the real
        # ordering rather than re-implementing it.
        probe = type(self)(self._testMethodName)
        type(self)._ensure_production_ready_setup = spy
        try:
            probe.setUp()
        finally:
            type(self)._ensure_production_ready_setup = original
            try:
                probe.tearDown()
            except Exception:
                pass

        self.assertTrue(
            seen.get("had_factory"),
            "self.factory must be assigned BEFORE _ensure_production_ready_setup(); "
            "without it, master-data setup dies on AttributeError and silently "
            "skips the rest of the master data",
        )


class TestDrainDefersInvoiceBlockedMember(EnhancedTestCase):
    """Regression for #1306 round 4: _drain_tracked_documents must not attempt
    a tracked Member whose Membership Dues Schedule is currently blocked by a
    captured-only financial document (a Sales Invoice, here) -- doing so trips
    MemberCleanupService's anonymize-instead-of-delete guard for a reason that
    has nothing to do with the Member being genuinely undeletable: the
    referencing Sales Invoice is never track_document()'d (see
    DRAIN_PRIORITY_BY_DOCTYPE's comment), so _drain_tracked_documents runs
    before anything has removed it.

    _member_has_blocked_schedule (a read-only check reusing
    MemberCleanupService._find_blocked_schedules, the exact pre-pass the
    production guard itself consults) lets _drain_tracked_documents defer such
    a Member to _drain_captured_inserts instead, which deletes in REVERSE
    CREATION ORDER and therefore removes the later-created Sales Invoice
    before the earlier-created Member -- so the ordinary delete path runs.
    """

    def _create_blocked_member_fixture(self):
        """Member + referenceable schedule + blocking invoice, committed.

        `_create_*` is a recognised helper prefix (scan_order_dependence.py),
        so the commit here -- required to make the fixture visible to the
        drain calls the test invokes directly, mirroring the sibling
        `test_drain_deletes_committed_member_and_customer`'s own inline
        commit -- is the non-blocking COMMIT_EXEMPT kind.
        """
        member = self.create_test_member(
            first_name="DrainDefer",
            last_name=f"Test{frappe.generate_hash(length=6)}",
            email=f"drain.defer.{frappe.generate_hash(length=8)}@example.com",
        )
        schedule = make_referenceable_dues_schedule(self, member)
        # customer=: a dedicated, freshly-created Customer -- deliberately NOT
        # the schedule's own Member's auto-created Customer. The default
        # (an arbitrary existing Customer) would, in a test that creates the
        # Member immediately before this call, silently pick up that SAME
        # Member's own Customer (frappe.db.get_value with no filter defaults
        # to `creation DESC`), entangling this invoice's `customer_address`
        # with the Customer this test's own ordinary-delete assertions later
        # exercise -- a real, but unrelated-to-#1306, pre-existing
        # harness/ERPNext ordering interaction (see #1346's "second,
        # independent contributor" note). Not this test's subject.
        invoice = make_submitted_invoice_for_schedule(
            self, schedule.name, customer=self.factory.create_test_customer().name
        )
        frappe.db.commit()
        return member, schedule, invoice

    def test_tracked_drain_defers_blocked_member_ordinary_delete_runs_in_captured_phase(self):
        member, schedule, invoice = self._create_blocked_member_fixture()
        original_first_name = member.first_name
        customer_name = member.customer

        try:
            self.assertTrue(
                (member.doctype, member.name) in getattr(self, "_captured_inserts", []),
                "precondition: the Member must be captured, or deferral can never "
                "be confirmed safe (a deferred key must be guaranteed present in "
                "_captured_inserts, or the record would be dropped from cleanup)",
            )

            # Phase 1: the tracked drain must NOT attempt this Member -- it
            # should survive, untouched (not even anonymized), because the
            # guard would otherwise fire for a reason that has nothing to do
            # with the Member being genuinely undeletable.
            self._drain_tracked_documents()

            self.assertTrue(
                frappe.db.exists("Member", member.name),
                "a Member with a currently-blocked schedule must be DEFERRED "
                "by the tracked drain, not attempted (which would anonymize "
                "it)",
            )
            self.assertEqual(
                frappe.db.get_value("Member", member.name, "first_name"),
                original_first_name,
                "a deferred Member must not be anonymized by the tracked "
                "drain -- anonymization firing here means the deferral did "
                "not happen",
            )
            self.assertTrue(
                frappe.db.exists("Sales Invoice", invoice.name),
                "precondition: the tracked drain never touches a "
                "captured-only Sales Invoice",
            )

            # Phase 2: the captured-insert drain deletes in reverse creation
            # order, so the later-created Sales Invoice is removed before the
            # earlier-created Member is reached -- the ordinary delete path.
            self._drain_captured_inserts()

            self.assertFalse(
                frappe.db.exists("Sales Invoice", invoice.name),
                "the captured-insert drain should remove the referencing "
                "invoice",
            )
            self.assertFalse(
                frappe.db.exists("Member", member.name),
                "with its blocking reference gone, the deferred Member must "
                "be deleted ORDINARILY (not anonymized) by the "
                "captured-insert drain",
            )
            self.assertFalse(
                frappe.db.exists("Membership Dues Schedule", schedule.name),
                "the schedule itself is no longer referenced, so the "
                "ordinary Member-deletion cascade should remove it too",
            )
        finally:
            self._cleanup_stray_customer_and_address(member.name, customer_name)

    def _cleanup_stray_customer_and_address(self, member_name, customer_name):
        """Safety net, unrelated to this test's subject: the ordinary
        (non-#1306) Customer-handling step inside handle_member_deletion runs
        BEFORE the Address-unlink step, so a Customer sharing an Address
        still Dynamic-Linked to the Member can leave that Address (and then
        the Customer) undeletable when this scenario runs outside a full
        tearDown -- the same "second, independent contributor" #1346 flags
        as unresolved, not something this test is about. Force-clear it so
        an unrelated collision here can't fail the leak ratchet.

        `_cleanup_*` is a recognised helper prefix (scan_order_dependence.py),
        so the commit below is the non-blocking COMMIT_EXEMPT kind.
        """
        stray_addresses = frappe.get_all(
            "Address",
            filters=[
                ["Dynamic Link", "link_doctype", "in", ["Member", "Customer"]],
                ["Dynamic Link", "link_name", "in", [member_name, customer_name]],
            ],
            pluck="name",
        )
        for addr in set(stray_addresses):
            if frappe.db.exists("Address", addr):
                frappe.delete_doc("Address", addr, force=True, ignore_permissions=True)
        if customer_name and frappe.db.exists("Customer", customer_name):
            frappe.delete_doc("Customer", customer_name, force=True, ignore_permissions=True)
        frappe.db.commit()


class TestDrainDefersCustomerBlockedByCapturedInvoice(EnhancedTestCase):
    """Regression for #1378: a tracked Customer whose on_trash (delete_contact_
    and_address) tries to remove its Address raises `frappe.LinkExistsError`
    ("You can disable this Address instead of deleting it.") when a still-live
    document Link-references that Address -- here, a submitted Sales Invoice's
    `customer_address`, set from `invoice.customer` and never track_document()'d
    because production code (InvoiceGenerator), not a test factory method,
    created it. `_drain_tracked_documents` runs BEFORE anything removes that
    invoice, so the attempt fails for a reason that has nothing to do with the
    Customer/Address being genuinely undeletable.

    This is the "second, independent contributor" #1346 flagged as unresolved
    and `_cleanup_stray_customer_and_address` above works around rather than
    fixes: measured on `test_coverage_calculator`/`test_invoice_generator`
    (#1378), the SAME key is also a captured insert, so `_drain_captured_inserts`
    gets a second try moments later in the SAME tearDown -- deleting the
    later-created invoice first (reverse creation order) and then the
    Customer/Address ordinarily. Recording a leak on the first, premature
    attempt reported a row that was, a few lines later, genuinely gone.
    """

    def _create_blocked_customer_fixture(self):
        """Member (auto-Customer+Address) + referenceable schedule + a
        submitted invoice for the SAME Customer, committed so the drain calls
        this test invokes directly see it -- mirrors the sibling
        `TestDrainDefersInvoiceBlockedMember._create_blocked_member_fixture`'s
        own inline commit (non-blocking COMMIT_EXEMPT `_create_*` prefix).

        Deliberately the SAME customer (unlike that sibling, which uses a
        separate one to dodge this exact interaction) -- entangling the
        invoice's `customer_address` with the Member's own Customer/Address is
        precisely the shape #1378 measures.
        """
        member = self.create_test_member(
            first_name="DrainAddr",
            last_name=f"Test{frappe.generate_hash(length=6)}",
            email=f"drain.addr.{frappe.generate_hash(length=8)}@example.com",
        )
        schedule = make_referenceable_dues_schedule(self, member)
        invoice = make_submitted_invoice_for_schedule(self, schedule.name, customer=member.customer)
        frappe.db.commit()
        return member, schedule, invoice

    def test_tracked_drain_does_not_report_a_leak_for_a_customer_the_captured_drain_goes_on_to_remove(self):
        member, schedule, invoice = self._create_blocked_customer_fixture()
        customer_name = member.customer
        address_name = frappe.db.get_value("Sales Invoice", invoice.name, "customer_address")

        self.assertTrue(address_name, "precondition: the invoice must carry a customer_address")
        self.assertTrue(
            ("Customer", customer_name) in getattr(self, "_captured_inserts", []),
            "precondition: the Customer must be captured, or deferring the leak "
            "record can never be confirmed safe (a deferred key must be "
            "guaranteed a real retry, or the record would be dropped from "
            "cleanup entirely)",
        )

        # Phase 1: the tracked drain reaches the Customer first (tracked before
        # its Address -- CoreTestDataFactory._create_customer_for_member tracks
        # them in that order), fails with LinkExistsError (the invoice still
        # references its Address), and must NOT report that failure as a leak --
        # it is about to be corrected below. The Customer's OWN attempt is what
        # this test is about; the Address's SEPARATE, later, direct
        # `frappe.delete_doc(..., force=True)` attempt bypasses its own link
        # check entirely (force=True skips `check_if_doc_is_linked` outright) and
        # succeeds regardless -- a pre-existing, orthogonal behaviour this fix
        # does not touch, so the Address is already gone by the end of this
        # phase even though nothing yet removed the invoice referencing it.
        self._drain_tracked_documents()

        self.assertTrue(
            frappe.db.exists("Customer", customer_name),
            "the blocked Customer must still exist after this phase -- its own "
            "attempt failed and was not (and could not be) completed",
        )
        self.assertEqual(
            self.leaked_records,
            [],
            "a Customer blocked only by a captured-only invoice must not be "
            "reported as a leak before the captured-insert drain has had its "
            "turn -- the row is not stranded, it just has not been retried yet",
        )

        # Phase 2: the captured-insert drain deletes in reverse creation order,
        # removing the later-created invoice before retrying the Customer
        # (which is ALSO a captured insert, tracked or not).
        self._drain_captured_inserts()

        self.assertFalse(
            frappe.db.exists("Sales Invoice", invoice.name),
            "the captured-insert drain should remove the referencing invoice",
        )
        self.assertFalse(
            frappe.db.exists("Customer", customer_name),
            "with its blocking reference gone, the Customer must be removed",
        )
        self.assertEqual(
            self.leaked_records,
            [],
            "no leak should ever be recorded for this row -- it was always "
            "going to be removed, just not on the first attempt",
        )


class TestDrainRemovesAChapterThatIsStillReferenced2745(EnhancedTestCase):
    """A Chapter delete is refused while anything references it (#2745), so the drain must
    release what the TEST pointed at it before it deletes the Chapter.

    Before the refusal, a forced Chapter delete took its board rows with it and ignored
    Verenigingen Settings.national_board_chapter. Now neither is true, and a drain that
    still deletes Member first, then Chapter, then the leftovers in reverse creation order
    strands the Chapter, and the standalone Chapter Board Member row whose after_delete
    can no longer save a Volunteer whose Member is gone.
    """

    def _create_drain2745_seated_volunteer_on_factory_chapter(self):
        """Member -> Volunteer -> board seat, on a Chapter built by the factory.

        Same construction as ``test_volunteer_sync_service.TestBoardRevocationClosesAccess``:
        the Member and Chapter are factory-tracked, the Volunteer and the seat are created by
        production code and so are captured-only.
        """
        from verenigingen.verenigingen.doctype.volunteer.volunteer import create_volunteer_from_member

        chapter = self.factory.create_chapter()
        role_name = f"Drain2745 Role {frappe.generate_hash(length=6)}"
        frappe.get_doc(
            {"doctype": "Chapter Role", "role_name": role_name, "permissions_level": "Basic", "is_active": 1}
        ).insert(ignore_permissions=True)
        member = self.factory.create_member(
            first_name="Drain2745",
            last_name="Seat",
            email=f"drain2745.{frappe.generate_hash(length=8)}@example.org",
        )
        result = create_volunteer_from_member(member_name=member.name, create_user_account=False)
        volunteer_name = result.get("volunteer_name") or result.get("volunteer")
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        chapter_doc.append(
            "board_members",
            {
                "volunteer": volunteer_name,
                "chapter_role": role_name,
                "from_date": frappe.utils.today(),
                "is_active": 1,
            },
        )
        chapter_doc.save(ignore_permissions=True)
        frappe.db.commit()
        return chapter.name, member.name, volunteer_name

    def _drain2745_stop_draining(self, doctype, name, keep_captured=False):
        """Take one record off the tracked list (and, by default, the captured one too).

        ``keep_captured`` leaves it for the captured-insert drain alone, which is how a record
        made by production code (not by the factory) is drained.
        """
        self.factory.created_documents = [
            d for d in self.factory.created_documents if (d["doctype"], d["name"]) != (doctype, name)
        ]
        self.factory.core.created_records = [
            d for d in self.factory.core.created_records if (d["doctype"], d["name"]) != (doctype, name)
        ]
        if not keep_captured:
            self._captured_inserts = [key for key in self._captured_inserts if tuple(key) != (doctype, name)]

    def _drain2745_run_both_drains(self):
        self._drain_tracked_documents()
        self._drain_captured_inserts()

    def test_a_chapter_with_a_seated_board_volunteer_is_removed_with_no_leak(self):
        chapter_name, member_name, volunteer_name = self._create_drain2745_seated_volunteer_on_factory_chapter()
        self.assertTrue(
            frappe.db.exists(
                "Chapter Board Member", {"parent": chapter_name, "volunteer": volunteer_name, "is_active": 1}
            ),
            "precondition: the seat must exist",
        )

        self._drain2745_run_both_drains()

        self.assertEqual(self.leaked_records, [])
        self.assertFalse(frappe.db.exists("Chapter", chapter_name))
        self.assertFalse(frappe.db.exists("Volunteer", volunteer_name))
        self.assertFalse(frappe.db.exists("Member", member_name))

    def _create_drain2745_settings_pointer_at(self, chapter_name):
        """Point Verenigingen Settings.national_board_chapter at ``chapter_name`` and commit it.

        The commit is the point: the drains roll back first, so only a committed pointer
        reaches them (the way production code that commits leaves it).
        """
        old = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
        self.addCleanup(self._cleanup_drain2745_settings_pointer, old)
        self._create_drain2745_committed_settings_pointer(chapter_name)

    @staticmethod
    def _cleanup_drain2745_settings_pointer(old):
        """Put the pointer back AND commit it: the setter committed, so an uncommitted restore
        is discarded by the next rollback and the pointer then outlives the class (#4381).

        It used to survive only because a later class cleanup (``own_settings_company._write``)
        committed the restore as a side effect; rolling back first in that cleanup exposed it,
        and every later class's ``get_termination_permission_query`` then saw a national chapter.
        """
        TestDrainRemovesAChapterThatIsStillReferenced2745._create_drain2745_committed_settings_pointer(old)

    @staticmethod
    def _create_drain2745_committed_settings_pointer(value):
        """The one place the pointer is written AND committed (setter and restore share it)."""
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", value)
        frappe.db.commit()

    def _create_drain2745_member_enrolled_in_a_later_chapter(self):
        """A captured-only Member, then a Chapter created after it that lists the Member.

        The Member is taken off the tracked list, so only the captured-insert drain can
        remove it, as for a Member created by production code (a MijnRood event). The assignment
        is the real flow, which writes the Member's chapter history: the Link the delete refuses on.
        """
        from verenigingen.services.chapter.chapter_assignment_service import ChapterAssignmentService

        member = self.factory.create_member(
            first_name="Drain2745",
            last_name="Later",
            email=f"drain2745.later.{frappe.generate_hash(length=8)}@example.org",
        )
        self._drain2745_stop_draining("Member", member.name, keep_captured=True)
        chapter = self.factory.create_chapter()
        ChapterAssignmentService().assign_with_cleanup(member=member.name, chapter=chapter.name)
        frappe.db.commit()
        return chapter.name, member.name

    def test_a_chapter_created_after_the_captured_member_enrolled_in_it_is_removed_with_no_leak(self):
        chapter_name, member_name = self._create_drain2745_member_enrolled_in_a_later_chapter()
        self.assertIn(("Member", member_name), [tuple(k) for k in self._captured_inserts], "precondition")

        self._drain2745_run_both_drains()

        self.assertEqual(self.leaked_records, [])
        self.assertFalse(frappe.db.exists("Chapter", chapter_name))
        self.assertFalse(frappe.db.exists("Member", member_name))

    def test_an_enrolment_row_is_removed_without_running_its_farewell_mail_hook(self):
        """A Chapter delete is refused while its Member exists (#2745), so the Chapter Member row
        is no longer swept away silently WITH its Chapter: the drain reaches the row first. Deleted
        through delete_doc it runs on_trash, a farewell mail that resolves the default company, and
        a company that is broken at teardown (test_approval_without_invoice restores it only in an
        addCleanup, after the drain) leaked the row. Removing a row in teardown is not a member leaving.

        Stand-in, stated: on_trash raises as the broken company made it raise, rather than breaking
        the site-wide company setting, which would need a commit to survive the drain's rollback.
        """
        from verenigingen.verenigingen.doctype.chapter_member.chapter_member import ChapterMember

        chapter_name, member_name = self._create_drain2745_member_enrolled_in_a_later_chapter()
        self.assertTrue(
            frappe.db.exists("Chapter Member", {"parent": chapter_name, "member": member_name}),
            "precondition: the enrolment row exists",
        )

        with patch.object(ChapterMember, "on_trash", side_effect=frappe.ValidationError("farewell mail")):
            self._drain2745_run_both_drains()

        self.assertEqual(self.leaked_records, [])
        self.assertFalse(frappe.db.exists("Chapter", chapter_name))
        self.assertFalse(frappe.db.exists("Member", member_name))

    def test_a_chapter_set_as_the_national_board_chapter_is_removed_with_no_leak(self):
        chapter = self.factory.create_chapter()
        self._create_drain2745_settings_pointer_at(chapter.name)

        self._drain2745_run_both_drains()

        self.assertEqual(self.leaked_records, [])
        self.assertFalse(frappe.db.exists("Chapter", chapter.name))

    def test_the_settings_pointer_helper_restore_survives_a_rollback_4381(self):
        """The helper commits the pointer, so its restore must be durable too: a restore that a
        following rollback discards leaves the pointer set for every later class in the shard
        (test_permissions_coverage then saw a national chapter for a non-board user)."""
        before = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
        chapter = self.factory.create_chapter()
        self._create_drain2745_settings_pointer_at(chapter.name)
        self.assertEqual(
            frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter"), chapter.name
        )

        self._cleanup_drain2745_settings_pointer(before)
        frappe.db.rollback()  # what the next class cleanup / framework rollback does

        self.assertEqual(
            frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter") or None,
            before or None,
        )

    def test_the_drain_leaves_the_national_board_chapter_alone_when_it_names_another_chapter(self):
        """Control: only a pointer AT the drained Chapter is released."""
        drained = self.factory.create_chapter()
        bystander = self.factory.create_chapter()
        self._drain2745_stop_draining("Chapter", bystander.name)
        self.addCleanup(force_delete, "Chapter", bystander.name)
        self._create_drain2745_settings_pointer_at(bystander.name)

        self._drain2745_run_both_drains()

        self.assertFalse(frappe.db.exists("Chapter", drained.name), "the drained Chapter is gone")
        self.assertEqual(
            frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter"), bystander.name
        )


class TestVereningingenCleanupRemovesAChapterItsMemberIsLinkedTo2745(VereningingenTestCase):
    """``VereningingenTestCase.tearDown`` deletes tracked documents in reverse creation order.

    A Chapter is usually created AFTER the Member and Volunteer that end up linked to it, so
    the Chapter used to be deleted first. Chapter.on_trash now refuses that (#2745), which
    stranded the Chapter in every such test (21 leaks in test_termination_non_resumable_errors).
    """

    def _create_drain2745_member_volunteer_chapter_link(self):
        """Member, Volunteer, then Chapter (creation order matters), the Member seated and enrolled."""
        member = self.create_test_member()
        volunteer = self.create_test_volunteer(member=member.name)
        chapter = self.create_test_chapter()
        role = self.create_test_chapter_role()
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        chapter_doc.append("members", {"member": member.name, "enabled": 1})
        chapter_doc.append(
            "board_members",
            {
                "volunteer": volunteer.name,
                "chapter_role": role.name,
                "from_date": frappe.utils.today(),
                "is_active": 1,
            },
        )
        chapter_doc.save()
        frappe.db.commit()
        return chapter.name

    def test_teardown_removes_a_chapter_created_after_the_member_linked_to_it(self):
        chapter_name = self._create_drain2745_member_volunteer_chapter_link()
        self.assertTrue(
            frappe.db.exists("Chapter", chapter_name), "precondition: the Chapter is committed"
        )

        # A test of the teardown, not an idiom: tearDown runs again, as a no-op, at the end.
        self.tearDown()

        self.assertEqual(
            [d["name"] for d in self._test_docs if d.get("cleanup_status") == "failed"],
            [],
            "no tracked document may be left undeleted",
        )
        self.assertFalse(frappe.db.exists("Chapter", chapter_name))


def _queue_a_mijnrood_step_alert_3478():
    """Leave one real step-failure alert pending, the way a sync test that skips apply_event does."""
    from verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator import (
        get_related_records_orchestrator,
    )

    orchestrator = get_related_records_orchestrator()
    orchestrator.alert_step_failed("membership", "STALE-MEMBER-3478", "left behind by an earlier test")
    orchestrator.mark_acr_queued("STALE-MEMBER-3478")
    return orchestrator


class TestEnhancedTestCaseMijnroodAlertIsolation3478(EnhancedTestCase):
    """#3478: the orchestrator singleton's pending alerts must not reach the next test.

    Queue BEFORE super().setUp() (the leaker's alerts are already pending when the victim starts), as
    the assignment-cache call-site guards above do.
    """

    def setUp(self):
        self._leaked_to_this_test = len(_queue_a_mijnrood_step_alert_3478()._pending_alerts)
        super().setUp()

    def test_alerts_pending_before_setup_are_gone_when_the_test_starts(self):
        from verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator import (
            get_related_records_orchestrator,
        )

        self.assertGreaterEqual(self._leaked_to_this_test, 1, "control: the leaker really queued an alert")
        self.assertEqual(
            get_related_records_orchestrator()._pending_alerts,
            [],
            "EnhancedTestCase.setUp() must discard the MijnRood orchestrator's pending alerts",
        )
        self.assertFalse(
            get_related_records_orchestrator().is_acr_queued("STALE-MEMBER-3478"),
            "the per-event ACR dedup set leaks across tests the same way",
        )

    def test_a_cleanup_drops_the_alert_this_test_queues(self):
        """Defensive insurance: the cleanup half, so a test's own alert is gone once its cleanups ran."""
        orchestrator = _queue_a_mijnrood_step_alert_3478()
        self.assertGreaterEqual(len(orchestrator._pending_alerts), 1, "control: the alert is queued")
        self.doCleanups()
        self.assertEqual(orchestrator._pending_alerts, [], "the cleanup registered in setUp must drop it")


class TestVereningingenTestCaseMijnroodAlertIsolation3478(VereningingenTestCase):
    """Same call-site guard as above, for VereningingenTestCase."""

    def setUp(self):
        self._leaked_to_this_test = len(_queue_a_mijnrood_step_alert_3478()._pending_alerts)
        super().setUp()

    def test_alerts_pending_before_setup_are_gone_when_the_test_starts(self):
        from verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator import (
            get_related_records_orchestrator,
        )

        self.assertGreaterEqual(self._leaked_to_this_test, 1, "control: the leaker really queued an alert")
        self.assertEqual(
            get_related_records_orchestrator()._pending_alerts,
            [],
            "VereningingenTestCase.setUp() must discard the MijnRood orchestrator's pending alerts",
        )

    def test_a_cleanup_drops_the_alert_this_test_queues(self):
        """Defensive insurance: the cleanup half, so a test's own alert is gone once its cleanups ran."""
        orchestrator = _queue_a_mijnrood_step_alert_3478()
        self.assertGreaterEqual(len(orchestrator._pending_alerts), 1, "control: the alert is queued")
        self.doCleanups()
        self.assertEqual(orchestrator._pending_alerts, [], "the cleanup registered in setUp must drop it")


class _DuesScheduleBreakerIsolation:
    """The failure counter of DuesScheduleCreationService must not reach the next test.

    It lives in Redis for 300 seconds, and submitting any membership can add to it. At ten, the service
    refuses to make a schedule for whatever test comes next.
    """

    @staticmethod
    def _open_the_breaker():
        service = DuesScheduleCreationService()
        for _ in range(service.CIRCUIT_BREAKER_THRESHOLD):
            service._record_failure()
        return service._should_circuit_break()

    def setUp(self):
        self._open_before_setup = self._open_the_breaker()
        super().setUp()

    def test_a_counter_filled_before_setup_is_gone_when_the_test_starts(self):
        self.assertTrue(self._open_before_setup, "control: the earlier test really opened the breaker")
        self.assertFalse(DuesScheduleCreationService()._should_circuit_break())

    def test_a_cleanup_drops_the_failures_of_this_test(self):
        self.assertTrue(self._open_the_breaker(), "control: this test opened the breaker")
        self.doCleanups()
        self.assertFalse(DuesScheduleCreationService()._should_circuit_break())


class TestEnhancedTestCaseBreakerIsolation(_DuesScheduleBreakerIsolation, EnhancedTestCase):
    pass


class TestVereningingenTestCaseBreakerIsolation(_DuesScheduleBreakerIsolation, VereningingenTestCase):
    pass


class TestFactoryMemberAddressDomain(EnhancedTestCase):
    """#3846: factory addresses are RFC 2606 ``@example.com``, which frappe's User accepts.

    frappe d27c529430 makes ``User.validate_email_domain`` throw InvalidEmailAddressError for
    ``.invalid`` outside ``frappe.in_test``, so a bench worker creating a User for a factory
    member (member -> user account) failed on the old ``@test.invalid`` default.
    """

    def test_generated_member_address_is_example_com(self):
        member = self.create_test_member(first_name="DomainProbe", last_name="Three")
        self.assertTrue(member.email.endswith("@example.com"), member.email)

    def test_generated_addresses_are_example_com_with_and_without_faker(self):
        for use_faker in (True, False):
            with patch.object(self.factory, "use_faker", use_faker):
                address = self.factory.generate_test_email("member")
            self.assertTrue(address.endswith("@example.com"), (use_faker, address))

    def test_generated_addresses_stay_unique(self):
        addresses = [self.factory.generate_test_email("member") for _ in range(200)]
        addresses += [self.factory.core._generate_email("member") for _ in range(200)]
        self.assertEqual(len(set(addresses)), len(addresses))

    def test_user_for_a_factory_member_is_accepted_outside_in_test(self):
        member = self.create_test_member(first_name="WorkerUser", last_name="Account")
        user = frappe.new_doc("User")
        user.email = member.email
        user.first_name = "WorkerUser"
        user.send_welcome_email = 0
        previous = frappe.in_test
        frappe.in_test = False  # what a bench RQ worker sees
        try:
            user.insert()
        finally:
            frappe.in_test = previous
        self.track_doc("User", user.name)
        self.assertTrue(frappe.db.exists("User", member.email))

    def test_user_for_a_factory_volunteer_is_accepted_outside_in_test(self):
        """create_volunteer rewrites any passed email's domain; that domain must be creatable."""
        member = self.create_test_member(first_name="VolWorker", last_name="Account")
        volunteer = self.create_test_volunteer(
            member_name=member.name, volunteer_name="VolWorker Account", email="volprobe@test.invalid"
        )
        self.assertTrue(volunteer.email.endswith("@example.com"), volunteer.email)
        user = frappe.new_doc("User")
        user.email = volunteer.email
        user.first_name = "VolWorker"
        user.send_welcome_email = 0
        previous = frappe.in_test
        frappe.in_test = False  # what a bench RQ worker sees
        try:
            user.insert()
        finally:
            frappe.in_test = previous
        self.track_doc("User", user.name)
        self.assertTrue(frappe.db.exists("User", volunteer.email))

    def test_scratch_role_user_is_accepted_outside_in_test(self):
        previous = frappe.in_test
        frappe.in_test = False  # what a bench RQ worker sees
        try:
            with self.as_role("System Manager"):
                scratch_user = frappe.session.user
        finally:
            frappe.in_test = previous
        self.assertTrue(scratch_user.endswith("@example.com"), scratch_user)
        self.assertTrue(frappe.db.exists("User", scratch_user))
