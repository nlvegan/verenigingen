"""A record the drain could not delete must name the test that created it.

The drain already knew how much it leaked -- it counted `delete_failures` and
logged "N record(s) could not be deleted" -- but it discarded *which* records,
so the count was unusable. The cost then landed somewhere else entirely: a
later test in the same shard collides with the leftover and fails, naming
neither the record nor the test that produced it. Five failures across #326 and
#327 were of exactly that shape (a Bank Account, a Region, two row counts, a
Payment Ledger Entry), and none of them named a cause.

Attribution has to happen where the leak happens, because by the time it does
damage the responsible test has finished and the evidence is a row in a table
nobody is looking at (#328).
"""

import contextlib
import io
import os
import pathlib
import types
import unittest
from unittest import mock

import frappe
from frappe.utils import now

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.region_fixtures import ensure_test_region
from verenigingen.tests.harness_logger import get_harness_logger
from verenigingen.tests.setup import ensure_root_territory
from verenigingen.tests.support.hand_driven_setup_flags import restore_local_flags_on_cleanup
from verenigingen.tests.utils.company_orphans import purge_company_orphans


class _DrainProbe(EnhancedTestCase):
    """A real EnhancedTestCase whose `setUp` is never run.

    The drain is a method on the real class and depends on real class state
    (`DRAIN_EXEMPT_DOCTYPES`, the logger). Subclassing gets all of that
    honestly; instantiating without calling `setUp` keeps the harness -- and its
    master-data seeding -- out of these tests.
    """

    # Deliberately NO test_* methods: unittest collects TestCase subclasses by
    # type, not by name, so a `test_noop` here would be discovered and run --
    # dragging the whole EnhancedTestCase setUp in with it.


def _probe():
    # "runTest" is the one methodName TestCase accepts without the method
    # existing, which is what lets this class stay uncollected.
    probe = _DrainProbe("runTest")
    probe._captured_inserts = []
    probe._leaked_records = []
    return probe


class DrainRecordsWhatItCouldNotDeleteTest(unittest.TestCase):
    def setUp(self):
        self.suffix = frappe.generate_hash(length=6)
        self.created = []

    def tearDown(self):
        # Reverse order: the child has to go before its parent.
        for doctype, name in reversed(self.created):
            try:
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            except Exception:
                pass
        frappe.db.commit()

    def _make_undeletable_territory(self):
        """A Territory with a child resists even `force=True`.

        Verified rather than assumed: `frappe.delete_doc(..., force=True)` on it
        raises `NestedSetChildExistsError`. A Role held by a User, the other
        obvious candidate, deletes cleanly -- so it would have made this test
        pass for the wrong reason.
        """
        # These classes are plain `unittest.TestCase`, so they reach NEITHER
        # harness base and nothing seeds the Territory root for them. A fresh
        # reinstall leaves `tabTerritory` empty (#516).
        ensure_root_territory()
        parent = frappe.get_doc(
            {
                "doctype": "Territory",
                "territory_name": f"zzleak-parent-{self.suffix}",
                "parent_territory": "All Territories",
                "is_group": 1,
            }
        ).insert()
        self.created.append(("Territory", parent.name))
        child = frappe.get_doc(
            {
                "doctype": "Territory",
                "territory_name": f"zzleak-child-{self.suffix}",
                "parent_territory": parent.name,
            }
        ).insert()
        self.created.append(("Territory", child.name))
        frappe.db.commit()
        return parent.name

    def test_a_record_that_survives_the_drain_is_recorded_by_name(self):
        parent = self._make_undeletable_territory()

        probe = _probe()
        probe._captured_inserts = [("Territory", parent)]
        probe._drain_captured_inserts()

        leaked = [(row["doctype"], row["name"]) for row in probe.leaked_records]
        self.assertIn(
            ("Territory", parent),
            leaked,
            "the drain could not delete this record and must say which one it was",
        )

    def test_the_recorded_leak_carries_the_reason(self):
        parent = self._make_undeletable_territory()

        probe = _probe()
        probe._captured_inserts = [("Territory", parent)]
        probe._drain_captured_inserts()

        row = next(r for r in probe.leaked_records if r["name"] == parent)
        self.assertTrue(row.get("error"), "a leak with no reason cannot be triaged")

    def test_a_drain_that_deletes_everything_records_nothing(self):
        """Guards the other direction: this must not report leaks that did not happen."""
        ensure_root_territory()  # see _make_undeletable_territory (#516)
        doc = frappe.get_doc(
            {
                "doctype": "Territory",
                "territory_name": f"zzleak-solo-{self.suffix}",
                "parent_territory": "All Territories",
            }
        ).insert()
        frappe.db.commit()

        probe = _probe()
        probe._captured_inserts = [("Territory", doc.name)]
        probe._drain_captured_inserts()

        self.assertEqual([], list(probe.leaked_records))
        self.assertFalse(frappe.db.exists("Territory", doc.name))


class _FakeFactory:
    """Minimal stand-in for the factory the tracked drain reads from."""

    def __init__(self, created_documents=None, core_records=None):
        self.created_documents = created_documents or []
        self.core = None
        if core_records is not None:
            self.core = types.SimpleNamespace(created_records=core_records)


class DrainSkipsUndeletableByDesignTest(unittest.TestCase):
    """Doctypes whose controller refuses deletion must not be retried forever.

    `SEPA Operation Audit Log`, `SEPA Batch Upload Log` and `Mollie Audit Log`
    each raise unconditionally in `on_trash` ("compliance requirement"). No
    cleanup can ever remove them, so every teardown re-attempts the delete and
    re-reports the same record -- permanent noise that would be frozen into any
    leak baseline.

    The exemption set existed but was consulted by only ONE of the two drains
    (#328).
    """

    def test_the_tracked_drain_skips_an_exempt_doctype(self):
        """Behavioural: asserting the source merely mentions the set is not enough.

        An earlier version of this test checked `inspect.getsource(...)` for the
        constant's name. It passed with the fix fully reverted, because the name
        still appeared in a comment.
        """
        removed = []

        probe = _probe()
        probe.factory = _FakeFactory(
            created_documents=[
                {"doctype": "Mollie Audit Log", "name": "zz-audit", "priority": 5},
                {"doctype": "Customer", "name": "zz-cust", "priority": 3},
            ]
        )
        probe._remove_drained_record = lambda doctype, name: removed.append(doctype)

        probe._drain_tracked_documents()

        self.assertEqual(
            ["Customer"],
            removed,
            "a doctype whose controller refuses deletion must not be retried by the " "tracked drain either",
        )

    def test_ledger_derivatives_are_NOT_exempt(self):
        """They are force-deletable, and were only ever blocked by our own bug.

        Both are `is_submittable = 0` with `docstatus = 1`, so a cancel-first check
        that keys on docstatus alone tries to cancel them and fails. Exempting them
        would hide rows the drain can genuinely remove.
        """
        from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

        for doctype in ("GL Entry", "Payment Ledger Entry"):
            self.assertNotIn(doctype, EnhancedTestCase.DRAIN_EXEMPT_DOCTYPES)

    def test_the_unconditional_refusers_are_exempt(self):
        from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

        for doctype in (
            "SEPA Operation Audit Log",
            "SEPA Batch Upload Log",
            "Mollie Audit Log",
        ):
            self.assertIn(
                doctype,
                EnhancedTestCase.DRAIN_EXEMPT_DOCTYPES,
                f"{doctype} refuses deletion in its own controller; draining it can " f"never succeed",
            )


class SharedFixturesAreNotCapturedTest(unittest.TestCase):
    """Where a fixture is BUILT is the stable fact; which doctypes it touches is not.

    Exempting doctypes one at a time does not converge. Building
    TEST-Payment-Integration-Company was measured to insert 94 Accounts, 5
    Warehouses, 2 Cost Centers, the Company and a Property Setter; exempting Account
    and Company left Cost Center and Warehouse to fail the next CI run with "Could
    not find Row #1: Cost Center: Main - TPIC" (65 occurrences on one shard alone).

    So the marker goes where the shared fixture is built, and covers everything that
    build touches -- now and later.
    """

    def setUp(self):
        self.suffix = frappe.generate_hash(length=6)
        self.created = []

    def tearDown(self):
        for doctype, name in reversed(self.created):
            try:
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            except Exception:
                pass
        frappe.db.commit()

    def _territory(self, label):
        ensure_root_territory()  # see _make_undeletable_territory (#516)
        doc = frappe.get_doc(
            {
                "doctype": "Territory",
                "territory_name": f"zz{label}-{self.suffix}",
                "parent_territory": "All Territories",
                "is_group": 0,
            }
        ).insert()
        self.created.append(("Territory", doc.name))
        return doc

    def test_capture_ignores_inserts_made_while_suspended(self):
        """Both halves asserted: suspending must not switch capture off for good."""
        from verenigingen.tests.fixtures.enhanced_test_factory import suspend_insert_capture

        probe = _probe()
        probe._captured_inserts = []
        probe._install_insert_capture()
        try:
            with suspend_insert_capture():
                shared = self._territory("shared")
            own = self._territory("own")
        finally:
            probe._uninstall_insert_capture()

        captured = [name for _doctype, name in probe._captured_inserts]
        self.assertIn(own.name, captured, "capture must resume once the block exits")
        self.assertNotIn(
            shared.name,
            captured,
            "a row created while capture is suspended belongs to the shared fixture, "
            "not to the test that happened to trigger it",
        )

    def test_the_company_builder_runs_with_capture_suspended(self):
        """Asserts the builder BODY sees the flag set.

        Calling `get_eur_test_company` and checking that nothing was captured would
        pass for the wrong reason: on any site where the company already exists the
        helper short-circuits and inserts nothing at all.
        """
        from verenigingen.tests.fixtures import enhanced_test_factory as factory_module
        from verenigingen.tests.support import sepa_test_company as company_module

        seen = {}
        original = company_module._build_and_verify

        def spy(company_name):
            seen["suspended"] = factory_module._insert_capture_suspended
            return company_name

        company_module._build_and_verify = spy
        try:
            company_module._create_eur_test_company()
        finally:
            company_module._build_and_verify = original

        self.assertTrue(
            seen.get("suspended"),
            "the whole company build -- chart of accounts, warehouses, cost centers "
            "-- must run with insert capture suspended",
        )

    def test_shared_fixture_suspends_capture_and_restores_it(self):
        from verenigingen.tests.fixtures import enhanced_test_factory as factory_module

        seen = {}

        @factory_module.shared_fixture
        def helper():
            seen["suspended"] = factory_module._insert_capture_suspended
            return "value"

        self.assertEqual("value", helper(), "the decorator must not swallow the return")
        self.assertTrue(seen.get("suspended"))
        self.assertFalse(
            factory_module._insert_capture_suspended,
            "capture must be restored afterwards, or every later test in the process "
            "silently stops being cleaned up",
        )

    def test_the_shared_master_helpers_are_declared_shared(self):
        """The accounting masters whose loss was actually observed in CI.

        Each of these is get-or-created once per site and then depended on by every
        later test: the company's income accounts (35x "no is_group Income account"),
        its cost centers (65x "Could not find Row #1: Cost Center: Main - TPIC") and
        its bank account ("no is_group Bank account").
        """
        for name in (
            "_get_or_create_income_account",
            "_get_or_create_cost_center",
            "_ensure_test_bank_account",
            "_ensure_company_chart_of_accounts",
            "_ensure_company_cost_center",
            "_ensure_company_defaults",
            "_ensure_board_approver_role",
        ):
            method = getattr(EnhancedTestCase, name)
            self.assertTrue(
                hasattr(method, "__wrapped__"),
                f"{name} creates shared master data and must be @shared_fixture, or "
                f"the captured-insert drain will claim its rows for one test",
            )

    def test_the_webhook_service_user_fixture_is_declared_shared(self):
        """It creates a User and Has Role rows lazily from inside a test; undeclared, the drain
        deletes them at that test's teardown and the setting names a user that is gone."""
        from verenigingen.tests.support import webhook_service_user

        self.assertTrue(hasattr(webhook_service_user.ensure_webhook_service_user, "__wrapped__"))

    def test_the_shared_module_level_fixture_builders_are_declared_shared(self):
        """Shared master data is not always built from an EnhancedTestCase method.

        ``ensure_mollie_reversal_accounts`` get-or-creates a bank Account, a Bank, a
        Bank Account and a Mode of Payment, and then **commits** a
        ``Mollie Settings.mollie_clearing_account`` write pointing at them. The
        commit survives teardown; without ``@shared_fixture`` the rows do not. That
        combination is worse than no fixture at all -- the next co-tenant in the
        shard inherits settings pointing at a Bank Account that has been deleted.
        """
        from verenigingen.verenigingen_payments.mollie.tests import mollie_test_helper

        for name in ("ensure_mollie_reversal_accounts",):
            func = getattr(mollie_test_helper, name)
            self.assertTrue(
                hasattr(func, "__wrapped__"),
                f"{name} creates shared master data and must be @shared_fixture, or "
                f"the captured-insert drain will claim its rows for one test while the "
                f"settings pointing at them survive",
            )

        # #2766: the stored exchange rates every test relies on, built in the factory
        # module. Losing them to the drain puts the live-fetch refusal back.
        from verenigingen.tests.fixtures import enhanced_test_factory as factory_module

        self.assertTrue(
            hasattr(factory_module.ensure_test_exchange_rates, "__wrapped__"),
            "ensure_test_exchange_rates creates shared master data and must be @shared_fixture",
        )

    def test_the_second_eur_test_company_builder_is_declared_shared(self):
        """`_create_second_eur_test_company` builds a Company and ~90 Accounts lazily from
        inside a test body (#4500); undeclared, the captured-insert drain deletes them at
        that test's teardown and every later company-mismatch control loses its second
        company. Same identity check as `ensure_test_region`: SOME wrapper is not enough."""
        from verenigingen.tests.fixtures import enhanced_test_factory as factory_module
        from verenigingen.tests.support import eboekhouden_test_accounts

        builder = eboekhouden_test_accounts._create_second_eur_test_company
        self.assertTrue(hasattr(builder, "__wrapped__"))
        self.assertIs(builder.__code__, factory_module.shared_fixture(lambda: None).__code__)

    def test_the_shared_mollie_account_helper_is_declared_shared(self):
        """`ensure_mollie_gl_accounts` creates Accounts and a Bank Account.

        Those are site-owned master data: without `@shared_fixture` the
        captured-insert drain claims them for whichever test called first and
        deletes them at that test's teardown, and every later class needing a
        Mollie configuration then fails in setUp. The six helpers enforced above
        are methods ON `EnhancedTestCase`; this one is a module-level function, so
        it is not covered by that check and needs its own.
        """
        from verenigingen.tests.fixtures.mollie_account_fixtures import ensure_mollie_gl_accounts

        self.assertTrue(
            hasattr(ensure_mollie_gl_accounts, "__wrapped__"),
            "ensure_mollie_gl_accounts creates shared master data and must be @shared_fixture",
        )

    def test_the_shared_region_helper_is_declared_shared(self):
        """`ensure_test_region` owns the single "test-region" docname (#406).

        Seventeen call sites resolve it, and on `test_site_5` 225 Chapters link to
        it. Built lazily from inside whichever test calls first, so without
        `@shared_fixture` the captured-insert drain claims it for that one test and
        deletes it at that test's teardown -- and every later class whose chapter
        names it then fails link validation, not merely the region lookup. Module
        level, so the six-method check above does not cover it.
        """
        from verenigingen.tests.fixtures import enhanced_test_factory as factory_module
        from verenigingen.tests.fixtures.region_fixtures import ensure_test_region

        # `hasattr(f, "__wrapped__")` -- what the six sibling checks assert -- only
        # says SOME functools.wraps decorator is applied, which `lru_cache` and any
        # local decorator satisfy too. Compare the wrapper's code object with a
        # freshly built `shared_fixture` wrapper instead: that is identity with THIS
        # decorator, and it is what the six should have asserted.
        self.assertTrue(
            hasattr(ensure_test_region, "__wrapped__"),
            "ensure_test_region creates shared master data and must be @shared_fixture",
        )
        self.assertIs(
            ensure_test_region.__code__,
            factory_module.shared_fixture(lambda: None).__code__,
            "ensure_test_region must be wrapped by @shared_fixture specifically, not "
            "merely by something that sets __wrapped__",
        )

    def test_the_mode_of_payment_helpers_are_declared_shared(self):
        """`_ensure_mode_of_payment`: 6 copies (#1010), NONE decorated on develop.

        `Mode of Payment` is site-wide master data (`frappe.db.exists("Mode of
        Payment", name)`, no company scope), built lazily from inside test
        bodies -- five of the six are called from a test method or a helper a
        test method calls (`_make_mapping`, `_make_donation`,
        `_make_paid_donation`, `setUp`); the sixth (`test_payment_mapping_
        coverage.py`) is called from BOTH `setUpClass` (safe) and a test body
        (`_make_mapping`, `test_receivable_mapping_can_be_saved` -- the
        dangerous side of the #328/#330 boundary). Without `@shared_fixture`
        the captured-insert drain claims the row for whichever test calls it
        first and deletes it at that test's own teardown, taking the master
        away from every later class in the shard that needs it.

        The static AST guard (`_divergent_shared_fixture_copies` below) is
        blind to this family for three independent reasons, verified by
        reading its source rather than assumed:

        1. No copy carries `@shared_fixture` yet, so the class-method
           population's trigger ("some OTHER copy is already decorated") never
           fires -- there is nothing to compare against.
        2. Five of the six key `frappe.db.exists("Mode of Payment", name)` on
           a caller-supplied PARAMETER, not a literal `identity_literal` can
           resolve from within the function body. This only matters for the
           module-level population, since class methods are matched by name
           alone (no identity check at all) -- but see point 3.
        3. Five of the six are class METHODS and one is a module-level
           function; the guard deliberately keeps those as two separate
           populations (#993), so they never compare against each other even
           once one is decorated.

        `hasattr(fn, "__wrapped__")` alone (what the six `EnhancedTestCase`
        helpers above assert) only proves SOME `functools.wraps`-based
        decorator was applied -- not this one specifically (a finding from
        #1005's review). Compare the wrapped callable's `__code__` against a
        fresh `shared_fixture` closure instead, exactly as
        `test_the_shared_region_helper_is_declared_shared` above does; that is
        identity with this decorator, not merely its shape.
        """
        from verenigingen.tests.fixtures import enhanced_test_factory as factory_module

        exemplar_code = factory_module.shared_fixture(lambda: None).__code__

        from verenigingen.tests.e_boekhouden import test_payment_mapping_coverage
        from verenigingen.verenigingen.doctype.donation import test_donation, test_donation_coverage
        from verenigingen.verenigingen.doctype.donation_campaign import (
            test_donation_campaign_coverage,
        )
        from verenigingen.verenigingen_payments.ing_checkout.tests import test_transaction_service
        from verenigingen.verenigingen_payments.mollie.tests import test_webhook_wrapper_unified_sweep

        targets = [
            ("test_payment_mapping_coverage._ensure_mode_of_payment", test_payment_mapping_coverage._ensure_mode_of_payment),
            (
                "WrapperSweepBase._ensure_mode_of_payment",
                test_webhook_wrapper_unified_sweep.WrapperSweepBase._ensure_mode_of_payment,
            ),
            (
                "TestCreatePaymentEntryWithInvoice._ensure_mode_of_payment",
                test_transaction_service.TestCreatePaymentEntryWithInvoice._ensure_mode_of_payment,
            ),
            (
                "TestDonationCoverage._ensure_mode_of_payment",
                test_donation_coverage.TestDonationCoverage._ensure_mode_of_payment,
            ),
            ("TestDonation._ensure_mode_of_payment", test_donation.TestDonation._ensure_mode_of_payment),
            (
                "TestDonationCampaignCoverage._ensure_mode_of_payment",
                test_donation_campaign_coverage.TestDonationCampaignCoverage._ensure_mode_of_payment,
            ),
        ]

        self.assertEqual(6, len(targets), "recount before trusting this list -- #1010 corrected a prior singleton claim")

        for label, fn in targets:
            self.assertTrue(
                hasattr(fn, "__wrapped__"),
                f"{label} creates shared master data (Mode of Payment) and must be "
                f"@shared_fixture, or the captured-insert drain will claim its row "
                f"for whichever test calls it first",
            )
            self.assertIs(
                fn.__code__,
                exemplar_code,
                f"{label} must be wrapped by @shared_fixture specifically, not merely "
                f"by something that sets __wrapped__",
            )

    def test_the_1026_shared_master_helpers_are_declared_shared(self):
        """#1026: 42 more `_ensure_*`/`_persist_*` copies shared #1010's shape.

        #1026 recounted #1010's own "not established: whether roughly two dozen
        other undecorated helpers share this shape" note into an AST sweep of 62
        candidates, 42 of which were undecorated, inserted unconditionally, and
        reached `EnhancedTestCase`. Of those 42, 14 turned out to be a FALSE
        POSITIVE for this fix (see below) and are deliberately NOT in `targets`;
        the other 28 build genuinely shared, no-company-scope master data (Role,
        Chapter Role, Team Role, Item Group, Membership Type, Expense Category,
        Company) keyed on a literal the call sites confirm is fixed, not
        per-test-unique -- exactly #1010's Mode of Payment shape, just a
        different doctype each time.

        Two more populations are folded in here because the by-name guard right
        below (`_divergent_shared_fixture_copies`) matches class METHODS purely
        by NAME, with no identity check -- so decorating any one copy of a
        method family forces every reachable, inserting, undecorated sibling
        into scope too, or this file's OWN
        `test_no_shared_fixture_helper_is_decorated_in_one_copy_and_not_its_clone`
        goes red:

        * 5 more `_ensure_chapter_role` copies the issue's sweep MISSED, because
          their identity is a hardcoded literal inside the function body, not a
          caller parameter -- outside the "identity is a parameter" shape the
          issue searched for, but the exact same danger (a #973-shape
          same-name-drags-in-siblings dynamic actually observed live: found only
          by extending this test, not by re-reading the issue).
        * 4 more `_persist_company` classmethod copies (`cls.COMPANY`/`cls.ABBR`
          class attributes rather than explicit args) -- CLAUDE.md's own #394
          precedent ("two copies fixed, a third missed -- eight total") applies
          here almost verbatim.

        NOT included, and why (the false-positive class, so a future sweep does
        not re-flag these): 14 `_ensure_user`/`_ensure_member_user` copies whose
        identity is a per-test email built from `frappe.generate_hash()` or a
        microsecond timestamp -- reading their call sites (not just the AST
        shape) shows no two tests, classes or shard co-tenants ever collide on
        the same address, so the row SHOULD be torn down at that one test's
        teardown; `@shared_fixture` there would convert correct cleanup into a
        LEAK (the exact inverse risk this fix has to watch for).

        Also NOT `@shared_fixture` here despite reaching this same danger:
        `_persist_customer`/`_persist_supplier` in test_payment_entry_handler.py
        (see that file for why -- a same-named module-level sibling with an
        equally unresolvable identity would flag the pairing as "unresolved" on
        `test_the_real_tree_has_no_shared_fixture_with_an_unresolvable_identity`
        below). Wrapped in `suspend_insert_capture()` instead, which fixes the
        same underlying #328/#330 drain bug without touching either guard.

        UPDATE (#1073 independent review): `@shared_fixture` only flips
        `_insert_capture_suspended`, which is consulted in exactly one place
        (the CAPTURED-INSERT drain). It has ZERO effect on the separate
        TRACKED drain (`_drain_tracked_documents`, which runs BEFORE the
        captured-insert drain in `tearDown()` and deletes anything tracked at
        a non-negative priority unconditionally), on `self.addCleanup(...)`,
        or on a hand-rolled `tearDown()` force-delete loop. Six of the
        originally-35 decorated targets ALSO registered their row with one of
        those, making the decoration a no-op for them -- confirmed by reading
        `_drain_tracked_documents` (it never checks the suspend flag) and
        empirically (`test_member_account_coverage_supplement.py` ran 28/28
        green while its "shared" Team Roles were gone from the DB afterward).
        A 7th instance (`test_department_hierarchy.py`, `_track_test_document`
        at `priority=3`) was found the same way, missed by a plain
        `track_doc(`/`addCleanup(` grep because that helper's name doesn't
        contain either substring.

        Of those 7: 6 were downgraded to NOT `@shared_fixture` (their identity
        is per-test/per-file-unique, confirmed by grep showing no other file
        depends on the literal surviving) and wrapped in
        `suspend_insert_capture()` purely so the by-name guard below does not
        flag them against their genuinely-shared same-named siblings -- this
        changes no observable behaviour, since `track_doc`/`addCleanup`/the
        `tearDown()` loop already deletes the row regardless. ONE
        (`test_sales_invoice_account_handler.py::_ensure_item_group`) turned
        out to be genuinely needed -- `test_verenigingen_settings.py` creates
        an Item with `item_group="Membership"` directly, with no
        Item-Group-creation step of its own, so it depends on this row
        surviving -- and was ACTUALLY fixed by removing it from the
        `self._tracked` list, not merely re-decorated; see
        `ItemGroupSurvivesTheTrackedDrainTest` below for the RED/GREEN proof.
        29 targets remain here, down from 35.
        """
        from verenigingen.events.subscribers import test_chapter_subscribers
        from verenigingen.services.billing import test_sales_invoice_account_handler
        from verenigingen.services.document import test_document_portal_service
        from verenigingen.tests.backend.comprehensive import test_doctype_validation
        from verenigingen.tests.backend.portal import (
            test_page_chapter_dashboard,
            test_page_member_portal_coverage,
            test_page_volunteer_skills,
        )
        from verenigingen.tests.chapter import test_chapter_board_lifecycle_notifications
        from verenigingen.tests.e_boekhouden import (
            test_cleanup_utils_sweep,
            test_coa_import,
            test_coa_import_sweep,
            test_enhanced_migration_coverage,
            test_invoice_helpers,
            test_invoice_helpers_coverage,
            test_migration_audit_trail,
            test_migration_controller_accounts_coverage,
            test_migration_error_recovery,
            test_migration_transaction_safety,
            test_tegenrekening_mapper_coverage,
        )
        from verenigingen.tests.fixtures import enhanced_test_factory as factory_module
        from verenigingen.tests.integration import test_payment_processing_api_integration
        from verenigingen.tests.repositories import test_dues_schedule_repository
        from verenigingen.tests.security import test_secure_operations_coverage
        from verenigingen.tests.services import (
            test_chapter_board_chapters,
            test_chapter_permission_service_integration,
        )

        exemplar_code = factory_module.shared_fixture(lambda: None).__code__

        targets = [
            (
                "test_chapter_subscribers.TestChapterSubscribers._ensure_role",
                test_chapter_subscribers.TestChapterSubscribers._ensure_role,
            ),
            (
                "test_chapter_subscribers.TestChapterSubscribers._ensure_chapter_role",
                test_chapter_subscribers.TestChapterSubscribers._ensure_chapter_role,
            ),
            (
                "test_sales_invoice_account_handler.TestSalesInvoiceAccountHandler._ensure_item_group",
                test_sales_invoice_account_handler.TestSalesInvoiceAccountHandler._ensure_item_group,
            ),
            (
                "test_doctype_validation.TestDoctypeValidationComprehensive._ensure_membership_type",
                test_doctype_validation.TestDoctypeValidationComprehensive._ensure_membership_type,
            ),
            (
                "test_page_chapter_dashboard.TestPageChapterDashboard._ensure_chapter_role",
                test_page_chapter_dashboard.TestPageChapterDashboard._ensure_chapter_role,
            ),
            (
                "test_page_volunteer_skills.TestVolunteerSkillsPage._ensure_chapter_role",
                test_page_volunteer_skills.TestVolunteerSkillsPage._ensure_chapter_role,
            ),
            (
                "test_chapter_board_chapters.TestGetUserBoardChapters._ensure_chapter_role",
                test_chapter_board_chapters.TestGetUserBoardChapters._ensure_chapter_role,
            ),
            (
                "test_chapter_permission_service_integration.TestChapterPermissionServiceIntegration._ensure_chapter_role",
                test_chapter_permission_service_integration.TestChapterPermissionServiceIntegration._ensure_chapter_role,
            ),
            (
                "test_page_member_portal_coverage.TestMemberPortalPage._ensure_chapter_role",
                test_page_member_portal_coverage.TestMemberPortalPage._ensure_chapter_role,
            ),
            (
                "test_chapter_board_lifecycle_notifications.TestChapterBoardLifecycleNotifications._ensure_chapter_role",
                test_chapter_board_lifecycle_notifications.TestChapterBoardLifecycleNotifications._ensure_chapter_role,
            ),
            (
                "test_document_portal_service.TestDocumentPortalService._ensure_chapter_role",
                test_document_portal_service.TestDocumentPortalService._ensure_chapter_role,
            ),
            (
                "test_tegenrekening_mapper_coverage.TestSmartItemResolution._ensure_item_group",
                test_tegenrekening_mapper_coverage.TestSmartItemResolution._ensure_item_group,
            ),
            (
                "test_tegenrekening_mapper_coverage.TestCreateInvoiceLine._ensure_item_group",
                test_tegenrekening_mapper_coverage.TestCreateInvoiceLine._ensure_item_group,
            ),
            (
                "test_payment_processing_api_integration.TestPaymentProcessingAPISecurityIntegration._ensure_role",
                test_payment_processing_api_integration.TestPaymentProcessingAPISecurityIntegration._ensure_role,
            ),
            (
                "test_dues_schedule_repository._ensure_named_membership_type",
                test_dues_schedule_repository._ensure_named_membership_type,
            ),
            (
                "test_secure_operations_coverage.TestSecureOperationsCoverage._ensure_role",
                test_secure_operations_coverage.TestSecureOperationsCoverage._ensure_role,
            ),
            (
                "test_cleanup_utils_sweep._SweepBase._persist_company",
                test_cleanup_utils_sweep._SweepBase._persist_company,
            ),
            (
                "test_migration_controller_accounts_coverage.TestMigrationControllerAccounts._persist_company",
                test_migration_controller_accounts_coverage.TestMigrationControllerAccounts._persist_company,
            ),
            (
                "test_coa_import._BankFlowBase._persist_company",
                test_coa_import._BankFlowBase._persist_company,
            ),
            (
                "test_invoice_helpers_coverage._TaxFixtureBase._persist_company",
                test_invoice_helpers_coverage._TaxFixtureBase._persist_company,
            ),
            (
                "test_coa_import_sweep._CoaSweepBase._persist_company",
                test_coa_import_sweep._CoaSweepBase._persist_company,
            ),
            (
                "test_invoice_helpers._AccountFixtureBase._persist_company",
                test_invoice_helpers._AccountFixtureBase._persist_company,
            ),
            (
                "test_migration_audit_trail._persist_company",
                test_migration_audit_trail._persist_company,
            ),
            (
                "test_migration_error_recovery._persist_company",
                test_migration_error_recovery._persist_company,
            ),
            (
                "test_migration_transaction_safety._persist_company",
                test_migration_transaction_safety._persist_company,
            ),
            (
                "test_enhanced_migration_coverage._persist_eur_company",
                test_enhanced_migration_coverage._persist_eur_company,
            ),
            (
                "test_invoice_helpers.TestGetTaxAccountSuccess._persist_named_account",
                test_invoice_helpers.TestGetTaxAccountSuccess._persist_named_account,
            ),
        ]

        self.assertEqual(
            27,
            len(targets),
            "recount before trusting this list -- was 35, then 29 after #1073's "
            "review round found 6 @shared_fixture no-ops (plus a 7th its "
            "track_doc(/addCleanup( grep missed), then 27 after round 3's AST "
            "sweep (see GENUINELY_SHARED_TARGET_NAMES below) found 2 MORE "
            "no-ops this enumeration test itself could not see -- see the "
            "docstring above",
        )

        for label, fn in targets:
            self.assertTrue(
                hasattr(fn, "__wrapped__"),
                f"{label} creates shared master data and must be @shared_fixture, or "
                f"the captured-insert drain will claim its row for whichever test "
                f"calls it first",
            )
            self.assertIs(
                fn.__code__,
                exemplar_code,
                f"{label} must be wrapped by @shared_fixture specifically, not merely "
                f"by something that sets __wrapped__",
            )

    def test_no_shared_fixture_target_races_a_competing_cleanup_mechanism(self):
        """Closes the class #1073's own review process under-counted THREE times.

        `@shared_fixture` only flips `_insert_capture_suspended`, consulted in
        exactly one place -- the CAPTURED-INSERT drain. It has ZERO effect on
        the TRACKED drain (`_drain_tracked_documents`, which runs BEFORE the
        captured-insert drain in `tearDown()` and deletes anything tracked at
        a non-negative priority unconditionally), on `addCleanup(...)`, or on
        a hand-rolled `tearDown()` force-delete loop. A helper decorated
        `@shared_fixture` that ALSO registers its row with one of those is
        exposed to #1026/#330 exactly as if undecorated.

        This was found three times by HAND, each time under-counting:
        the original #1026 PR missed 6 sites entirely; round 2's self-review
        found a 7th only because the reviewer named `_track_test_document`
        explicitly; round 3's independent review then AST-swept the
        REMAINING targets (not just the ones already suspected) and found 2
        more. A fixed list of wrapper names inspected by a human keeps
        missing whichever wrapper -- or file -- nobody thought to check next.

        So this walks the WHOLE TREE for every `@shared_fixture`-decorated
        function -- not a maintained list of "the ones we already fixed" --
        and checks each one's body against every known entry point into
        either competing mechanism:

        * `track_document`/`_track_test_document` are the only two that
          expose a `priority` kwarg; a literal `-1` there is the ONE
          documented way to make `@shared_fixture` and the tracked drain
          complementary (CLAUDE.md's caveat), so those are flagged only when
          priority is NOT `-1`.
        * `track_doc` (both definitions -- `tests/utils/base.py`'s takes
          `depends_on`, `EnhancedTestCase`'s own at
          `enhanced_test_factory.py:5859` forwards to `track_document()`
          with NO priority argument at all, so it can never reach -1),
          `track_record`/`_track_record`/`track_test_record`, and
          `addCleanup` have no priority escape whatsoever and are ALWAYS
          flagged when found in a `@shared_fixture` body.
        * A bespoke tracked-list shape (`self.X.append(...)` inside the
          fixture, with the SAME class's `tearDown()` iterating `self.X` and
          calling `delete_doc` unconditionally) -- the exact shape
          `_ensure_item_group` had before #1073 removed it from
          `self._tracked`.

        Indirection (#1086): a helper the fixture calls (`self.<name>(...)` in
        the same class, or a plain module-level function) is read ONE hop deep
        with the same checks. Two hops (a wrapper around a wrapper) and helpers
        in other classes/modules are NOT resolved; that is a documented limit.

        `suspend_insert_capture()` is deliberately NOT treated as a fix for
        any of these: it only affects the captured-insert drain, which has
        nothing to do with why these mechanisms delete the row.
        """
        findings = self._shared_fixture_tracked_drain_races()
        self.assertEqual(
            [],
            findings,
            "these @shared_fixture helpers ALSO register their row with an "
            "unconditional competing cleanup mechanism (the tracked drain, "
            "addCleanup, or a bespoke tearDown force-delete loop), making "
            "@shared_fixture a no-op -- the row is exposed to #1026/#330 "
            "exactly as if undecorated:\n  " + "\n  ".join(findings),
        )

    def _shared_fixture_tracked_drain_races(self, root=None):
        """The AST walk behind the test above. See its docstring for why."""
        import ast

        if root is None:
            import verenigingen

            root = pathlib.Path(verenigingen.__file__).parent

        no_escape = {"track_doc", "track_record", "_track_record", "track_test_record", "addCleanup"}
        priority_aware = {"track_document", "_track_test_document"}

        def is_shared(fn):
            return any(
                (d.attr if isinstance(d, ast.Attribute) else getattr(d, "id", None))
                == "shared_fixture"
                for d in fn.decorator_list
            )

        def is_minus_one(node):
            return (
                isinstance(node, ast.UnaryOp)
                and isinstance(node.op, ast.USub)
                and isinstance(node.operand, ast.Constant)
                and node.operand.value == 1
            )

        def priority_is_minus_one(call):
            for kw in call.keywords:
                if kw.arg == "priority":
                    return is_minus_one(kw.value)
            # positional form: track_document(doctype, name, priority)
            if len(call.args) >= 3:
                return is_minus_one(call.args[2])
            return False

        def appended_self_attrs(fn):
            """Attribute names this function does `self.<name>.append(...)` on."""
            names = set()
            for n in ast.walk(fn):
                if (
                    isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "append"
                    and isinstance(n.func.value, ast.Attribute)
                    and isinstance(n.func.value.value, ast.Name)
                    and n.func.value.value.id == "self"
                ):
                    names.add(n.func.value.attr)
            return names

        def teardown_force_deletes(cls_node, attr_name):
            for item in cls_node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "tearDown":
                    reads_attr = any(
                        isinstance(n, ast.Attribute)
                        and n.attr == attr_name
                        and isinstance(n.value, ast.Name)
                        and n.value.id == "self"
                        for n in ast.walk(item)
                    )
                    calls_delete = any(
                        isinstance(n, ast.Call)
                        and isinstance(n.func, ast.Attribute)
                        and n.func.attr == "delete_doc"
                        for n in ast.walk(item)
                    )
                    if reads_attr and calls_delete:
                        return True
            return False

        def check_body(fn, label, findings, helpers=None):
            for n in ast.walk(fn):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                    attr = n.func.attr
                    if attr in no_escape:
                        findings.append(
                            f"{label}: calls .{attr}(...) -- no priority escape exists "
                            f"for this method, always races the tracked drain / addCleanup"
                        )
                    elif attr in priority_aware and not priority_is_minus_one(n):
                        findings.append(
                            f"{label}: calls .{attr}(...) at a non -1 priority -- the "
                            f"tracked drain deletes this row regardless of @shared_fixture"
                        )
            # One hop (#1086): a same-class / same-module helper the fixture
            # calls is read with the DIRECT check only, so a wrapper around a
            # tracker is seen but a wrapper around a wrapper is not.
            for helper_name, helper in (helpers or {}).items():
                if helper is not fn and not is_shared(helper) and helper_name in names_called_by(fn):
                    hop = []
                    check_body(helper, f"{label} via {helper_name}()", hop)
                    findings.extend(hop)

        def names_called_by(fn):
            names = set()
            for n in ast.walk(fn):
                if isinstance(n, ast.Call):
                    f = n.func
                    if isinstance(f, ast.Name):
                        names.add(f.id)
                    elif (
                        isinstance(f, ast.Attribute)
                        and isinstance(f.value, ast.Name)
                        and f.value.id == "self"
                    ):
                        names.add(f.attr)
            return names

        findings = []
        for path in sorted(root.rglob("*.py")):
            try:
                tree = ast.parse(path.read_text(), filename=str(path))
            except (SyntaxError, UnicodeDecodeError):
                continue
            rel = path.relative_to(root.parent)
            module_fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
            for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
                helpers = dict(module_fns)
                helpers.update({n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)})
                for fn in cls.body:
                    if not (isinstance(fn, ast.FunctionDef) and is_shared(fn)):
                        continue
                    label = f"{rel}:{fn.lineno} ({cls.name}.{fn.name})"
                    check_body(fn, label, findings, helpers)
                    for attr_name in appended_self_attrs(fn):
                        if teardown_force_deletes(cls, attr_name):
                            findings.append(
                                f"{label}: appends to self.{attr_name}, force-deleted "
                                f"unconditionally in {cls.name}.tearDown() independent "
                                f"of both drains"
                            )
            for fn in tree.body:
                if isinstance(fn, ast.FunctionDef) and is_shared(fn):
                    label = f"{rel}:{fn.lineno} (<module> {fn.name})"
                    check_body(fn, label, findings, module_fns)
        return findings

    def _indirection_probe_races(self, source):
        """Run the competing-cleanup walk over one planted module (#1086)."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(root, "probe_module.py", source)
            return self._shared_fixture_tracked_drain_races(root=root)

    @staticmethod
    def _indirection_probe_source(helper_body, chain_body=None):
        """A `@shared_fixture` method that reaches `helper_body` through `self._helper`.

        `chain_body`, when given, is a SECOND helper `_helper` calls, so the
        tracker sits two hops from the fixture.
        """
        chain = ""
        if chain_body is not None:
            chain = f"    def _deep_helper(self, doctype, name):\n        {chain_body}\n\n"
        return (
            "from verenigingen.tests.fixtures.enhanced_test_factory import (\n"
            "    EnhancedTestCase,\n"
            "    shared_fixture,\n"
            ")\n\n\n"
            "class TestProbe(EnhancedTestCase):\n"
            f"{chain}"
            "    def _helper(self, doctype, name):\n"
            f"        {helper_body}\n\n"
            "    @shared_fixture\n"
            "    def _ensure_thing(self):\n"
            '        self._helper("Item Group", "Probe")\n'
        )

    def test_competing_cleanup_guard_sees_a_one_hop_same_class_indirection(self):
        """#1086 RED: the tracker is reached through `self._helper(...)`.

        Before the fix the walk matched call-site names inside the
        `@shared_fixture` body only, so a one-line wrapper hid `track_doc` and
        this planted module produced zero findings.
        """
        findings = self._indirection_probe_races(
            self._indirection_probe_source("self.track_doc(doctype, name)")
        )
        self.assertEqual(1, len(findings), findings)
        self.assertIn("_ensure_thing", findings[0])
        self.assertIn("_helper", findings[0])

    def test_competing_cleanup_guard_sees_a_one_hop_module_function_indirection(self):
        findings = self._indirection_probe_races(
            "from verenigingen.tests.fixtures.enhanced_test_factory import (\n"
            "    EnhancedTestCase,\n"
            "    shared_fixture,\n"
            ")\n\n\n"
            "def _register_row(test, doctype, name):\n"
            "    test.addCleanup(lambda: None)\n\n\n"
            "class TestProbe(EnhancedTestCase):\n"
            "    @shared_fixture\n"
            "    def _ensure_thing(self):\n"
            '        _register_row(self, "Item Group", "Probe")\n'
        )
        self.assertEqual(1, len(findings), findings)
        self.assertIn("_register_row", findings[0])

    def test_competing_cleanup_guard_ignores_a_separate_helper_that_tracks_nothing(self):
        """Control: a helper the fixture calls that registers no cleanup passes.

        Guards against "treat every called helper as competing".
        """
        findings = self._indirection_probe_races(
            self._indirection_probe_source("return frappe.db.exists(doctype, name)")
        )
        self.assertEqual([], findings)

    def test_competing_cleanup_guard_accepts_a_helper_tracking_at_priority_minus_one(self):
        """Control: the documented-safe `priority=-1` stays safe through a wrapper."""
        findings = self._indirection_probe_races(
            self._indirection_probe_source("self.track_document(doctype, name, priority=-1)")
        )
        self.assertEqual([], findings)

    def test_competing_cleanup_guard_resolves_exactly_one_hop(self):
        """Documented limit: a tracker two hops away is NOT resolved.

        Pins the boundary so a future change to multi-hop is a deliberate one.
        """
        findings = self._indirection_probe_races(
            self._indirection_probe_source(
                "self._deep_helper(doctype, name)",
                chain_body="self.track_doc(doctype, name)",
            )
        )
        self.assertEqual([], findings)

    def test_no_shared_fixture_helper_is_decorated_in_one_copy_and_not_its_clone(self):
        """A helper family must not disagree with itself about being shared.

        `test_the_shared_master_helpers_are_declared_shared` above enforces six
        names ON `EnhancedTestCase`, so a helper copied into a test module is not
        covered by it at all. That is how #444 happened: three Mollie/donation
        account helpers existed in three modules, `@shared_fixture` in ONE of them,
        and whichever module ran first decided whether the accounts survived.

        Measured on a purged `test_site_4` with the fixtures deleted first (a run
        with them already present proves nothing -- they were never captured
        inserts, so the drain never touched them):

        ==============================================  ==========  ==============
        module                                          decorated?  after the run
        ==============================================  ==========  ==============
        test_donation_subscription_activation           no          all three GONE
        test_recurring_donation_charge                  yes         all three kept
        ==============================================  ==========  ==============

        Both were green. The decorator was the only difference.

        Deliberately narrow, so that it stays at zero and stays believable. A copy
        is only flagged when ALL of these hold:

        * some other copy of the same private helper name is WITH the decorator --
          i.e. the fix landed once and its clone was missed;
        * this copy actually calls `.insert(`, so there are rows to claim;
        * it does not build them under `suspend_insert_capture()` instead;
        * it is actually reachable through the captured-insert hook -- for a class
          METHOD, that its class reaches `EnhancedTestCase` (the only base that
          installs the hook; `VereningingenTestCase` is a SIBLING of it, not a
          subclass, so an undecorated helper there is exposed to nothing -- two of
          the six raw name-divergences on develop were that); for a MODULE-LEVEL
          function (#989 -- three `_persist_eur_company` copies, only one
          decorated, none of them a class method so this check could not even look
          at them), that some class DEFINED IN THE SAME MODULE reaches
          `EnhancedTestCase`;
        * for a module-level function specifically, that it builds the SAME
          identity -- the literal doc-name passed to its `frappe.db.exists(...)`
          call -- as the decorated exemplar. Module-level helpers coincidentally
          share a name far more often than class methods do: #989 alone measured
          seven other `_persist_eur_company` definitions building five entirely
          different companies. Matching by name alone would flag all of them, which
          is the "a third was two unrelated methods that merely share a name" trap
          recurring one level up -- see `identity_literal` below.
        """
        flagged = self._divergent_shared_fixture_copies()
        self.assertEqual(
            [],
            flagged,
            "these helpers are @shared_fixture in one module and undecorated in "
            "another that inserts rows into a drained class:\n  "
            + "\n  ".join(flagged),
        )

    def _write_fixture_module(self, root, relpath, source):
        path = root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        return path

    def _module_level_probe_source(
        self,
        fn_name,
        decorated,
        identity=None,
        insert_line=None,
        class_name="TestFoo",
        identity_stmt=None,
        module_preamble="",
    ):
        """A minimal test module shaped like the #989 trio.

        Just enough AST for the walk in `_divergent_shared_fixture_copies` to see:
        an import that resolves to `EnhancedTestCase` (so the module-scope
        reachability check fires without needing the real class defined anywhere),
        a module-level get-or-create helper following the same
        `frappe.db.exists("Company", name)` shape the real fixtures use, and a
        class that calls it from `setUpClass`.

        `identity` produces the default ``name = "<identity>"`` bare-literal
        statement. `identity_stmt` overrides it with an arbitrary statement (a
        module-constant reference, an f-string, a `+` concatenation -- #995's
        three added shapes), and `module_preamble` supplies module-scope source
        (e.g. a ``COMPANY_NAME = "..."`` constant) inserted before the function.
        """
        decorator = "@shared_fixture\n" if decorated else ""
        body = insert_line or "    doc.insert(ignore_permissions=True)\n"
        name_stmt = identity_stmt or f'    name = "{identity}"\n'
        return (
            "from verenigingen.tests.fixtures.enhanced_test_factory import (\n"
            "    EnhancedTestCase,\n"
            "    shared_fixture,\n"
            ")\n\n\n"
            f"{module_preamble}"
            f"{decorator}def {fn_name}():\n"
            f"{name_stmt}"
            '    if frappe.db.exists("Company", name):\n'
            "        return name\n"
            '    doc = frappe.new_doc("Company")\n'
            f"{body}"
            "    return name\n\n\n"
            f"class {class_name}(EnhancedTestCase):\n"
            "    @classmethod\n"
            "    def setUpClass(cls):\n"
            f"        cls.company = {fn_name}()\n"
        )

    def test_extended_guard_flags_a_module_level_clone(self):
        """RED-then-GREEN control 1: the guard fires on a module-level divergence.

        Two modules define the same-named, same-identity helper; only one carries
        `@shared_fixture`. This is the #989 shape reduced to its minimum -- no real
        `EnhancedTestCase` or `frappe` import needed, since the walk resolves
        reachability from the `ast.ImportFrom` shape alone.

        NOTE (found in #993's review): both copies here share the SAME identity
        literal, so this test does not by itself discriminate identity-aware
        matching from name-only matching -- it still passes with identity
        resolution mutated away entirely, since a name match alone also flags this
        pair. It proves the guard reaches and flags a module-level clone at all.
        `test_extended_guard_ignores_a_same_named_unrelated_module_level_helper`
        below is the one that discriminates identity-matching specifically (a
        name-only guard would wrongly flag it); the #995 shape-specific tests
        further down pair each new positive control with its own negative control
        for the same reason.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(
                root,
                "decorated_module.py",
                self._module_level_probe_source("_persist_thing", decorated=True, identity="Foo Co"),
            )
            self._write_fixture_module(
                root,
                "undecorated_clone.py",
                self._module_level_probe_source("_persist_thing", decorated=False, identity="Foo Co"),
            )

            flagged = self._divergent_shared_fixture_copies(root=root)

        self.assertEqual(len(flagged), 1, flagged)
        self.assertIn("undecorated_clone.py", flagged[0])

    def test_extended_guard_ignores_a_suspended_module_level_copy(self):
        """Negative control: the undecorated copy is protected by suspension instead."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(
                root,
                "decorated_module.py",
                self._module_level_probe_source("_persist_thing", decorated=True, identity="Foo Co"),
            )
            self._write_fixture_module(
                root,
                "suspended_clone.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=False,
                    identity="Foo Co",
                    insert_line=(
                        "    with suspend_insert_capture():\n"
                        "        doc.insert(ignore_permissions=True)\n"
                    ),
                ),
            )

            flagged = self._divergent_shared_fixture_copies(root=root)

        self.assertEqual([], flagged)

    def test_extended_guard_ignores_a_same_named_unrelated_module_level_helper(self):
        """Negative control: same helper NAME, different identity -- not a clone.

        This is the shape that made a name-only match unsafe at module scope:
        #989 measured seven `_persist_eur_company` definitions building five
        different companies. A guard that flagged on name alone would have
        reported all of them.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(
                root,
                "decorated_module.py",
                self._module_level_probe_source("_persist_thing", decorated=True, identity="Foo Co"),
            )
            self._write_fixture_module(
                root,
                "unrelated_namesake.py",
                self._module_level_probe_source("_persist_thing", decorated=False, identity="Bar Co"),
            )

            flagged = self._divergent_shared_fixture_copies(root=root)

        self.assertEqual([], flagged)

    # -- #995: identity shapes `identity_literal` previously resolved to `None` --

    def test_extended_guard_flags_a_module_level_clone_via_module_constant_identity(self):
        """RED-then-GREEN control: a `Name` resolved through a MODULE-scope constant.

        This is the exact shape already live in the tree (`test_rest_migration_
        payments.py`'s ``COMPANY_NAME = "TEST-EB-Payment-Company"``, consumed as
        ``frappe.db.exists("Company", COMPANY_NAME)``) -- #995's issue demonstrated
        that, pre-fix, this made `identity_literal` return `None` for both copies,
        so `flagged == []` even though the two copies build the same company.
        """
        import tempfile

        preamble = 'COMPANY_NAME = "Foo Co"\n\n\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(
                root,
                "decorated_module.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=True,
                    identity_stmt="    name = COMPANY_NAME\n",
                    module_preamble=preamble,
                ),
            )
            self._write_fixture_module(
                root,
                "undecorated_clone.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=False,
                    identity_stmt="    name = COMPANY_NAME\n",
                    module_preamble=preamble,
                ),
            )

            flagged = self._divergent_shared_fixture_copies(root=root)

        self.assertEqual(len(flagged), 1, flagged)
        self.assertIn("undecorated_clone.py", flagged[0])

    def test_extended_guard_ignores_module_constants_with_different_values(self):
        """Negative control for the module-constant shape: different constant value.

        Discriminates a real identity read from a "some `Name` resolved, so treat
        it as a match" bug: if the two modules' `COMPANY_NAME` values differ, this
        must NOT be flagged, exactly as the bare-literal negative control above
        requires for plain strings.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(
                root,
                "decorated_module.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=True,
                    identity_stmt="    name = COMPANY_NAME\n",
                    module_preamble='COMPANY_NAME = "Foo Co"\n\n\n',
                ),
            )
            self._write_fixture_module(
                root,
                "unrelated_namesake.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=False,
                    identity_stmt="    name = COMPANY_NAME\n",
                    module_preamble='COMPANY_NAME = "Bar Co"\n\n\n',
                ),
            )

            flagged = self._divergent_shared_fixture_copies(root=root)

        self.assertEqual([], flagged)

    def test_extended_guard_flags_a_module_level_clone_via_fstring_identity(self):
        """RED-then-GREEN control: an f-string identity, #995's other demonstrated shape.

        ``name = f"{_PREFIX} Co"`` is the literal reduction from the issue. Both
        copies share the same module-scope `_PREFIX`, so the interpolated value is
        identical and this is a genuine clone.
        """
        import tempfile

        preamble = '_PREFIX = "Foo"\n\n\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(
                root,
                "decorated_module.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=True,
                    identity_stmt='    name = f"{_PREFIX} Co"\n',
                    module_preamble=preamble,
                ),
            )
            self._write_fixture_module(
                root,
                "undecorated_clone.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=False,
                    identity_stmt='    name = f"{_PREFIX} Co"\n',
                    module_preamble=preamble,
                ),
            )

            flagged = self._divergent_shared_fixture_copies(root=root)

        self.assertEqual(len(flagged), 1, flagged)
        self.assertIn("undecorated_clone.py", flagged[0])

    def test_extended_guard_ignores_fstrings_with_different_interpolated_values(self):
        """Negative control for the f-string shape: same template, different value."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(
                root,
                "decorated_module.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=True,
                    identity_stmt='    name = f"{_PREFIX} Co"\n',
                    module_preamble='_PREFIX = "Foo"\n\n\n',
                ),
            )
            self._write_fixture_module(
                root,
                "unrelated_namesake.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=False,
                    identity_stmt='    name = f"{_PREFIX} Co"\n',
                    module_preamble='_PREFIX = "Bar"\n\n\n',
                ),
            )

            flagged = self._divergent_shared_fixture_copies(root=root)

        self.assertEqual([], flagged)

    def test_extended_guard_flags_a_module_level_clone_via_concatenated_identity(self):
        """RED-then-GREEN control: `+` string concatenation, #995's third added shape."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(
                root,
                "decorated_module.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=True,
                    identity_stmt='    name = "Foo" + " Co"\n',
                ),
            )
            self._write_fixture_module(
                root,
                "undecorated_clone.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=False,
                    identity_stmt='    name = "Foo" + " Co"\n',
                ),
            )

            flagged = self._divergent_shared_fixture_copies(root=root)

        self.assertEqual(len(flagged), 1, flagged)
        self.assertIn("undecorated_clone.py", flagged[0])

    def test_extended_guard_ignores_concatenated_identities_with_different_values(self):
        """Negative control for the concatenation shape: different literal operand."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(
                root,
                "decorated_module.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=True,
                    identity_stmt='    name = "Foo" + " Co"\n',
                ),
            )
            self._write_fixture_module(
                root,
                "unrelated_namesake.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=False,
                    identity_stmt='    name = "Bar" + " Co"\n',
                ),
            )

            flagged = self._divergent_shared_fixture_copies(root=root)

        self.assertEqual([], flagged)

    def test_extended_guard_reports_an_unresolvable_identity_instead_of_silently_skipping(self):
        """#995's own suggested fix: an unreadable identity is reported, not swallowed.

        A candidate copy whose identity genuinely cannot be read at all (a value
        built by calling a function -- no shape this guard understands) must NOT
        be silently treated as "not a clone": that is indistinguishable from a
        pass and is exactly how #444/#973/#989 stayed invisible. It also must NOT
        be flagged outright -- that would reopen the name-only false-positive risk
        (#989's 37-false-positive measurement) since we cannot actually confirm the
        identity matches. So it is reported in a third bucket: `unresolved`.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(
                root,
                "decorated_module.py",
                self._module_level_probe_source("_persist_thing", decorated=True, identity="Foo Co"),
            )
            self._write_fixture_module(
                root,
                "unreadable_clone.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=False,
                    identity_stmt="    name = _build_name()\n",
                ),
            )

            flagged, unresolved = self._divergent_shared_fixture_copies(root=root, include_unresolved=True)

        self.assertEqual([], flagged, "an unresolvable identity must never be treated as a match")
        self.assertEqual(len(unresolved), 1, unresolved)
        self.assertIn("unreadable_clone.py", unresolved[0])

    def test_extended_guard_reports_when_the_exemplars_own_identity_is_unresolvable(self):
        """Companion control: the EXEMPLAR itself (not a candidate) is unreadable.

        This is #995's exact demonstrated shape: `_ensure_payment_company`'s real,
        already-`@shared_fixture` copy is the one whose identity a pre-fix
        `identity_literal` could not read. Such an exemplar can never protect a
        future clone -- `shared_identities` has nothing to compare against -- so
        it is reported too, not just an unresolvable candidate.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(
                root,
                "unreadable_exemplar.py",
                self._module_level_probe_source(
                    "_persist_thing",
                    decorated=True,
                    identity_stmt="    name = _build_name()\n",
                ),
            )
            self._write_fixture_module(
                root,
                "some_other_copy.py",
                self._module_level_probe_source("_persist_thing", decorated=False, identity="Foo Co"),
            )

            flagged, unresolved = self._divergent_shared_fixture_copies(root=root, include_unresolved=True)

        self.assertEqual([], flagged, "an unresolvable exemplar must never produce a match")
        self.assertEqual(len(unresolved), 1, unresolved)
        self.assertIn("unreadable_exemplar.py", unresolved[0])

    def test_extended_guard_ignores_a_singleton_exemplars_unresolvable_identity(self):
        """Negative control: a SINGLETON `@shared_fixture` with no other copy anywhere.

        Out of scope by design (per #995's brief): this guard's whole trigger is
        "some other copy exists," which is exactly #973's `_ensure_non_group_cost_
        center` shape -- a singleton has no clone to diverge from, so reporting its
        unresolvable identity would be pure noise, not a sizeable gap.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "pkg"
            self._write_fixture_module(
                root,
                "only_copy.py",
                self._module_level_probe_source(
                    "_persist_singleton_thing",
                    decorated=True,
                    identity_stmt="    name = _build_name()\n",
                ),
            )

            flagged, unresolved = self._divergent_shared_fixture_copies(root=root, include_unresolved=True)

        self.assertEqual([], flagged)
        self.assertEqual([], unresolved)

    def test_the_real_tree_has_no_shared_fixture_with_an_unresolvable_identity(self):
        """A ratchet: no MULTI-COPY `@shared_fixture` family on the real tree has
        an identity this guard cannot read.

        SCOPE -- read before citing this test as evidence. It reports only
        families with two or more copies, because the `unresolved` bucket is
        gated on `len(...) >= 2`: a singleton has no clone to be confused with,
        so an unreadable identity costs nothing there.

        That means this test does NOT demonstrate the fix on
        `_ensure_payment_company` (`test_rest_migration_payments.py`), the
        module-constant case #995 was filed over -- that helper is a singleton,
        so it is excluded from this bucket and this test passes identically with
        the resolver's module-constant support disabled. Verified by mutation;
        an earlier version of this docstring claimed a "before 1 / after 0"
        measurement here, which was false. The per-shape tests above are what
        demonstrate the resolver; the 1 -> 0 count came from a standalone sweep,
        which is a PR-description claim, not something this test reproduces.

        What this test IS worth: a future multi-copy family written in an
        unresolvable shape reddens here instead of silently disabling the guard
        for that family. It does not claim no other shape could ever be
        unresolvable -- see
        `test_extended_guard_reports_an_unresolvable_identity_instead_of_silently_skipping`
        for that case handled honestly.
        """
        _flagged, unresolved = self._divergent_shared_fixture_copies(include_unresolved=True)
        self.assertEqual(
            [],
            unresolved,
            "these @shared_fixture module-level helpers (or a same-named candidate "
            "copy of one) have an identity this guard cannot read, so it cannot "
            "confirm whether a clone of them would be a real divergence:\n  "
            + "\n  ".join(unresolved),
        )

    # -- the AST walk behind the gate above ---------------------------------

    def _divergent_shared_fixture_copies(self, root=None, include_unresolved=False):
        """Return the flagged clones; with `include_unresolved=True`, `(flagged, unresolved)`.

        `unresolved` (#995) is the honest alternative to silently skipping a copy
        whose identity `identity_literal` cannot read: a family with at least one
        `@shared_fixture` exemplar (so it is a real, already-acted-on shared-fixture
        family, not a coincidental name clash -- see `identity_literal`'s docstring)
        where either the exemplar's own identity, or an otherwise-matching
        undecorated candidate's identity, could not be resolved. Never mixed into
        `flagged` -- an unresolved identity is "cannot judge", not "judged to
        differ", and flagging it would reopen the exact false-positive risk
        `identity_literal` exists to close (#989's 37-false-positive measurement).
        Kept out of the default return so the two existing callers of this method
        (the correctness gate and the three synthetic-fixture tests) are unaffected.
        """
        import ast
        import collections

        if root is None:
            import verenigingen

            root = pathlib.Path(verenigingen.__file__).parent

        def is_shared(fn):
            return any(
                (d.attr if isinstance(d, ast.Attribute) else getattr(d, "id", None))
                == "shared_fixture"
                for d in fn.decorator_list
            )

        def inserts(fn):
            return any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "insert"
                for n in ast.walk(fn)
            )

        def suspends(fn):
            return any(
                isinstance(n, ast.With) and "suspend_insert_capture" in ast.unparse(n.items)
                for n in ast.walk(fn)
            )

        def static_str(node, literals):
            """Resolve `node` to a compile-time string, or ``None`` if it is not one.

            #995: a bare `ast.Constant` and a `Name` resolved through `literals` were
            the only two shapes the original walk understood -- so a module-scope
            constant (``COMPANY_NAME = "..."`` at file scope, then
            ``frappe.db.exists("Company", COMPANY_NAME)``) or an f-string
            (``f"{_PREFIX} Co"``) resolved to ``None`` and the copy was silently
            skipped, not flagged as unmatched. Both shapes are demonstrated in #995
            and the module-constant one already exists in the tree
            (``test_rest_migration_payments.py``'s ``COMPANY_NAME``). Adds:
            * `ast.JoinedStr` (an f-string) -- only when every part is either a
              literal segment or a `FormattedValue` with no conversion/format spec
              (``f"{x:.2f}"`` is NOT safe to treat as plain concatenation of ``x``,
              so that shape still resolves to ``None``, same fail-closed default);
            * `ast.BinOp` string concatenation (``"a" + "b"``), recursively, so a
              chain of `+` resolves as long as every operand does.
            A `Name` still resolves only through `literals`, which the caller seeds
            with module-scope assignments before function-local ones can shadow them.
            """
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return node.value
            if isinstance(node, ast.Name):
                return literals.get(node.id)
            if isinstance(node, ast.JoinedStr):
                parts = []
                for value in node.values:
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        parts.append(value.value)
                    elif (
                        isinstance(value, ast.FormattedValue)
                        and value.conversion == -1
                        and value.format_spec is None
                    ):
                        resolved = static_str(value.value, literals)
                        if resolved is None:
                            return None
                        parts.append(resolved)
                    else:
                        return None
                return "".join(parts)
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                left = static_str(node.left, literals)
                right = static_str(node.right, literals)
                if left is None or right is None:
                    return None
                return left + right
            return None

        def identity_literal(fn, module_literals):
            """The literal doc-name this get-or-create builder is keyed on, if findable.

            Module-level helpers -- unlike class methods -- routinely share a leading-
            underscore NAME by coincidence (#989 measured 7 distinct ``_persist_eur_company``
            definitions building 5 different companies). A name match alone would flag
            every one of those as a clone of the one real shared fixture. This resolves
            the 2nd positional argument of the ``frappe.db.exists(<doctype>, <name>)``
            call every one of these fixtures opens with -- through a same-function
            var-assignment / default-argument map, a module-scope constant (seeded via
            `module_literals`), an f-string, or `+` concatenation (see `static_str`) --
            and two copies are only the same fixture if that literal matches.
            """
            literals = dict(module_literals)
            for a, d in zip(reversed(fn.args.args), reversed(fn.args.defaults or [])):
                resolved = static_str(d, literals)
                if resolved is not None:
                    literals[a.arg] = resolved
            for n in ast.walk(fn):
                if (
                    isinstance(n, ast.Assign)
                    and len(n.targets) == 1
                    and isinstance(n.targets[0], ast.Name)
                ):
                    resolved = static_str(n.value, literals)
                    if resolved is not None:
                        literals[n.targets[0].id] = resolved
            for n in ast.walk(fn):
                if (
                    isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "exists"
                    and len(n.args) >= 2
                ):
                    resolved = static_str(n.args[1], literals)
                    if resolved is not None:
                        return resolved
            return None

        # (module, class) -> base names, plus (module, local name) -> (module, real
        # name) for every `from X import Y as Z`. Both are needed:
        #
        # * 253 class names in this app are defined in more than one module, so a
        #   global name -> bases map resolves some of them to the wrong class;
        # * `BaseTestCase` is a CLASS in tests/utils/test_utils.py (an
        #   EnhancedTestCase subclass) and an ALIAS for VereningingenTestCase in
        #   tests/base_test_case.py. Six modules import the alias. Resolving by
        #   ClassDef alone finds only the class -- unambiguously, and wrongly --
        #   and would fail CI on six classes that are not drained at all.
        bases = {}
        aliases = {}
        copies = collections.defaultdict(list)
        # Module-level functions are a SEPARATE population from class methods, kept in
        # its own dict rather than merged into `copies` by name. Merging them would
        # let a module-level helper and a same-named but unrelated class method decide
        # each other's fate purely by sharing an identifier (see `identity_literal`
        # above for the same trap recurring one level up, between module-level copies).
        module_copies = collections.defaultdict(list)
        module_classes = collections.defaultdict(list)
        for path in sorted(root.rglob("*.py")):
            try:
                tree = ast.parse(path.read_text(), filename=str(path))
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in tree.body:
                if isinstance(node, ast.ImportFrom) and node.module:
                    for alias in node.names:
                        local = alias.asname or alias.name
                        aliases[(str(path), local)] = (node.module, alias.name)
            # Module-scope `NAME = "literal"` assignments (e.g. `COMPANY_NAME` in
            # test_rest_migration_payments.py), seeded so `identity_literal` can
            # resolve a `Name` node that refers to one of these instead of a
            # same-function local (#995). Built left-to-right so a later constant
            # may itself reference an earlier one.
            module_literals = {}
            for node in tree.body:
                if (
                    isinstance(node, ast.Assign)
                    and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                ):
                    resolved = static_str(node.value, module_literals)
                    if resolved is not None:
                        module_literals[node.targets[0].id] = resolved
            for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
                bases[(str(path), cls.name)] = [ast.unparse(b).split("[")[0] for b in cls.bases]
                module_classes[str(path)].append(cls.name)
                for fn in cls.body:
                    if isinstance(fn, ast.FunctionDef) and fn.name.startswith("_"):
                        copies[fn.name].append(
                            (
                                path.relative_to(root.parent),
                                cls.name,
                                fn.lineno,
                                is_shared(fn),
                                inserts(fn),
                                suspends(fn),
                            )
                        )
            for fn in tree.body:
                if isinstance(fn, ast.FunctionDef) and fn.name.startswith("_"):
                    module_copies[fn.name].append(
                        (
                            path.relative_to(root.parent),
                            fn.lineno,
                            is_shared(fn),
                            inserts(fn),
                            suspends(fn),
                            str(path),
                            identity_literal(fn, module_literals),
                        )
                    )

        def reaches_drained_base(module, cls_name, seen=None):
            """Does this class inherit from `EnhancedTestCase`?

            Resolves each base in its OWN module first, and only then repo-wide --
            and repo-wide only when the name is unambiguous. An ambiguous name
            resolves to nothing, so the gate under-reports rather than failing CI
            on a class it guessed wrong about.
            """
            seen = seen or set()
            if (module, cls_name) in seen:
                return False
            seen.add((module, cls_name))
            if cls_name == "EnhancedTestCase":
                return True

            for base in bases.get((module, cls_name), []):
                # 1. defined in this very module
                if (module, base) in bases:
                    if reaches_drained_base(module, base, seen):
                        return True
                    continue
                # 2. imported into this module -- follow the alias to its real name,
                #    which is the only way to tell `BaseTestCase` (the class) from
                #    `BaseTestCase` (an alias for a class that is NOT drained).
                target = aliases.get((module, base))
                if target:
                    real_module_suffix, real_name = target
                    if real_name == "EnhancedTestCase":
                        return True
                    candidates = [
                        m
                        for (m, c) in bases
                        if c == real_name
                        and m.endswith(real_module_suffix.replace(".", "/") + ".py")
                    ]
                    if len(candidates) == 1 and reaches_drained_base(
                        candidates[0], real_name, seen
                    ):
                        return True
                    continue
                # 3. last resort: repo-wide, and only when unambiguous
                elsewhere = [m for (m, c) in bases if c == base]
                if len(elsewhere) == 1 and reaches_drained_base(elsewhere[0], base, seen):
                    return True
            return False

        def module_reaches_drained_base(abs_path_str):
            """The module-scope analogue of `reaches_drained_base` for a class.

            A module-level function has no owning class, so "its class reaches
            EnhancedTestCase" cannot hold for it. What is actually reachable through
            the harness is: some class DEFINED IN THIS MODULE reaches EnhancedTestCase
            -- i.e. this module's tests do run under the captured-insert hook at all.
            """
            return any(
                reaches_drained_base(abs_path_str, cls_name)
                for cls_name in module_classes.get(abs_path_str, [])
            )

        flagged = []
        for name, found in sorted(copies.items()):
            if len({c[0] for c in found}) < 2 or not any(c[3] for c in found):
                continue
            for path, cls, line, shared, ins, susp in found:
                if not shared and ins and not susp and reaches_drained_base(str(root.parent / path), cls):
                    flagged.append(f"{name}  <-  {path}:{line} ({cls})")

        unresolved = []
        for name, found in sorted(module_copies.items()):
            # Only compare copies against an ALREADY-decorated exemplar's identity --
            # never against each other's -- so a fixture family with no decorated
            # member yet cannot be flagged (that would be #444's problem, not this
            # guard's; the exemplar is what proves the fix "landed once").
            decorated = [f for f in found if f[2]]
            if not decorated:
                continue
            # A singleton name (one module only) is the exemplar comparing against
            # itself -- the loop below already no-ops on it (the exemplar is the
            # only entry and `shared` skips it), and reporting it as "unresolved"
            # would be noise about a family with no clone, which is #973's
            # singleton shape, out of scope for this guard by design.
            if len({c[0] for c in found}) >= 2:
                for path, line, shared, ins, susp, abspath, ident in decorated:
                    if ident is None:
                        unresolved.append(
                            f"{name}  <-  {path}:{line} (<module>, exemplar identity unresolved)"
                        )
            shared_identities = {ident for *_, ident in decorated if ident is not None}
            if not shared_identities:
                continue
            for path, line, shared, ins, susp, abspath, ident in found:
                if shared or not ins or susp:
                    continue
                if not module_reaches_drained_base(abspath):
                    continue
                if ident is None:
                    unresolved.append(
                        f"{name}  <-  {path}:{line} (<module>, candidate identity unresolved)"
                    )
                    continue
                if ident in shared_identities:
                    flagged.append(f"{name}  <-  {path}:{line} (<module>)")
        if include_unresolved:
            return flagged, unresolved
        return flagged


class ItemGroupSurvivesTheTrackedDrainTest(unittest.TestCase):
    """#1073 review: proves the ACTUAL fix for the one genuinely-shared site
    among the six/seven `@shared_fixture`-no-op findings.

    `TestSalesInvoiceAccountHandler._ensure_item_group` is `@shared_fixture`,
    but its class also had its own `tearDown()` force-delete everything
    appended to `self._tracked` -- independent of BOTH drains, so decorating
    it changed nothing observable until the `self._tracked.append(...)` call
    inside `_ensure_item_group` was also removed. This is the one site among
    #1026/#1073's population where the fix is a real behaviour change, so it
    gets a real two-class control, not just a docstring correction: build two
    instances of the REAL class (not a synthetic stand-in), run the first
    (which creates the Item Group and then runs the class's own `tearDown()`),
    then check the SECOND can still find it.

    RED/GREEN, same command both times
    (``PYTHONPATH=<worktree> bench --site test_site_4 run-tests --app
    verenigingen --module verenigingen.tests.test_harness_leak_attribution``):
    RED reproduced by restoring the `self._tracked.append(("Item Group", name))`
    line this fix removed (`git show <pre-fix-commit>:...` the one-line diff)
    -- the row is gone by the time the second instance's `setUp` looks for it.
    GREEN is the current tree.
    """

    ITEM_GROUP = "ZZ 1073 Control Membership"

    def setUp(self):
        # #3961: the hand-driven EnhancedTestCase setUp() below runs outside any class lifecycle.
        restore_local_flags_on_cleanup(self)
        # No frappe.db.commit() here (order-dependence ratchet review,
        # #1073 round 2): this class is plain unittest.TestCase, not
        # FrappeTestCase, so nothing wraps it in a transaction to roll back --
        # a delete_doc() in this same connection/process is visible to the
        # very next query without committing. The REAL class under test
        # (TestSalesInvoiceAccountHandler) already commits in its OWN
        # tearDown(); that is what actually needs to be durable, and it
        # already is (see the test body). Confirmed by re-running the
        # RED/GREEN cycle with both commits removed -- unchanged.
        if frappe.db.exists("Item Group", self.ITEM_GROUP):
            frappe.delete_doc("Item Group", self.ITEM_GROUP, force=True, ignore_permissions=True)

    def tearDown(self):
        if frappe.db.exists("Item Group", self.ITEM_GROUP):
            frappe.delete_doc("Item Group", self.ITEM_GROUP, force=True, ignore_permissions=True)

    def test_a_later_instance_still_finds_the_item_group_after_the_first_tears_down(self):
        from verenigingen.services.billing.test_sales_invoice_account_handler import (
            TestSalesInvoiceAccountHandler,
        )

        first = TestSalesInvoiceAccountHandler("setUp")
        first.setUp()
        try:
            first._ensure_item_group(self.ITEM_GROUP)
            self.assertTrue(
                frappe.db.exists("Item Group", self.ITEM_GROUP),
                "the helper itself did not create the row -- nothing to prove",
            )
        finally:
            first.tearDown()

        # The FIRST instance's own tearDown() just ran -- the class's bespoke
        # `self._tracked` force-delete loop, then EnhancedTestCase.tearDown()
        # (both drains). If `_ensure_item_group` still appended this row to
        # `self._tracked`, it would be gone right here, before a second
        # instance ever gets a chance to look for it.
        self.assertTrue(
            frappe.db.exists("Item Group", self.ITEM_GROUP),
            "the Item Group did not survive the class's OWN tearDown() -- "
            "@shared_fixture alone does not protect against a bespoke "
            "self._tracked force-delete loop, only removing the row from "
            "that list does (#1073)",
        )

        second = TestSalesInvoiceAccountHandler("setUp")
        second.setUp()
        try:
            # A later class reusing the row without rebuilding it -- the
            # actual observable property #1026/#1073 care about.
            self.assertTrue(
                frappe.db.exists("Item Group", self.ITEM_GROUP),
                "a second instance (standing in for a later test class in the "
                "shard) no longer finds the shared Item Group",
            )
        finally:
            second.tearDown()


class DrainCancelsSubmittedDocumentsTest(unittest.TestCase):
    """`force=True` does not bypass the submitted check.

    `frappe.model.delete_doc` runs `check_permission_and_not_submitted(doc)`
    BEFORE its `if not force:` guard, so a submitted document can never be
    force-deleted. It has to be cancelled first. This was the single largest
    leak class in the census (#328).
    """

    def setUp(self):
        self.created = []

    def tearDown(self):
        for name in self.created:
            try:
                doc = frappe.get_doc("Performance Optimization Setup", name)
                if doc.docstatus == 1:
                    doc.cancel()
                frappe.delete_doc("Performance Optimization Setup", name, force=True)
            except Exception:
                pass
        frappe.db.commit()

    def _submitted_doc(self):
        """A submittable doctype with one required field and a no-op on_submit."""
        doc = frappe.get_doc(
            {
                "doctype": "Performance Optimization Setup",
                "optimization_name": f"zzleak-{frappe.generate_hash(length=8)}",
            }
        ).insert()
        doc.submit()
        frappe.db.commit()
        self.created.append(doc.name)
        return doc.name

    def test_a_submitted_document_is_cancelled_and_deleted(self):
        name = self._submitted_doc()

        probe = _probe()
        probe._captured_inserts = [("Performance Optimization Setup", name)]
        probe._drain_captured_inserts()

        self.assertEqual([], list(probe.leaked_records), "a submitted record must be cancelled, then deleted")
        self.assertFalse(frappe.db.exists("Performance Optimization Setup", name))


class NonSubmittableRowsAreNotCancelledTest(unittest.TestCase):
    """`docstatus == 1` alone is not a test for "submitted".

    The framework gate is `meta.is_submittable and docstatus.is_submitted()`.
    Rows carry docstatus=1 on NON-submittable doctypes all the time -- erpnext
    calls `gle.submit()` on GL Entry, which is `is_submittable = 0`
    (erpnext/accounts/general_ledger.py:436), and child rows inherit docstatus
    from their parent.

    A cancel-first check keyed on docstatus alone tried to cancel those and
    failed, turning a force-delete that had always worked into a leak. This
    reproduces that shape without needing accounting fixtures: Territory is
    non-submittable, and the docstatus is written directly, exactly as erpnext
    does it to GL Entry.
    """

    def setUp(self):
        self.name = None
        self.account = None

    def tearDown(self):
        if self.name:
            try:
                frappe.delete_doc("GL Entry", self.name, force=True, ignore_permissions=True)
            except Exception:
                pass
        if self.account:
            try:
                frappe.delete_doc("Account", self.account, force=True, ignore_permissions=True)
            except Exception:
                pass
        frappe.db.commit()

    def _own_account(self):
        """Create the account this test posts against, rather than borrowing one.

        Borrowing was narrowed twice and failed twice, each time on a property of
        whatever row the site happened to hand back. First an unfiltered `get_value`
        (which returns the NEWEST row) drew "Test Sales Income - _TC", a
        Profit-and-Loss account: "Cost Center is required for 'Profit and Loss'
        account" (CI 31704796808 shard 5). Adding `root_type: Asset` then drew
        "Advance Paid - TCP1" -- an Asset account whose `account_type` is Payable,
        so GL Entry demanded a party: "Supplier is required against Payable account"
        (CI 31715798775 shard 4).

        A plain leaf with no `account_type` needs neither: not P&L, so no cost
        center; not Receivable/Payable, so no party. Owning it is the only way to
        know that.
        """
        parent = None
        for row in frappe.get_all(
            "Account",
            filters={"is_group": 1, "root_type": "Asset"},
            fields=["name", "company"],
            order_by="lft",
        ):
            if frappe.db.exists("Company", row.company):
                parent = row
                break
        if not parent:
            self.skipTest("no Asset group account on this site to parent a test account under")

        account = frappe.get_doc(
            {
                "doctype": "Account",
                "account_name": f"zzgl-acct-{frappe.generate_hash(length=6)}",
                "parent_account": parent.name,
                "company": parent.company,
                "is_group": 0,
            }
        ).insert()
        frappe.db.commit()
        self.account = account.name
        return account

    def test_a_non_submittable_row_with_docstatus_1_is_deleted_not_cancelled(self):
        """Uses a real GL Entry, because a generic stand-in does not reproduce this.

        A first version of this test used a Territory with docstatus forced to 1.
        It passed with the fix reverted -- `Document.cancel()` merely sets
        docstatus=2 and saves, with no submittable check, so cancelling a Territory
        SUCCEEDS and nothing leaks. The failure needs a controller that refuses,
        and GL Entry is the real one: `on_cancel` throws "Individual GL Entry
        cannot be cancelled" (erpnext/.../gl_entry.py:324) while the doctype is
        `is_submittable = 0` and erpnext still gives it docstatus=1.
        """
        account = self._own_account()

        doc = frappe.get_doc(
            {
                "doctype": "GL Entry",
                "account": account.name,
                "company": account.company,
                "posting_date": frappe.utils.today(),
                "voucher_type": "Journal Entry",
                "voucher_no": f"zzgl-{frappe.generate_hash(length=8)}",
                # GL Entry requires one of these to be non-zero.
                "debit": 1,
                "credit": 0,
            }
        )
        # voucher_no is a dynamic link to a real Journal Entry. This row only has to
        # EXIST for the drain to act on it, so skip link validation rather than
        # building an entire voucher for a cleanup test.
        doc.flags.ignore_links = True
        doc.insert(ignore_permissions=True)
        self.name = doc.name
        # Exactly what erpnext does to GL Entry: docstatus=1 on a non-submittable
        # doctype (general_ledger.py calls gle.submit()).
        frappe.db.set_value("GL Entry", doc.name, "docstatus", 1, update_modified=False)
        frappe.db.commit()

        probe = _probe()
        probe._captured_inserts = [("GL Entry", doc.name)]
        probe._drain_captured_inserts()

        self.assertEqual(
            [],
            list(probe.leaked_records),
            "a non-submittable row must be force-deleted, never routed through cancel",
        )
        self.assertFalse(frappe.db.exists("GL Entry", doc.name))
        self.name = None


class CoreFactoryRecordsAreOrderedTest(unittest.TestCase):
    """Core-factory records were drained LAST, after what depends on them.

    `test_data_factory.track_doc` records no priority, and the drain assigned
    core records `priority = 0` -- below Customer (3) and Address (3). So a
    core-created Sales Invoice outlived the Customer whose deletion it blocks,
    which is why 44 Customers leaked with "You can disable this Address instead
    of deleting it" (#328).
    """

    def test_a_core_tracked_invoice_drains_before_the_customer(self):
        """Observes the ORDER the drain actually removes in.

        Asserting only that the priority map ranks Sales Invoice above Customer
        would pass even with the fix reverted -- the map can be correct while the
        drain ignores it for core records, which is precisely the bug. So this
        drives the real `_drain_tracked_documents` and records what it removes,
        in order.
        """
        removed = []

        probe = _probe()
        probe.factory = _FakeFactory(
            created_documents=[{"doctype": "Customer", "name": "zz-cust", "priority": 3}],
            core_records=[{"doctype": "Sales Invoice", "name": "zz-si"}],
        )
        probe._remove_drained_record = lambda doctype, name: removed.append(doctype)

        probe._drain_tracked_documents()

        self.assertEqual(
            ["Sales Invoice", "Customer"],
            removed,
            "a core-tracked Sales Invoice pins the Customer's Address via "
            "customer_address, so it must be removed first",
        )

    def test_the_factory_tracks_transactions_above_the_records_they_pin(self):
        """Reads the factory's OWN tracking priorities, from its source.

        A behavioural version of this test supplied its own priorities to a fake
        factory, so it exercised the drain's sort and nothing else -- reverting the
        factory's `priority=6` back to 4 left it green. The value that matters is
        the literal at the tracking call site, because `_drain_priority_for` is
        consulted only for core records that are NOT already tracked, so the map
        cannot correct an enhanced-factory record tracked too low.

        Parsed structurally rather than grepped: this asserts the argument's value,
        not that some string appears somewhere.
        """
        import ast as _ast

        from verenigingen.tests.fixtures import enhanced_test_factory as factory_module

        tree = _ast.parse(pathlib.Path(factory_module.__file__).read_text(encoding="utf-8"))
        tracked = {}
        for node in _ast.walk(tree):
            if not isinstance(node, _ast.Call):
                continue
            name = getattr(node.func, "attr", None)
            if name not in ("_track_test_document", "track_document"):
                continue
            if not node.args or not isinstance(node.args[0], _ast.Constant):
                continue
            doctype = node.args[0].value
            for kw in node.keywords:
                if kw.arg == "priority" and isinstance(kw.value, _ast.Constant):
                    tracked.setdefault(doctype, []).append(kw.value.value)

        member_priority = max(tracked.get("Member", [5]))
        for doctype in ("Sales Invoice", "Payment Entry"):
            self.assertTrue(tracked.get(doctype), f"no tracked priority found for {doctype}")
            self.assertTrue(
                all(p > member_priority for p in tracked[doctype]),
                f"{doctype} is tracked at {tracked[doctype]}, not above Member at "
                f"{member_priority}. MemberCleanupService keeps the Customer while the "
                f"Member still has either, so the Customer stays pinned.",
            )

    def test_an_unknown_doctype_still_gets_a_priority(self):
        from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

        self.assertEqual(0, EnhancedTestCase._drain_priority_for("Some Unknown DocType"))


class DrainRunsAsAdministratorTest(unittest.TestCase):
    """tearDown drained as whatever user the test left behind.

    At least one controller refuses deletion based on `frappe.session.user`
    (`SEPA Audit Log`), and cleanup should not depend on which user a test
    happened to finish as. The drain asserts its own context (#328).
    """

    def setUp(self):
        """Leave the session as a non-Administrator, the way a real test can."""
        self._original_user = frappe.session.user
        frappe.set_user("Guest")

    def tearDown(self):
        frappe.set_user(self._original_user)

    def test_the_drain_switches_to_administrator(self):
        """Behavioural, and named for what the code does: it switches, not restores.

        The previous version asserted the literal `set_user("Administrator")`
        appeared in the source. That passed with the call deleted, as long as the
        string survived in a comment -- it could not fail for its stated reason.
        """
        probe = _probe()
        probe._captured_inserts = [("Territory", "zz-does-not-exist")]

        self.assertNotEqual("Administrator", frappe.session.user, "precondition")
        probe._drain_captured_inserts()

        self.assertEqual(
            "Administrator",
            frappe.session.user,
            "the drain must not inherit the session user the test finished as",
        )


class LeakCheckReportingTest(unittest.TestCase):
    """Warn by default, fail under the env flag -- the ErrorLogGuard contract.

    Deliberately the same shape as VERENIGINGEN_FAIL_ON_ERROR_LOG so the ratchet
    can be turned on for one CI job without reddening every local run.
    """

    ENV = "VERENIGINGEN_FAIL_ON_TEST_LEAK"

    def setUp(self):
        self._orig = os.environ.get(self.ENV)

    def tearDown(self):
        if self._orig is None:
            os.environ.pop(self.ENV, None)
        else:
            os.environ[self.ENV] = self._orig

    @staticmethod
    @contextlib.contextmanager
    def _swallow_stdout():
        """Keep these fabricated rows out of the shard log.

        `_finalize_leak_check` PRINTS, and `scripts/testing/check_test_leaks.py`
        greps the shard log for exactly those lines. Left uncaptured, the
        `Territory::zz-x boom` invented here is indistinguishable from a real leak
        and this module carries a permanent, fictional entry in the baseline --
        a ratchet measuring its own test data.
        """
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            yield buffer

    def test_it_raises_when_the_flag_is_set(self):
        probe = _probe()
        probe._leaked_records = [{"doctype": "Territory", "name": "zz-x", "error": "boom"}]
        os.environ[self.ENV] = "1"
        with self._swallow_stdout(), self.assertRaises(AssertionError) as caught:
            probe._finalize_leak_check()
        self.assertIn("zz-x", str(caught.exception))

    def test_it_only_warns_when_the_flag_is_unset(self):
        probe = _probe()
        probe._leaked_records = [{"doctype": "Territory", "name": "zz-x", "error": "boom"}]
        os.environ.pop(self.ENV, None)
        with self._swallow_stdout() as out:
            probe._finalize_leak_check()  # must not raise
        self.assertIn("TEST-LEAK", out.getvalue(), "warning mode still has to report")

    def test_no_leaks_is_silent(self):
        probe = _probe()
        os.environ[self.ENV] = "1"
        with self._swallow_stdout() as out:
            probe._finalize_leak_check()  # must not raise
        self.assertEqual("", out.getvalue())


class VereningingenBaseReportsLeaksTest(unittest.TestCase):
    """The OTHER test base has to report leaks in the same machine-readable form.

    `VereningingenTestCase` is not a subclass of `EnhancedTestCase` -- it is a
    parallel base (ErrorLogGuardMixin, FrappeTestCase) carrying ~450 test classes.
    It already knows which tracked documents it failed to delete: it records
    `cleanup_status == "failed"` with the error, and prints a "CLEANUP SUMMARY"
    block for a human. The ratchet greps for `TEST-LEAK`, so every one of those
    leaks was invisible to it -- a gate reading only the other base would report a
    clean suite while half of it leaked.
    """

    def setUp(self):
        # `_probe_case()` below is driven as `case.run(...)`, and `TestCase.run()`
        # does NOT invoke `setUpClass` -- only a suite does (measured: a direct
        # `run()` reaches `runTest` alone, while `loadTestsFromTestCase(...).run()`
        # reaches `setUpClass` first). So the one place `VereningingenTestCase`
        # seeds the root -- `setUpClass` -> `ensure_netherlands_territory` -- never
        # runs here, and `_LeakingCase` links its Territory straight to
        # "All Territories". The class-fixture probe at the bottom of this module
        # IS loaded as a suite and therefore needs no guard (#516).
        ensure_root_territory()
        self.suffix = frappe.generate_hash(length=6)
        self.created = []

    def tearDown(self):
        for doctype, name in reversed(self.created):
            try:
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            except Exception:
                pass
        frappe.db.commit()

    def _probe_case(self):
        """A real VereningingenTestCase whose tracked Territory cannot be deleted.

        `runTest` rather than `test_*`: unittest's loader collects names starting
        with "test", so this class runs only when this test drives it -- but it
        runs the REAL setUp/tearDown lifecycle, which is the point. Asserting on
        `_finalize_leak_check()` alone would pass with the tearDown wiring absent.
        """
        from verenigingen.tests.utils.base import VereningingenTestCase

        outer = self

        class _LeakingCase(VereningingenTestCase):
            def runTest(self):
                parent = frappe.get_doc(
                    {
                        "doctype": "Territory",
                        "territory_name": f"zzbase-parent-{outer.suffix}",
                        "parent_territory": "All Territories",
                        "is_group": 1,
                    }
                ).insert()
                outer.created.append(("Territory", parent.name))
                self.track_doc("Territory", parent.name)

                child = frappe.get_doc(
                    {
                        "doctype": "Territory",
                        "territory_name": f"zzbase-child-{outer.suffix}",
                        "parent_territory": parent.name,
                    }
                ).insert()
                # Untracked on purpose: the parent must still be held when cleanup
                # reaches it, or there is no leak to report.
                outer.created.append(("Territory", child.name))
                frappe.db.commit()
                outer.leaked_name = parent.name

        return _LeakingCase("runTest")

    def test_a_tracked_document_it_could_not_delete_is_reported_as_a_leak(self):
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            self._probe_case().run(unittest.TestResult())

        # One substring, not two assertions: `_report_cleanup_summary` also prints the
        # name, so separate checks could be satisfied by two different lines.
        self.assertIn(
            f"TEST-LEAK {type(self).__module__}",
            buf.getvalue(),
            "this base's undeletable documents must be reported in the same "
            "machine-readable form as EnhancedTestCase's, or the ratchet cannot see them",
        )
        self.assertRegex(buf.getvalue(), rf"TEST-LEAK \S+ Territory::{self.leaked_name}\b")


def _base_probe():
    """A real `VereningingenTestCase` whose `setUp` is never run.

    Same trick as `_probe()` above, for the OTHER base: the drain
    (`_cleanup_document_with_retry` / `_cancel_if_submitted`) is a method on the
    real class and reads real class state (`LEDGER_DOCTYPES`), so subclassing gets
    it honestly, while never calling `setUp` keeps the harness -- and its
    master-data seeding -- out of these tests. "runTest" is the one methodName
    `TestCase` accepts without the method existing.
    """
    from verenigingen.tests.utils.base import VereningingenTestCase

    class _BaseDrainProbe(VereningingenTestCase):
        # Deliberately NO test_* methods -- see _DrainProbe above.
        pass

    return _BaseDrainProbe("runTest")


class DrainDoesNotDiscardRowsItHasNotReachedTest(unittest.TestCase):
    """Cleaning up one tracked document must not destroy the next one.

    `_cleanup_document_with_retry` issued a transaction-wide `frappe.db.rollback()`
    immediately before EVERY delete, so the first tracked document drained
    discarded every row the test had not committed -- including the link targets
    the REMAINING documents still needed. Measured on test_site_1: a Membership
    Type read `exists=True` at drain entry and `skipped` by the time the drain
    reached it (#433).

    `EnhancedTestCase`'s two drains already have the right shape --
    `_drain_tracked_documents` and `_drain_captured_inserts` roll back ONCE before
    their loop and commit ONCE after it. This one was the odd sibling.
    """

    def setUp(self):
        self.created = []

    def tearDown(self):
        for doctype, name in reversed(self.created):
            try:
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            except Exception:
                pass
        frappe.db.commit()

    def test_draining_one_document_leaves_an_uncommitted_sibling_alone(self):
        """Both rows are uncommitted on purpose -- that is the whole failure mode.

        A committed row survives any rollback, so a test that commits its fixtures
        cannot see this defect at all. That is exactly why the module ran green
        locally while the same code leaked in CI.
        """
        ensure_root_territory()  # see _make_undeletable_territory (#516)
        bystander = frappe.get_doc(
            {
                "doctype": "Territory",
                "territory_name": f"zzdrain-bystander-{frappe.generate_hash(length=6)}",
                "parent_territory": "All Territories",
            }
        ).insert()
        target = frappe.get_doc(
            {
                "doctype": "Territory",
                "territory_name": f"zzdrain-target-{frappe.generate_hash(length=6)}",
                "parent_territory": "All Territories",
            }
        ).insert()
        # NOT committed. The drain's own commit (after a successful delete) is what
        # persists these, so tearDown has to be able to find them either way.
        self.created.append(("Territory", bystander.name))
        self.created.append(("Territory", target.name))

        doc_info = {"doctype": "Territory", "name": target.name, "cleanup_status": None}
        _base_probe()._cleanup_document_with_retry(doc_info)

        self.assertEqual("success", doc_info["cleanup_status"])
        self.assertFalse(frappe.db.exists("Territory", target.name))
        self.assertTrue(
            frappe.db.exists("Territory", bystander.name),
            "the drain rolled the whole transaction back before its delete and "
            "discarded a row the rest of the drain still had to clean up",
        )


class CancelFailureMustNotBecomeALeakTest(unittest.TestCase):
    """Cancelling is the means; removing the row is the end.

    A submitted document cannot be force-deleted (`delete_doc` runs
    `check_permission_and_not_submitted` BEFORE its `if not force:` guard), so the
    drain cancels first. When that cancel raises, the row survived teardown and
    landed in whatever shard ran next -- the cross-shard contamination the drain
    exists to prevent (#433).

    The cancel can fail for reasons that have nothing to do with the document
    being drained. `Membership.on_cancel` pauses the member's dues schedule, and
    saving that schedule re-validates ITS OWN `membership_type` link -- so a
    Membership Type that is already gone by teardown makes the cancel raise
    `LinkValidationError`, exactly as CI reported it:

        Could not cancel Membership MEMB-26-08-0169 before delete:
          Could not find Membership Type: Test Membership Type XH1L0LOu
    """

    def setUp(self):
        self.created = []
        self.membership_type = None

    def tearDown(self):
        for doctype, name in reversed(self.created):
            try:
                if frappe.db.get_value(doctype, name, "docstatus") == 1:
                    frappe.db.set_value(doctype, name, "docstatus", 2, update_modified=False)
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            except Exception:
                pass
        frappe.db.commit()

    def _submitted_membership(self):
        """A real, committed, submitted Membership with a dues schedule behind it."""
        suffix = frappe.generate_hash(length=8)

        membership_type = frappe.get_doc(
            {
                "doctype": "Membership Type",
                "membership_type_name": f"zzleak Type {suffix}",
                "amount": 100,
                "currency": "EUR",
            }
        ).insert()
        self.created.append(("Membership Type", membership_type.name))
        self.membership_type = membership_type.name

        member = frappe.get_doc(
            {
                "doctype": "Member",
                "first_name": "Zzleak",
                "last_name": "Drain",
                "email": f"zzleak.{suffix}@example.com",
                "contact_number": "+31612345678",
                "payment_method": "Bank Transfer",
                "status": "Active",
            }
        ).insert()
        self.created.append(("Member", member.name))

        membership = frappe.get_doc(
            {
                "doctype": "Membership",
                "member": member.name,
                "membership_type": membership_type.name,
                "start_date": frappe.utils.add_days(frappe.utils.today(), -180),
                "renewal_date": frappe.utils.add_days(frappe.utils.today(), 185),
                "status": "Active",
            }
        )
        membership.insert()
        membership.submit()
        self.created.append(("Membership", membership.name))
        frappe.db.commit()
        return membership.name

    def _delete_the_membership_type_row(self):
        """Remove the link target the way teardown does: the row simply stops existing.

        Raw row delete rather than `delete_doc`, because `delete_doc` refuses while
        a submitted Membership links to it -- and the state under test is precisely
        the one where it is gone anyway. The document cache has to be cleared too,
        or `frappe.get_doc` keeps handing back the deleted doc and the cancel
        succeeds for the wrong reason.
        """
        frappe.db.delete("Membership Type", {"name": self.membership_type})
        frappe.clear_document_cache("Membership Type", self.membership_type)
        frappe.db.commit()

    def test_the_control_a_cancellable_membership_is_removed(self):
        """Without this, a green run above could mean "the fixture never submitted"."""
        name = self._submitted_membership()
        self.assertEqual(1, frappe.db.get_value("Membership", name, "docstatus"))

        doc_info = {"doctype": "Membership", "name": name, "cleanup_status": None}
        _base_probe()._cleanup_document_with_retry(doc_info)

        self.assertEqual("success", doc_info["cleanup_status"])
        self.assertFalse(frappe.db.exists("Membership", name))

    def test_a_submitted_row_whose_cancel_raises_is_still_removed(self):
        name = self._submitted_membership()
        self._delete_the_membership_type_row()

        doc_info = {"doctype": "Membership", "name": name, "cleanup_status": None}
        _base_probe()._cleanup_document_with_retry(doc_info)

        self.assertEqual(
            "success",
            doc_info["cleanup_status"],
            f"cleanup reported {doc_info['cleanup_status']}: {doc_info.get('cleanup_error')}",
        )
        self.assertFalse(
            frappe.db.exists("Membership", name),
            "a submitted row the drain could not cancel survived teardown and will "
            "contaminate whatever shard runs next",
        )

    def test_a_ledger_bearing_voucher_is_still_left_submitted(self):
        """The carve-out the force-delete must NOT widen into.

        Cancelling a voucher that has posted does not remove its GL/Payment Ledger
        rows -- it WRITES reversals -- and `delete_doc` does not take them with the
        parent, so forcing one of those through would turn an honestly-reported
        leak into orphaned ledger rows pointing at a `voucher_no` that no longer
        exists (#328). `_has_ledger_rows` is stubbed rather than posting a real
        voucher: the branch under test is the guard, not the accounting.
        """
        name = self._submitted_membership()
        self._delete_the_membership_type_row()

        probe = _base_probe()
        probe._has_ledger_rows = lambda doctype, docname: True

        doc_info = {"doctype": "Membership", "name": name, "cleanup_status": None}
        probe._cleanup_document_with_retry(doc_info)

        self.assertEqual("failed", doc_info["cleanup_status"])
        self.assertEqual(1, frappe.db.get_value("Membership", name, "docstatus"))


class CustomerCleanupMustNotStrandLedgerRowsTest(unittest.TestCase):
    """A posted invoice force-deleted out from under its GL rows is worse than a leak.

    `_cleanup_member_customers` -> `_cleanup_customer_dependencies` forces
    `docstatus = 2` on every Sales Invoice / Payment Entry belonging to a tracked
    Member's Customer and force-deletes it. `delete_doc` does NOT take the
    voucher's GL / Payment Ledger rows with it unless
    `Accounts Settings.delete_linked_ledger_entries` is on, and 0 is that field's
    doctype default (measured 0 here). `revert_series_if_last` then rewinds the
    naming series, so the NEXT invoice issued that name is born already linked to
    the leftovers (#328) -- measured worker-free, one reused ACC-SINV name
    carrying 2, then 4, then 6 GL Entry rows over three consecutive runs.

    **An orphan count is the wrong instrument for this** and reads 0 either way:
    once the name is reused the rows have a live parent again. This asserts on the
    specific voucher instead.

    Everything here is COMMITTED on purpose: that is the only state in which the
    delete survives the rollback that follows it in `tearDown`.
    """

    def setUp(self):
        self.created = []
        self.vouchers = []

    def tearDown(self):
        for doctype, name in reversed(self.created):
            try:
                if frappe.db.get_value(doctype, name, "docstatus") == 1:
                    frappe.db.set_value(doctype, name, "docstatus", 2, update_modified=False)
                    frappe.clear_document_cache(doctype, name)
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            except Exception:
                pass
        # The rows delete_doc will not take with it, whichever way this test went.
        for voucher in self.vouchers:
            for ledger in ("GL Entry", "Payment Ledger Entry"):
                try:
                    frappe.db.delete(ledger, {"voucher_no": voucher})
                except Exception:
                    pass
        frappe.db.commit()

    def test_a_posted_invoice_is_not_deleted_out_from_under_its_gl_rows(self):
        probe = _base_probe()
        probe._test_docs = []

        suffix = frappe.generate_hash(length=8)
        member = frappe.get_doc(
            {
                "doctype": "Member",
                "first_name": "Zzstrand",
                "last_name": suffix,
                "email": f"zzstrand.{suffix}@example.com",
                "contact_number": "+31612345678",
                "payment_method": "Bank Transfer",
                "status": "Active",
            }
        ).insert()
        self.created.append(("Member", member.name))

        invoice = probe.create_test_sales_invoice(member=member.name)
        invoice.submit()
        frappe.db.commit()
        self.created.append(("Sales Invoice", invoice.name))
        self.vouchers.append(invoice.name)

        gl_before = frappe.db.count(
            "GL Entry", {"voucher_type": "Sales Invoice", "voucher_no": invoice.name}
        )
        self.assertGreater(gl_before, 0, "fixture did not post: nothing to strand, nothing to prove")

        # The method under test finds the customer through the TRACKED Member.
        probe._test_docs = [{"doctype": "Member", "name": member.name, "cleanup_status": None}]
        probe._cleanup_member_customers()

        gl_after = frappe.db.count(
            "GL Entry", {"voucher_type": "Sales Invoice", "voucher_no": invoice.name}
        )
        self.assertFalse(
            gl_after and not frappe.db.exists("Sales Invoice", invoice.name),
            f"the invoice is gone and {gl_after} GL Entry row(s) still name it -- the series "
            "will rewind and hand that name to the next invoice, which is then born owning "
            "rows it never posted (#328)",
        )
        # The intended outcome, not merely the absence of the bad one: the voucher
        # and its rows go together. Leaving the voucher instead would be a leak
        # nothing here tracks, which is why this cleanup finishes the delete.
        self.assertFalse(frappe.db.exists("Sales Invoice", invoice.name))
        self.assertEqual(0, gl_after)


class DrainMustNotStrandLedgerRowsTest(unittest.TestCase):
    """The counterpart of the class above, for the OTHER base. This is #482.

    `VereningingenTestCase._cancel_if_submitted` refuses to cancel a ledger-bearing
    voucher, and `_cleanup_member_customers` finishes the job with
    `_purge_ledger_rows`. `EnhancedTestCase._remove_drained_record` had neither, and
    the docstring that cross-referenced them asserted they agreed.

    What it leaves behind is NOT the invoice's original ledger rows -- the
    captured-insert drain deletes those, because they were captured during the test.
    It is the REVERSALS the cancel itself writes, created after `_captured_inserts`
    was snapshotted, so nothing drains them and nothing counts them. Measured on
    test_site_3, one committed posted invoice through both drains end to end: seven
    submits recorded, parent gone, 2 GL + 1 PLE resident, run reported `OK`.

    And they do not merely sit there. `revert_series_if_last` rewinds the series, so
    the next voucher takes the same docname -- the same probe run twice produced one
    voucher_no owning 4 GL / 2 PLE, with the second invoice reading them at the moment
    it posted.

    COMMITTED on purpose, like its sibling: uncommitted, the drain's own pre-rollback
    erases the invoice and its rows together and there is nothing to strand.
    """

    def setUp(self):
        self.created = []
        self.vouchers = []

    def tearDown(self):
        for doctype, name in reversed(self.created):
            try:
                if frappe.db.get_value(doctype, name, "docstatus") == 1:
                    frappe.db.set_value(doctype, name, "docstatus", 2, update_modified=False)
                    frappe.clear_document_cache(doctype, name)
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            except Exception as e:
                get_harness_logger("drain-ledger").warning(
                    "could not clean up %s %s: %s", doctype, name, e
                )
        for voucher in self.vouchers:
            for ledger in ("GL Entry", "Payment Ledger Entry"):
                try:
                    frappe.db.delete(ledger, {"voucher_no": voucher})
                except Exception as e:
                    get_harness_logger("drain-ledger").warning(
                        "could not sweep %s for %s: %s", ledger, voucher, e
                    )
        frappe.db.commit()

    def _create_posted_invoice(self, probe=None):
        """One committed, submitted Sales Invoice, registered for tearDown."""
        if probe is None:
            probe = _base_probe()
            probe._test_docs = []
        suffix = frappe.generate_hash(length=8)
        member = frappe.get_doc(
            {
                "doctype": "Member",
                "first_name": "Zzdrain",
                "last_name": suffix,
                "email": f"zzdrain.{suffix}@example.com",
                "contact_number": "+31612345678",
                "payment_method": "Bank Transfer",
                "status": "Active",
            }
        ).insert()
        self.created.append(("Member", member.name))
        invoice = probe.create_test_sales_invoice(member=member.name)
        invoice.submit()
        frappe.db.commit()
        self.created.append(("Sales Invoice", invoice.name))
        self.vouchers.append(invoice.name)
        return invoice

    def test_the_drain_does_not_leave_ledger_rows_naming_a_deleted_voucher(self):
        probe = _base_probe()  # only to reach create_test_sales_invoice
        probe._test_docs = []
        drain = _probe()

        invoice = self._create_posted_invoice(probe)

        def ledger_counts():
            return {
                ledger: frappe.db.count(
                    ledger, {"voucher_type": "Sales Invoice", "voucher_no": invoice.name}
                )
                for ledger in ("GL Entry", "Payment Ledger Entry")
            }

        before = ledger_counts()
        self.assertGreater(
            before["GL Entry"], 0, "fixture did not post: nothing to strand, nothing to prove"
        )

        drain._remove_drained_record("Sales Invoice", invoice.name)

        after = ledger_counts()
        self.assertFalse(
            frappe.db.exists("Sales Invoice", invoice.name),
            "precondition: the drain is supposed to have deleted the voucher",
        )
        self.assertEqual(
            {"GL Entry": 0, "Payment Ledger Entry": 0},
            after,
            f"the voucher is gone and {after} still name it. Cancelling wrote reversals "
            f"({before} -> {after} before the sweep) and delete_doc took none of them; "
            "the series will rewind and hand that docname to the next invoice, which is "
            "then born owning rows it never posted (#482, #328)",
        )

    def _ledger_count(self, voucher):
        return sum(
            frappe.db.count(ledger, {"voucher_type": "Sales Invoice", "voucher_no": voucher})
            for ledger in ("GL Entry", "Payment Ledger Entry")
        )

    def test_ledger_rows_are_swept_when_the_delete_raises_after_removing_the_row(self):
        invoice = self._create_posted_invoice()
        self.assertGreater(self._ledger_count(invoice.name), 0, "fixture did not post")

        with mock.patch(
            "frappe.model.delete_doc.add_to_deleted_document",
            side_effect=RuntimeError("post-removal step failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "post-removal step failed"):
                _probe()._remove_drained_record("Sales Invoice", invoice.name)

        self.assertFalse(
            frappe.db.exists("Sales Invoice", invoice.name),
            "control: the raise has to land AFTER the row was removed",
        )
        self.assertEqual(
            self._ledger_count(invoice.name),
            0,
            "the voucher is gone and ledger rows still name it; the sweep must run "
            "even when the delete raised (#1158)",
        )

    def test_a_delete_that_raises_before_removing_the_row_sweeps_nothing(self):
        invoice = self._create_posted_invoice()

        with mock.patch(
            "frappe.model.delete_doc.check_permission_and_not_submitted",
            side_effect=RuntimeError("pre-removal step failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "pre-removal step failed"):
                _probe()._remove_drained_record("Sales Invoice", invoice.name)

        self.assertTrue(
            frappe.db.exists("Sales Invoice", invoice.name),
            "control: the raise has to land BEFORE the row was removed",
        )
        # The drain's own cancel ran first, so real ledger rows (originals plus
        # reversals) exist for a live parent; none may be touched.
        self.assertGreater(
            self._ledger_count(invoice.name),
            0,
            "a live voucher's ledger rows are not orphans and must survive",
        )

    def test_a_failing_sweep_does_not_mask_the_original_exception(self):
        invoice = self._create_posted_invoice()

        with mock.patch(
            "frappe.model.delete_doc.add_to_deleted_document",
            side_effect=RuntimeError("original delete failure"),
        ), mock.patch(
            "verenigingen.tests.fixtures.enhanced_test_factory.purge_ledger_rows",
            side_effect=ValueError("sweep failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "original delete failure"):
                _probe()._remove_drained_record("Sales Invoice", invoice.name)


class EnsureChapterRoleTrackingTest(EnhancedTestCase):
    """#1273: `EnhancedTestDataFactory.ensure_chapter_role()` tracked its row as
    `"Team Role"`, not `"Chapter Role"` -- `_drain_tracked_documents` matches
    tracked entries by `(doctype, name)`, so it could never find the real row
    under that wrong identity: not to skip it deliberately, not to delete it
    correctly either.

    `ensure_chapter_role` is a genuinely SHARED get-or-create -- it returns
    the EXISTING row by bare `role_name` with no per-call scoping, and many
    call sites across different test modules pass the same literal ("Board
    Member", "Chair", "Coverage Board Role", ...) expecting the same row
    back. That is exactly #1026's "genuinely shared master data" class (see
    `_get_or_create_income_account`'s Account tracking a few hundred lines
    above this file for the same contract). So the fix is not merely "track
    under the right doctype": it is `@shared_fixture` (exempts the
    captured-insert drain) PLUS `track_document(..., priority=-1)` under the
    real doctype (exempts the tracked drain too, per its priority contract).
    """

    def test_creates_a_row_tracked_under_its_own_doctype_at_skip_priority(self):
        role_name = f"Sweep Role {frappe.generate_hash(length=8)}"
        self.assertFalse(frappe.db.exists("Chapter Role", role_name))

        role = self.factory.ensure_chapter_role(role_name)
        self.addCleanup(
            lambda: frappe.delete_doc("Chapter Role", role.name, force=True, ignore_permissions=True)
        )

        tracked = [d for d in self.factory.created_documents if d["name"] == role.name]
        self.assertTrue(tracked, f"ensure_chapter_role never tracked {role.name!r} at all")
        self.assertEqual(
            tracked[0]["doctype"],
            "Chapter Role",
            f"tracked {role.name!r} as {tracked[0]['doctype']!r} -- the tracked drain "
            f"matches by (doctype, name) and can never find the real row under its "
            f"wrong doctype",
        )
        self.assertEqual(
            tracked[0]["priority"],
            -1,
            "Chapter Role rows from ensure_chapter_role are shared master data -- the "
            "same contract as _get_or_create_income_account's Account tracking -- so "
            "priority=-1 is required or the tracked drain strands the row for every "
            "later caller sharing the same role_name",
        )

        # Positive control: a second call with the same name must reuse the
        # shared row (existing get-or-create semantics), not create another.
        role_again = self.factory.ensure_chapter_role(role_name)
        self.assertEqual(
            role.name, role_again.name, "a second call with the same name must reuse the shared row"
        )

    def test_is_exempt_from_the_captured_insert_drain_too(self):
        """The tracked-drain half above is not the whole contract.

        Round-2 review: removing `@shared_fixture` from `ensure_chapter_role`
        (leaving the `priority=-1` tracked-drain exemption in place) left the
        test above GREEN, because it only ever asked the TRACKED drain's
        question. A live two-class probe showed that combination does NOT
        protect the row: `_install_insert_capture` (see its own docstring)
        captures every `Document.db_insert` call made during a test's body
        UNLESS it runs inside `suspend_insert_capture()` -- which only
        `@shared_fixture` (or an explicit `with suspend_insert_capture():`)
        provides. Mirrors `SharedFixturesAreNotCapturedTest`'s
        `test_capture_ignores_inserts_made_while_suspended` in this same
        file, but against the real harness capture this EnhancedTestCase's
        own `setUp()` already installed, not a standalone probe.
        """
        role_name = f"Sweep Role {frappe.generate_hash(length=8)}"
        role = self.factory.ensure_chapter_role(role_name)
        self.addCleanup(
            lambda: frappe.delete_doc("Chapter Role", role.name, force=True, ignore_permissions=True)
        )

        captured_names = [name for _doctype, name in self._captured_inserts]
        self.assertNotIn(
            role.name,
            captured_names,
            "ensure_chapter_role's row was captured by the insert-capture hook -- "
            "@shared_fixture must suspend capture for the whole insert, or the "
            "captured-insert drain claims this shared row for whichever test "
            "happened to create it first and deletes it out from under every "
            "later caller sharing the same role_name",
        )


class BoardApproverRoleSurvivesTheDrainTest(unittest.TestCase):
    """#1297: `create_test_board_member()` default role ("Test Board Approver Admin")
    is a literal, so it is shared across tests and runs -- but it was tracked at
    priority=3, so the tracked drain deleted it at the end of whichever test built
    it, and the captured-insert drain claimed it too.

    Two instances of a real EnhancedTestCase, as in ItemGroupSurvivesTheTrackedDrainTest:
    the first builds the seat and tears down, the second (a later class in the
    shard) must still find the role.
    """

    ROLE = "Test Board Approver Admin"

    def setUp(self):
        # #3961: the hand-driven EnhancedTestCase setUp() calls below run outside any class lifecycle.
        restore_local_flags_on_cleanup(self)

    def _seat_default_role_1297(self, case, **kwargs):
        # Unique chapter: a committed seat leaves a board row linking the role, and a
        # shared chapter would then fail link validation once the role is cleaned up.
        chapter = case.ensure_test_chapter(f"TEST 1297 Board {frappe.generate_hash(length=6)}")
        return case.create_test_board_member(chapter.name, **kwargs)

    def _create_committed_seat(self, case):
        """A test whose body commits, as the real callers' paths do. An
        uncommitted role is undone by the drain's own rollback whether or not the
        tracked drain deletes it, so only a committed one can show the defect."""
        seat = self._seat_default_role_1297(case)
        frappe.db.commit()
        return seat

    def _cleanup_default_role_1297(self):
        frappe.db.delete("Chapter Board Member", {"chapter_role": self.ROLE})
        if frappe.db.exists("Chapter Role", self.ROLE):
            frappe.db.delete("Chapter Role", {"name": self.ROLE})
        frappe.db.commit()

    def test_the_default_role_survives_the_first_tests_teardown(self):
        class _Case(EnhancedTestCase):
            def runTest(self):
                pass

        # Start from a state where THIS call builds the role, the only path that
        # tracks it.
        self.addCleanup(self._cleanup_default_role_1297)
        self._cleanup_default_role_1297()

        first = _Case()
        first.setUp()
        try:
            seat = self._create_committed_seat(first)
            self.assertEqual(self.ROLE, seat.chapter_role)
            self.assertTrue(frappe.db.exists("Chapter Role", self.ROLE), "nothing to prove")
        finally:
            first.tearDown()

        self.assertTrue(
            frappe.db.exists("Chapter Role", self.ROLE),
            "the shared default board-approver role was deleted by the first "
            "test's drain; a later class's setUpClass/seat now finds it gone (#1297)",
        )

        second = _Case()
        second.setUp()
        try:
            self.assertTrue(frappe.db.exists("Chapter Role", self.ROLE))
            self.assertEqual(self.ROLE, self._create_committed_seat(second).chapter_role)
        finally:
            second.tearDown()

    def test_a_caller_chosen_role_is_still_drained_while_the_default_survives(self):
        """Only the DEFAULT name is shared; a custom name is that test's own row."""

        class _Case(EnhancedTestCase):
            def runTest(self):
                pass

        custom = f"Sweep Board Role {frappe.generate_hash(length=8)}"
        self.addCleanup(self._cleanup_default_role_1297)
        self._cleanup_default_role_1297()
        case = _Case()
        case.setUp()
        try:
            self._seat_default_role_1297(case, role_name=custom)
            self._create_committed_seat(case)
            self.assertTrue(frappe.db.exists("Chapter Role", custom), "nothing to prove")
        finally:
            case.tearDown()
        self.addCleanup(
            lambda: frappe.db.exists("Chapter Role", custom)
            and frappe.delete_doc("Chapter Role", custom, force=True, ignore_permissions=True)
        )

        self.assertFalse(
            frappe.db.exists("Chapter Role", custom),
            "a caller-chosen role was not drained at teardown (#1297 round 2)",
        )
        self.assertTrue(frappe.db.exists("Chapter Role", self.ROLE), "the default role must survive")

    def test_a_stale_default_role_is_repaired_not_reused(self):
        """A leftover default row that is inactive / Basic would grant the seat nothing."""

        class _Case(EnhancedTestCase):
            def runTest(self):
                pass

        self.addCleanup(self._cleanup_default_role_1297)
        self._cleanup_default_role_1297()
        frappe.get_doc(
            {"doctype": "Chapter Role", "role_name": self.ROLE, "permissions_level": "Basic", "is_active": 0}
        ).insert()
        case = _Case()
        case.setUp()
        try:
            self._seat_default_role_1297(case)
            level, active = frappe.db.get_value("Chapter Role", self.ROLE, ["permissions_level", "is_active"])
            self.assertEqual(("Admin", 1), (level, active))
        finally:
            case.tearDown()

    def test_the_role_is_not_claimed_by_the_captured_insert_drain(self):
        class _Case(EnhancedTestCase):
            def runTest(self):
                pass

        self.addCleanup(self._cleanup_default_role_1297)
        self._cleanup_default_role_1297()
        case = _Case()
        case.setUp()
        try:
            self._seat_default_role_1297(case)
            self.assertNotIn(self.ROLE, [n for _d, n in case._captured_inserts])
        finally:
            case.tearDown()


class ClassFixturesSurviveTheDrainRollbackTest(unittest.TestCase):
    """A test's teardown may discard the TEST's rows. Not the CLASS's.

    `setUpClass` fixtures are routinely left uncommitted -- `FrappeTestCase`'s only
    rollback is one `addClassCleanup(_rollback_db)`, so they are cleaned up at the
    end of the class and nothing before that is supposed to touch them.

    The drain's transaction-wide rollback is reached only when a tracked document
    still exists, which is why a class whose tests track nothing has always been
    safe. Making that rollback unconditional -- an easy thing to do while moving
    it out of the per-document loop -- kills those fixtures after the FIRST test
    and every later test in the class dies on `_validate_links`. Measured in CI:
    6 of 12 shards red exactly that way, e.g.

        Could not find Chapter: Test Chapter 1 - 68755102

    So this pins the CONDITION, not the placement. It is the #330 failure mode and
    it is one line away at all times.
    """

    def setUp(self):
        self.seen = []
        self.fixture = None

    def tearDown(self):
        if self.fixture:
            try:
                frappe.delete_doc("Territory", self.fixture, force=True, ignore_permissions=True)
            except Exception:
                pass
        frappe.db.commit()

    def test_an_uncommitted_setupclass_fixture_outlives_the_first_teardown(self):
        from verenigingen.tests.utils.base import VereningingenTestCase

        outer = self

        # Defined INSIDE the method: unittest collects TestCase subclasses by type,
        # so a module-level class with test_* methods would be run by the loader
        # as well as by this test.
        class _TwoTestsSharingAClassFixture(VereningingenTestCase):
            @classmethod
            def setUpClass(cls):
                super().setUpClass()
                # Deliberately NOT committed -- that is the state under test, and
                # the state most setUpClass fixtures in this app are in.
                cls.fixture = frappe.get_doc(
                    {
                        "doctype": "Territory",
                        "territory_name": f"zzclassfix-{frappe.generate_hash(length=6)}",
                        "parent_territory": "All Territories",
                    }
                ).insert().name
                outer.fixture = cls.fixture

            def test_a_first(self):
                # Tracks nothing, like the six classes CI went red on.
                outer.seen.append(bool(frappe.db.exists("Territory", self.fixture)))

            def test_b_second(self):
                outer.seen.append(bool(frappe.db.exists("Territory", self.fixture)))

        result = unittest.TestResult()
        unittest.TestLoader().loadTestsFromTestCase(_TwoTestsSharingAClassFixture).run(result)

        self.assertEqual([], result.errors + result.failures)
        self.assertEqual(
            [True, True],
            outer.seen,
            "a teardown discarded a fixture its setUpClass owns; every test after the "
            "first in that class now fails link validation on it",
        )


def _territory(name_prefix, parent="All Territories", is_group=0):
    """A cheap, real, deletable document. Same fixture the drain tests above use.

    A node that is to be somebody's parent must pass ``is_group=1``: frappe 16.68
    (8d43b566dc) refuses a child under a leaf (#4675).
    """
    if parent == "All Territories":
        # The callers below are plain `unittest.TestCase`, so nothing seeds the
        # root for them and a fresh reinstall has none (#516).
        ensure_root_territory()
    return frappe.get_doc(
        {
            "doctype": "Territory",
            "territory_name": f"{name_prefix}-{frappe.generate_hash(length=6)}",
            "parent_territory": parent,
            "is_group": is_group,
        }
    ).insert()


class CleanupManagerFinishesWhatItStartedTest(unittest.TestCase):
    """One undeletable document must not abandon the cleanup of every other.

    `TestCleanupManager.cleanup` (`tests/utils/factories.py`) is what
    `TestDataBuilder.cleanup()` calls, and what several suites call from their own
    `tearDown`. On the FIRST document it could not delete it issued a
    transaction-wide `frappe.db.rollback()` and **raised**, so none of the
    remaining registered documents were cleaned up at all (#483).

    The raise is worse than losing the rest of this loop. Four of the five
    `tearDown`s that call it do so BEFORE `super().tearDown()` and do not wrap it,
    so the exception also skips the base class's entire teardown: the drain, the
    Error Log capture, the leak report and the mock restoration. A cleanup that
    cannot delete one row took the whole teardown with it.

    Why the undeletable row is a parent with a child: `delete_doc` runs
    `on_trash` before it deletes anything, and `force=True` does not bypass it
    (it bypasses the *link* check). `NestedSet.on_trash` throws
    `NestedSetChildExistsError` before mutating anything, so this is a real,
    deterministic delete failure with no partial state and nothing mocked.
    """

    def setUp(self):
        self.created = []

    def tearDown(self):
        for doctype, name in reversed(self.created):
            try:
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            except Exception:
                pass
        frappe.db.commit()

    def test_a_failed_delete_does_not_abandon_the_remaining_documents(self):
        """Both rows are COMMITTED on purpose.

        An uncommitted row is destroyed by the transaction-wide rollback as well,
        so "the second row is gone" would read the same whether the loop deleted
        it or the rollback erased it -- a test that passes on the defect. Committed,
        only a real delete can remove it.
        """
        from verenigingen.tests.utils.factories import TestCleanupManager

        parent = _territory("zzmgr-undeletable", is_group=1)
        child = _territory("zzmgr-child", parent=parent.name)
        frappe.db.commit()
        self.created.append(("Territory", parent.name))
        self.created.append(("Territory", child.name))

        manager = TestCleanupManager()
        # Registration order decides attempt order: cleanup walks the stack in
        # reverse, so the parent -- the one that cannot be deleted while its child
        # exists -- is attempted first, and the child proves the loop continued.
        manager.register("Territory", child.name)
        manager.register("Territory", parent.name)

        errors = manager.cleanup()

        self.assertFalse(
            frappe.db.exists("Territory", child.name),
            "cleanup stopped at the first document it could not delete and left "
            "every other registered document on the site",
        )
        self.assertTrue(frappe.db.exists("Territory", parent.name))
        self.assertEqual(
            [parent.name],
            [e["name"] for e in errors],
            "the failure must be returned to the caller, not thrown away",
        )

    def test_a_failed_delete_is_reported_where_ci_can_read_it(self):
        """Not raising must not mean not saying anything.

        The old `raise` was destructive but loud -- an exception in `tearDown`
        errors the test. Collecting the failure and continuing trades that for
        silence unless it is announced, and all eight call sites discard the returned
        list (five tearDowns, three mid-test). `frappe.logger()` would not do: it writes only to
        `logs/frappe.log`, which CI never uploads (#485).

        Asserted on the record rather than on captured stderr. `redirect_stderr` here
        would work now -- the handler resolves `sys.stderr` at emit time since #514,
        having previously bound whatever it was at first-configure, which made a
        capture in this test an instrument that could not fail -- but the record is
        still the narrower assertion: it says this cleanup logged this failure, not
        that something wrote to stderr. That the handler writes to stderr at all, and
        follows it across the runner's per-test swap, is pinned separately in
        `test_harness_logger`.
        """
        from verenigingen.tests.harness_logger import LOGGER_NAME
        from verenigingen.tests.utils.factories import TestCleanupManager

        parent = _territory("zzmgr-reported", is_group=1)
        child = _territory("zzmgr-reported-child", parent=parent.name)
        frappe.db.commit()
        self.created.append(("Territory", parent.name))
        self.created.append(("Territory", child.name))

        manager = TestCleanupManager()
        manager.register("Territory", parent.name)

        # No "configure the logger first" line here on purpose. `assertLogs` really does
        # take the handler away and cannot put a "configured once" flag back, but that is
        # fixed at the source now -- `harness_logger._configured_logger` guards on
        # whether OUR handler is still attached, and
        # `AssertLogsMustNotDegradeTheLoggerTest` pins it. A workaround here would only
        # protect the author who knew to write it.
        with self.assertLogs(LOGGER_NAME, level="ERROR") as logged:
            manager.cleanup()

        self.assertTrue(
            any(parent.name in line for line in logged.output),
            f"a cleanup failure nobody can read is the swallow this replaced: {logged.output}",
        )


class CleanupManagerDoesNotDiscardRowsItDoesNotOwnTest(unittest.TestCase):
    """A failed delete may undo its own work. Not the rest of the transaction.

    `frappe.db.rollback()` in a cleanup path discards every uncommitted row in the
    connection, and the rows a test's cleanup did not create are not its to
    discard: uncommitted `setUpClass` fixtures belong to the class, and
    `builder.cleanup()` is also called mid-test at three call sites, where a
    rollback takes the test's own `setUp` with it. Measured in CI when the drain's rollback
    was widened this way: 6 of 12 shards red, every failure a second-and-later
    test of a class failing `_validate_links` on its own class fixture (#330,
    re-created in #486 and reverted).

    A savepoint per delete undoes the failed attempt and nothing else.
    """

    def setUp(self):
        self.created = []

    def tearDown(self):
        for doctype, name in reversed(self.created):
            try:
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            except Exception:
                pass
        frappe.db.commit()

    def test_a_failed_delete_leaves_an_uncommitted_bystander_alone(self):
        """The bystander is UNCOMMITTED on purpose -- that is the whole failure mode.

        A committed row survives any rollback, so a suite that commits its fixtures
        cannot see this defect at all.
        """
        from verenigingen.tests.utils.factories import TestCleanupManager

        parent = _territory("zzmgr-bystander-blocker", is_group=1)
        child = _territory("zzmgr-bystander-child", parent=parent.name)
        frappe.db.commit()
        self.created.append(("Territory", parent.name))
        self.created.append(("Territory", child.name))

        bystander = _territory("zzmgr-bystander")
        self.created.append(("Territory", bystander.name))

        manager = TestCleanupManager()
        manager.register("Territory", parent.name)
        manager.cleanup()

        self.assertTrue(
            frappe.db.exists("Territory", bystander.name),
            "cleanup rolled the whole transaction back over one failed delete and "
            "discarded a row it never owned",
        )


class CleanupManagerCommitMakesDeletesDurableTest(unittest.TestCase):
    """`cleanup()`'s deletes live inside the test transaction (#489).

    Every caller runs `builder.cleanup()` from its own `tearDown`, and the base
    teardown's first act is one transaction-wide `frappe.db.rollback()`
    (`_rollback_once_before_draining`, `tests/utils/base.py`). That rollback puts
    back every row the builder deleted that had been committed before the
    delete. `cleanup()` returning `[]` is not evidence the rows are gone -- same
    shape as the `cleanup_status == "skipped"` instrument that hid #486.

    `cleanup(commit=True)` is opt-in, not the new default. Three call sites
    invoke `builder.cleanup()` MID-TEST (`test_member_api.py`,
    `test_member_controller.py` x2) to clear a uniqueness collision before
    building a second fixture at the same address. An unconditional commit
    there would also commit every OTHER uncommitted row already pending in the
    connection at that point -- including uncommitted `setUpClass` fixtures the
    rest of the class still needs alive until `addClassCleanup(_rollback_db)` --
    turning a same-test delete into a same-CLASS leak (the #330 failure mode).
    Those three keep today's behaviour by passing nothing; the five `tearDown`
    callers pass `commit=True`, and ALL FIVE call `super().tearDown()` FIRST.

    THAT ORDER IS LOAD-BEARING, not a style choice, and a skeptical review of an
    earlier version of this fix caught it empirically: passing `commit=True`
    BEFORE `super().tearDown()` (the first shape this fix shipped with) leaked
    every OTHER uncommitted row a test had left pending -- 18 extra Chapter rows
    and 17 extra Membership Dues Schedule rows in one 17-test module, reproduced
    twice -- because `_rollback_once_before_draining()` never got the chance to
    discard them first. `test_the_commit_ordering_contract_*` below pins that
    ordering directly, and is what would have caught it: the two tests above
    only drive `TestCleanupManager` in isolation and are green either way.
    """

    def setUp(self):
        self.created = []

    def tearDown(self):
        for doctype, name in reversed(self.created):
            try:
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            except Exception:
                pass
        frappe.db.commit()

    def _create_committed_territory(self, label):
        """A COMMITTED, tracked Territory -- the shape #489 is about.

        Named with the `_create` prefix (like `_territory` itself is not, since it
        is a bare module function used across many classes) so this method's own
        `frappe.db.commit()` reads as the exempt fixture-setup shape
        `scan_order_dependence.py` already recognises, rather than a second,
        new COMMIT finding next to the one every sibling test class in this file
        already carries inline.
        """
        doc = _territory(label)
        frappe.db.commit()
        self.created.append(("Territory", doc.name))
        return doc

    def test_default_cleanup_is_undone_by_a_later_rollback(self):
        """Control: the untouched default is still the bug (#489), not silently fixed.

        Both rows are COMMITTED on purpose -- an uncommitted one is destroyed by
        the rollback either way, so "the row is back" would read the same
        whether cleanup's delete was undone or never durable to begin with.
        """
        from verenigingen.tests.utils.factories import TestCleanupManager

        victim = self._create_committed_territory("zzmgr-489-default")

        manager = TestCleanupManager()
        manager.register("Territory", victim.name)
        errors = manager.cleanup()

        self.assertEqual([], errors, "precondition: the cleanup itself must not fail")
        self.assertFalse(
            frappe.db.exists("Territory", victim.name), "precondition: cleanup must delete it first"
        )

        # Stand-in for `_rollback_once_before_draining`'s transaction-wide rollback.
        frappe.db.rollback()

        self.assertTrue(
            frappe.db.exists("Territory", victim.name),
            "the row was not resurrected by the rollback -- either the default "
            "already commits (a silent, undocumented behaviour change for the "
            "three mid-test callers) or this control is not exercising #489",
        )

    def test_committed_cleanup_survives_a_later_rollback(self):
        """`cleanup(commit=True)` makes the delete durable against a later rollback."""
        from verenigingen.tests.utils.factories import TestCleanupManager

        victim = self._create_committed_territory("zzmgr-489-commit")

        manager = TestCleanupManager()
        manager.register("Territory", victim.name)
        errors = manager.cleanup(commit=True)

        self.assertEqual([], errors, "precondition: the cleanup itself must not fail")

        # Stand-in for `_rollback_once_before_draining`'s transaction-wide rollback.
        frappe.db.rollback()

        self.assertFalse(
            frappe.db.exists("Territory", victim.name),
            "cleanup(commit=True) must survive a later rollback -- otherwise the "
            "delete is exactly as durable as the untouched default (#489)",
        )

    def test_the_commit_ordering_contract_committing_before_the_rollback_leaks(self):
        """Control: `commit=True` BEFORE a pending rollback leaks what the rollback owned.

        This is the regression a skeptical review found in an earlier version of
        this fix: `builder.cleanup(commit=True)` called from a test's own
        `tearDown`, BEFORE `super().tearDown()`, commits not just this cleanup's
        registered deletes but every OTHER uncommitted row already pending in the
        connection -- including a row this cleanup never registered and knows
        nothing about. `bystander` stands in for one of those (an untracked
        Chapter or Membership Dues Schedule row, in the real regression).
        """
        from verenigingen.tests.utils.factories import TestCleanupManager

        victim = self._create_committed_territory("zzmgr-489-order-bad-victim")

        # Uncommitted on purpose: this is the row `_rollback_once_before_draining`
        # would discard if it ran BEFORE the commit below, same as any other
        # fixture a test builds without registering it anywhere.
        bystander = _territory("zzmgr-489-order-bad-bystander")
        self.created.append(("Territory", bystander.name))

        manager = TestCleanupManager()
        manager.register("Territory", victim.name)
        manager.cleanup(commit=True)

        # WRONG order: the stand-in for the base teardown's rollback runs AFTER
        # the commit above already made everything durable, so it has nothing
        # left to discard.
        frappe.db.rollback()

        self.assertTrue(
            frappe.db.exists("Territory", bystander.name),
            "commit=True before the rollback must make the bystander permanent "
            "too -- if this is False, the control no longer demonstrates the "
            "hazard `cleanup(commit=True)`'s docstring warns about",
        )

    def test_the_commit_ordering_contract_committing_after_the_rollback_does_not_leak(self):
        """`commit=True` called AFTER a pending rollback leaks nothing extra.

        Same two rows as the control above, same registration -- only the order
        of the rollback and the commit is swapped, matching what all five
        `tearDown` callers now do: `super().tearDown()` (which is what
        `frappe.db.rollback()` stands in for here) first, `builder.cleanup(
        commit=True)` after.
        """
        from verenigingen.tests.utils.factories import TestCleanupManager

        victim = self._create_committed_territory("zzmgr-489-order-good-victim")

        bystander = _territory("zzmgr-489-order-good-bystander")
        self.created.append(("Territory", bystander.name))

        manager = TestCleanupManager()
        manager.register("Territory", victim.name)

        # RIGHT order: the stand-in for the base teardown's rollback runs FIRST,
        # discarding the uncommitted bystander while it is still discardable.
        frappe.db.rollback()

        manager.cleanup(commit=True)

        self.assertFalse(
            frappe.db.exists("Territory", bystander.name),
            "the bystander must not survive -- if it does, cleanup(commit=True) "
            "is committing more than its own registered deletes",
        )
        self.assertFalse(
            frappe.db.exists("Territory", victim.name),
            "the registered victim must still be durably deleted in the correct "
            "order too, not just in the (wrong) order the other control uses",
        )

    def test_builder_cleanup_forwards_commit_to_the_manager(self):
        """`TestDataBuilder.cleanup(commit=...)` must reach `TestCleanupManager`.

        Every real caller goes through `TestDataBuilder`, not
        `TestCleanupManager` directly -- the two tests above pin the manager in
        isolation and would not notice `TestDataBuilder.cleanup` silently
        dropping the keyword.
        """
        from verenigingen.tests.utils.factories import TestDataBuilder

        builder = TestDataBuilder()
        victim = self._create_committed_territory("zzmgr-489-threading")
        builder._cleanup_manager.register("Territory", victim.name)

        builder.cleanup(commit=True)
        frappe.db.rollback()

        self.assertFalse(
            frappe.db.exists("Territory", victim.name),
            "TestDataBuilder.cleanup(commit=True) did not survive a later "
            "rollback -- the keyword is not reaching TestCleanupManager.cleanup",
        )


class CoreFactoryCleanupCommitMakesDeletesDurableTest(unittest.TestCase):
    """`CoreTestDataFactory.cleanup()` has the same #489 shape (#842).

    Its per-test callers run `self.factory.cleanup()` and then `super().tearDown()`,
    whose first act is a transaction-wide rollback. A tracked row that was COMMITTED
    before the delete (production code under test commits) is put back by it.
    `cleanup(commit=True)` is opt-in for the same reason as #489's: a mid-test caller
    would otherwise commit every other pending row. Callers passing it MUST run
    `super().tearDown()` first, never before.
    """

    def setUp(self):
        self.created = []

    def tearDown(self):
        for doctype, name in reversed(self.created):
            try:
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            except Exception:
                pass
        frappe.db.commit()

    def _create_committed_territory_842(self, label):
        """A COMMITTED Territory (an uncommitted row is destroyed by a rollback either way)."""
        doc = _territory(label)
        frappe.db.commit()
        self.created.append(("Territory", doc.name))
        return doc

    def _create_tracking_core_factory_842(self, name):
        from verenigingen.tests.fixtures.test_data_factory import CoreTestDataFactory

        factory = CoreTestDataFactory(cleanup_on_exit=False)
        factory.track_doc("Territory", name)
        return factory

    def test_default_cleanup_is_undone_by_a_later_rollback(self):
        """Control: the untouched default still exhibits #842 (so the red below is real)."""
        victim = self._create_committed_territory_842("zzcore-842-default")
        self._create_tracking_core_factory_842(victim.name).cleanup()
        self.assertFalse(frappe.db.exists("Territory", victim.name), "precondition: deleted first")

        frappe.db.rollback()  # stand-in for the base teardown's rollback

        self.assertTrue(
            frappe.db.exists("Territory", victim.name),
            "default cleanup() no longer resurrects -- the control is not exercising #842",
        )

    def test_committed_cleanup_survives_a_later_rollback(self):
        victim = self._create_committed_territory_842("zzcore-842-commit")
        self._create_tracking_core_factory_842(victim.name).cleanup(commit=True)

        frappe.db.rollback()

        self.assertFalse(
            frappe.db.exists("Territory", victim.name),
            "cleanup(commit=True) did not survive a later rollback (#842)",
        )

    def test_converted_teardowns_run_super_before_cleanup_commit(self):
        """Ordering contract (#489/#842): `cleanup(commit=True)` only AFTER `super().tearDown()`.

        The commit is connection-wide; before the base teardown's rollback it would make
        every other uncommitted row permanent. Source-order check on the converted
        tearDown (EdgeCaseScalabilityTest; BackgroundJobScalabilityTest's was deleted in #3025),
        since the ordering is a property of the CALLERS, not of the factory.
        """
        import ast
        import os

        path = os.path.join(os.path.dirname(__file__), "payment", "test_payment_history_scalability.py")
        with open(path) as handle:
            tree = ast.parse(handle.read())

        checked = []
        for node in ast.walk(tree):
            if not (isinstance(node, ast.FunctionDef) and node.name == "tearDown"):
                continue
            super_line = commit_line = None
            for call in ast.walk(node):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
                    continue
                if call.func.attr == "cleanup" and any(
                    kw.arg == "commit" and getattr(kw.value, "value", None) is True for kw in call.keywords
                ):
                    commit_line = call.lineno
                if (
                    call.func.attr == "tearDown"
                    and isinstance(call.func.value, ast.Call)
                    and getattr(call.func.value.func, "id", None) == "super"
                ):
                    super_line = call.lineno
            if commit_line is not None:
                self.assertIsNotNone(super_line, "a commit=True tearDown must call super().tearDown()")
                self.assertLess(super_line, commit_line, f"tearDown at line {node.lineno}: commit before super")
                checked.append(node.lineno)

        self.assertEqual(
            1, len(checked), "control: expected exactly the one converted tearDown (EdgeCaseScalabilityTest)"
        )


class _BorrowedChapterFixture:
    """Committed-chapter plumbing shared by the two borrowed-fixture suites.

    Factored out rather than copied because the two suites below need
    byte-identical seeding: one asserts the borrowed chapter SURVIVES cleanup
    (#498), the other asserts what the builder does when that same chapter can no
    longer be saved (#515). The second is only a statement about the first for as
    long as they are seeded the same way, and a copy would drift silently -- no
    ratchet would say so. `duplicate_helper_validator` in particular would not:
    `_by_name` counts FILES, not definitions (its own comment says so), and both
    suites live in this one file, so a second `_seed_chapter` here is invisible to
    it. Measured with a control: two definitions in one file -> census `{}`; the
    same two split across two files -> census reports the name.
    """

    def setUp(self):
        # super() is a no-op against `unittest.TestCase`, but this is a mixin: if it
        # is ever mixed into `EnhancedTestCase`/`VereningingenTestCase`, omitting it
        # would silently skip that base's fixture setup and per-test drains.
        super().setUp()
        self.created = []
        self.suffix = frappe.generate_hash(length=6)

    def tearDown(self):
        for doctype, name in reversed(self.created):
            try:
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            except Exception as e:
                # These fixtures are COMMITTED, so a failure here is permanent site
                # dirt. That is the one case where a silent `pass` costs something.
                get_harness_logger("borrowed-fixture").warning(
                    "could not clean up %s %s: %s", doctype, name, e
                )
        frappe.db.commit()
        # AFTER the commit, for the same reason as setUp: a real base's tearDown may
        # roll back, which would undo an uncommitted delete of a committed fixture.
        super().tearDown()

    def _region(self):
        """Resolve the region `with_chapter` would resolve, creating it if absent.

        Through the shared owner (#406): this used to be its own `region_code ==
        "TR"` get-or-create, which is the predicate that collides on the shared
        `test-region` docname whenever a "TST"/"TSTRG" writer got there first.

        Deliberately NOT tracked for deletion any more. It used to be, on the
        grounds that "the Region it may create is tracked" -- but this fixture's
        tearDown COMMITS its deletes, so on a cold site the first class to call
        this would create the shared region and then permanently remove it from
        every later class in the shard. That is #330 with a different doctype.
        """
        return ensure_test_region()

    def _seed_chapter(self, label="Borrowed"):
        """Create a chapter THROUGH the builder, then commit it.

        Through the builder on purpose: it is the same insert a real shared
        fixture goes through, so nothing here can diverge from the code path the
        borrowing test then takes.
        """
        from verenigingen.tests.utils.factories import TestDataBuilder

        name = f"Test {label} Chapter {self.suffix}"
        TestDataBuilder().with_chapter(name=name, region=self._region())
        frappe.db.commit()
        self.created.append(("Chapter", name))
        return name


class BuilderRegistersOnlyWhatItCreatedTest(_BorrowedChapterFixture, unittest.TestCase):
    """A fixture the builder only BORROWED must survive `builder.cleanup()`.

    `TestDataBuilder.with_chapter` is a get-or-create whose two branches converged
    on one unconditional `register(...)`, so a test that merely *reused* the shared
    chapter `tests/utils/setup_helpers.py` builds for the whole suite registered it
    for deletion, and `builder.cleanup()` deleted it (#498).

    It stayed invisible because the delete never stuck: `cleanup()` does not commit
    (#489), so the base teardown's rollback puts the row back. The two defects
    cancel, which is why #489 cannot be fixed on its own -- give `cleanup()` the
    commit it asks for and the shared chapter is deleted for real, taking every
    later test that resolves it with it (#330, #390).

    The borrowed row is COMMITTED on purpose. An uncommitted one is erased by
    cleanup's own rollback path too, so "the chapter is gone" would read the same
    whether the loop deleted it or a rollback swallowed it -- a test that passes on
    the defect.
    """

    def test_a_chapter_the_builder_only_reused_survives_its_cleanup(self):
        from verenigingen.tests.utils.factories import TestDataBuilder

        name = self._seed_chapter()

        borrower = TestDataBuilder()
        borrower.with_chapter(name=name, region=self._region())
        failures = borrower.cleanup()

        self.assertEqual([], failures, "precondition: the cleanup itself must not fail")
        self.assertTrue(
            frappe.db.exists("Chapter", name),
            "the builder registered a chapter it did not create, so cleanup() "
            "deleted shared master data (#498)",
        )

    def test_a_chapter_the_builder_did_create_is_still_deleted(self):
        """The control: the fix must not be "stop registering chapters"."""
        from verenigingen.tests.utils.factories import TestDataBuilder

        name = f"Test Owned Chapter {self.suffix}"
        owner = TestDataBuilder()
        owner.with_chapter(name=name, region=self._region())
        frappe.db.commit()
        self.created.append(("Chapter", name))

        self.assertTrue(frappe.db.exists("Chapter", name), "precondition")
        failures = owner.cleanup()

        self.assertEqual([], failures)
        self.assertFalse(
            frappe.db.exists("Chapter", name),
            "a chapter the builder created must still be cleaned up",
        )


class BuilderMustNotSilentlyDropTheChapterLinkageTest(
    _BorrowedChapterFixture, unittest.TestCase
):
    """`with_member` must not hand back a member with no chapter linkage (#515).

    `TestDataBuilder.with_member` appends a `Chapter Member` row to the chapter in
    `self._data` and saves it. `chapter.save()` re-validates the WHOLE Chapter, so
    one persisted row whose link no longer resolves makes that save raise
    `LinkValidationError` -- and it keeps raising for every later member on that
    chapter. The builder used to answer that with `except
    frappe.LinkValidationError: pass`, returning a member with no linkage from a
    call asked for both, so the caller's NEXT line failed naming the wrong cause:
    `test_member_controller.test_chapter_mixin_methods` asserts
    `db.get_value("Chapter Member", {"member": member.name}, "parent") == chapter.name`
    immediately afterwards.

    Measured on test_site_5, both halves with a control:

      append a row with a dead member link, save   -> LinkValidationError
      PERSIST that row, append a VALID member, save -> LinkValidationError
                                                       ("Could not find Row #999:
                                                        Member: ...")

    The swallow was NOT load-bearing. Measured on test_site_2 with the handler
    replaced by a bare `raise`, `controllers.test_member_controller` (21) and
    `comprehensive.test_comprehensive_suite_demo` (13, 4 skipped) both still pass,
    while this suite errors -- the control that proves the handler is reachable and
    the other two runs are not vacuous. So the builder now re-raises, chained, with
    the chapter and member the framework's own message omits.

    What this suite does NOT claim. The exception is NOT specific to the roster:
    `Chapter` links `chapter_head`, `region`, `cost_center`, `department` and
    `default_board_role_profile` and carries three more child tables, and a
    dangling `Chapter Board Member.volunteer` raises the same exception out of the
    same `save()` (test_site_2 has 2 such rows, verified). Nor is a stale roster row
    hypothetical: dangling `Chapter Member.member` rows exist on three of five local
    test sites (test_site_2 72 of 91, test_site_3 18 of 225, test_site_4 40 of 1284;
    0 of 716 on test_site_5, measured 2026-08-23). What has no current instance is a
    dangling row on a chapter this builder can BORROW -- 0 on all five. `Member.on_trash`
    -> `MemberCleanupService` force-deleting a member's roster rows
    (`member_cleanup_service.py:220-227`, swallowing its own failures through a bare
    `frappe.logger().error`) is ONE route to such a row; 130 dangling rows across
    three sites say it is not the only one. This test plants the condition rather
    than waiting for it.
    """

    def _plant_stale_roster_row(self, chapter_name):
        """Commit a roster row whose `member` does not resolve.

        Written with raw SQL on purpose: every doc-level route to this state
        (`append` + `save`, `frappe.get_doc(...).insert()`) is exactly the
        validation being defeated, so it cannot produce the row. Committed because
        an uncommitted one is erased by the builder's own transaction, which would
        make this test pass on the defect.
        """
        row = f"stale-515-{self.suffix}"
        frappe.db.sql(
            """INSERT INTO `tabChapter Member`
                   (name, parent, parenttype, parentfield, idx, member, enabled,
                    status, creation, modified, owner, modified_by)
               VALUES (%s, %s, 'Chapter', 'members', 1, %s, 1, 'Active',
                       %s, %s, 'Administrator', 'Administrator')""",
            # frappe.utils.now(), not MariaDB's NOW(): NOW() truncates to whole
            # seconds, and `modified` is compared to the microsecond elsewhere
            # (#453/#456). Irrelevant for a row this test deletes, but the shape is
            # the one that has cost this repo twice.
            (row, chapter_name, f"Member-Does-Not-Exist-{self.suffix}", now(), now()),
        )
        frappe.db.commit()
        self.created.append(("Chapter Member", row))
        return row

    def test_a_chapter_linkage_the_builder_cannot_write_is_not_passed_over(self):
        from verenigingen.tests.utils.factories import TestDataBuilder

        name = self._seed_chapter(label="Stale Roster")
        self._plant_stale_roster_row(name)

        builder = TestDataBuilder()
        builder.with_chapter(name=name, region=self._region())
        with self.assertRaises(frappe.LinkValidationError) as caught:
            builder.with_member()

        # The member exists either way -- `member.insert()` is before the linkage --
        # so the thing that must hold is that it did not LEAK: registering it after
        # the chapter block would have left it on the site, committed by whatever
        # commits next.
        member = builder._data["member"]
        self.created.append(("Member", member.name))
        self.assertIn(
            {"doctype": "Member", "name": member.name},
            [{"doctype": e["doctype"], "name": e["name"]} for e in builder._cleanup_manager._cleanup_stack],
            "the member was created before the raise but never registered, so it is "
            "a permanent leak -- register it ABOVE the chapter block",
        )

        # Precondition, so a green result cannot come from the wrong cause: the
        # planted row must really be what blocked the roster write.
        self.assertFalse(
            frappe.db.exists("Chapter Member", {"parent": name, "member": member.name}),
            "precondition: the planted stale row did not block the roster write, so "
            "this test is not exercising the failure at all",
        )

        # The framework's message names the row it could not resolve; the builder's
        # job is to add which chapter and which member, at the line that knows.
        message = str(caught.exception)
        self.assertIn(name, message, message)
        self.assertIn(member.name, message, message)


class BuilderMustUndoWhatItAppendsToABorrowedFixtureTest(
    _BorrowedChapterFixture, unittest.TestCase
):
    """A row `with_member`/`with_team_assignment` appends to a BORROWED parent
    must not survive `cleanup()` (#515).

    #498 stopped the builder DELETING a chapter/team it only borrowed; #525
    stopped it silently dropping the chapter linkage when the roster could not
    be saved. Neither touched the actual mutation: `with_member` appends a
    `Chapter Member` row to a possibly-borrowed chapter and saves it,
    `with_team_assignment` does the same to a possibly-borrowed Team, and
    neither call registered that CHILD ROW for cleanup or undid it. Because
    #498 correctly made the borrowed parent survive `cleanup()`, its
    accumulated child rows now survive with it -- forever, across every later
    test that borrows the same fixture by name.

    The discriminating claim is not "the row was appended" (never in doubt) --
    it is "the row is gone after `cleanup()` completes AND the borrowed parent
    still exists". A test that only checks the append proves nothing about the
    leak; a test that does not also check the parent survives could be
    satisfied by resurrecting #498 (deleting the whole borrowed document).
    """

    def test_a_row_appended_to_a_borrowed_chapter_does_not_survive_cleanup(self):
        from verenigingen.tests.utils.factories import TestDataBuilder

        name = self._seed_chapter(label="Roster Undo")

        builder = TestDataBuilder()
        builder.with_chapter(name=name, region=self._region())
        builder.with_member()
        member = builder._data["member"]
        self.created.append(("Member", member.name))

        self.assertTrue(
            frappe.db.exists("Chapter Member", {"parent": name, "member": member.name}),
            "precondition: the append must actually have landed on the chapter",
        )

        # Isolate the CHAPTER-SIDE undo from `Member.on_trash` -> `MemberCleanupService`,
        # which force-deletes a member's OWN roster rows as an unrelated side
        # effect of deleting the member -- and would mask this fix completely,
        # since `with_member` always registers the member it created. Drop that
        # registration so `cleanup()` below exercises only the undo-stack path
        # this test is actually about; the member itself is still cleaned up by
        # this fixture's own tearDown via `self.created`.
        builder._cleanup_manager._cleanup_stack = [
            item for item in builder._cleanup_manager._cleanup_stack if item["doctype"] != "Member"
        ]

        failures = builder.cleanup()
        self.assertEqual([], failures, "precondition: cleanup itself must not fail")

        self.assertTrue(
            frappe.db.exists("Chapter", name),
            "precondition: the BORROWED chapter itself must still survive (#498) "
            "-- this test is about the child row, not the parent",
        )
        self.assertTrue(
            frappe.db.exists("Member", member.name),
            "precondition: the member must still exist -- its OWN on_trash cascade "
            "must not be what removed the roster row below",
        )
        self.assertFalse(
            frappe.db.exists("Chapter Member", {"parent": name, "member": member.name}),
            "the builder appended a roster row to a chapter it only borrowed and "
            "never undid it, so the row survives on shared master data forever "
            "(#515)",
        )

    def test_a_row_appended_to_a_borrowed_team_does_not_survive_cleanup(self):
        from verenigingen.tests.utils.factories import TestDataBuilder

        team_name = f"Test Borrowed Team {self.suffix}"

        # Not committed, unlike `_seed_chapter`'s deliberate commit: safe here
        # because `assertTrue(exists("Team"))` below would catch a rollback
        # putting the team back to "never existed" just as readily as it would
        # catch one deleting it.
        seed = TestDataBuilder()
        seed.with_member().with_volunteer_profile().with_team_assignment(team_name=team_name)
        self.created.append(("Team", team_name))
        self.created.append(("Volunteer", seed._data["volunteer"].name))
        self.created.append(("Member", seed._data["member"].name))

        borrower = TestDataBuilder()
        borrower.with_member().with_volunteer_profile().with_team_assignment(team_name=team_name)
        volunteer = borrower._data["volunteer"]
        member = borrower._data["member"]
        self.created.append(("Volunteer", volunteer.name))
        self.created.append(("Member", member.name))

        self.assertTrue(
            frappe.db.exists("Team Member", {"parent": team_name, "volunteer": volunteer.name}),
            "precondition: the append must actually have landed on the team",
        )

        # Isolate the TEAM-SIDE undo the same way the chapter test isolates it
        # from `Member.on_trash`: strip the Member/Volunteer this call created
        # out of `borrower`'s own delete stack before calling `cleanup()`, so a
        # hypothetical future `Volunteer.on_trash` roster cascade (the mirror
        # of `MemberCleanupService`) could not make this test pass on the
        # defect by deleting the row as a side effect of deleting the
        # volunteer. Both are still cleaned up by this fixture's own tearDown
        # via `self.created` above.
        borrower._cleanup_manager._cleanup_stack = [
            item
            for item in borrower._cleanup_manager._cleanup_stack
            if item["doctype"] not in ("Member", "Volunteer")
        ]

        failures = borrower.cleanup()
        self.assertEqual([], failures, "precondition: cleanup itself must not fail")

        self.assertTrue(
            frappe.db.exists("Team", team_name),
            "precondition: the BORROWED team itself must still survive -- this "
            "test is about the child row, not the parent",
        )
        self.assertTrue(
            frappe.db.exists("Volunteer", volunteer.name),
            "precondition: the volunteer must still exist -- a roster cascade "
            "from deleting it must not be what removed the row below",
        )
        self.assertTrue(
            frappe.db.exists("Member", member.name),
            "precondition: the member must still exist, for the same reason",
        )
        self.assertFalse(
            frappe.db.exists("Team Member", {"parent": team_name, "volunteer": volunteer.name}),
            "the builder appended a Team Member row to a team it only borrowed "
            "and never undid it, so the row survives on shared master data "
            "forever (#515)",
        )


class BuilderRegistersTheDoctypeItActuallyInsertedTest(
    _BorrowedChapterFixture, unittest.TestCase
):
    """A cleanup registered under a name that is not a DocType deletes nothing (#491).

    `with_volunteer_profile` inserted a `Volunteer` and registered the cleanup under
    `"Verenigingen Volunteer"` -- a ROLE name. `cleanup()` gates each delete on
    `frappe.db.exists`, which for a doctype with no table returns `None`, so the
    guard read "already gone" and the loop walked past it. Measured on test_site_5,
    one run of `backend.unit.controllers.test_volunteer_controller` with the guard
    instrumented: **10 of 10** Volunteer registrations skipped as gone, **0**
    deletes attempted, and `tabVolunteer` grew by exactly one row per run (the
    others were undone by the per-class rollback, not by the cleanup).

    The volunteer is COMMITTED here, but NOT for the reason the borrowed-chapter
    test next door gives. Under the defect no rollback path can erase the row
    either way: `_delete_registered_document` takes its savepoint AFTER the
    existence check, and under the defect that check short-circuits, so nothing is
    rolled back. The commit is defence against `cleanup()` regressing to a
    transaction-wide rollback -- which is what it used to do (#483) and what would
    make "it is gone" true for the wrong reason. It is not free: `cleanup()` does
    not commit its deletes (#489), so the row is put back and the fixture's own
    tearDown, which does commit, is what finally removes it.
    """

    def test_a_volunteer_the_builder_created_is_deleted_by_its_cleanup(self):
        from verenigingen.tests.utils.factories import TestDataBuilder

        builder = TestDataBuilder()
        data = builder.with_member().with_volunteer_profile().build()
        volunteer, member = data["volunteer"].name, data["member"].name
        frappe.db.commit()
        self.created.append(("Volunteer", volunteer))
        self.created.append(("Member", member))

        self.assertTrue(frappe.db.exists("Volunteer", volunteer), "precondition")
        failures = builder.cleanup()

        self.assertEqual([], failures, "precondition: the cleanup itself must not fail")
        self.assertFalse(
            frappe.db.exists("Volunteer", volunteer),
            "the builder registered the volunteer under a name that is not a DocType, "
            "so the cleanup skipped it as 'already gone' and the row leaked (#491)",
        )

    def test_registering_a_doctype_that_does_not_exist_is_refused(self):
        """The INSTRUMENT, not just the two names it got wrong.

        `check_document_exists` answers False for "the row is gone" and for "the
        DocType is gone" alike -- measured on test_site_5, all three of
        ("Volunteer Expense", "Verenigingen Volunteer", "Volunteer") returned False
        for a name that does not exist, and only the third of those is a DocType.
        A cleanup handed an unknown doctype has to say so at the registration, which
        is the line that is wrong; raising from `cleanup()` instead would skip the
        caller's `super().tearDown()` (#483).
        """
        from verenigingen.tests.utils.factories import TestCleanupManager

        manager = TestCleanupManager()
        with self.assertRaises(ValueError) as ctx:
            # doctype-ok: the unknown doctype is the input under test (#491)
            manager.register("Verenigingen Volunteer", "whatever")
        self.assertIn("not a DocType", str(ctx.exception))
        self.assertEqual([], manager._cleanup_stack, "a refused registration must not be recorded")
        self.assertEqual({}, manager._dependencies, "nor must its dependency edge")

        # The control: a real doctype still registers.
        manager.register("Volunteer", "whatever")
        self.assertEqual(1, len(manager._cleanup_stack))

    def test_the_archived_expense_builder_says_why_instead_of_failing_obscurely(self):
        """`with_expense` targeted `Volunteer Expense`, archived in 1a8e5fa2 and
        dropped by `patches/v2_2/drop_volunteer_expense_archived_doctype.py`.

        It cannot work, and both call sites already sit behind
        `@unittest.skip(VOLUNTEER_EXPENSE_ARCHIVED)`. It now raises the same
        NotImplementedError, with the same migration pointer, as
        `VereningingenTestCase.create_test_volunteer_expense`.
        """
        from verenigingen.tests.utils.factories import TestDataBuilder

        # No member/volunteer precondition: `with_expense` used to require one and
        # now raises unconditionally, so building a real Member and Volunteer here
        # would only be two more rows to clean up.
        with self.assertRaises(NotImplementedError) as ctx:
            TestDataBuilder().with_expense(10, "anything")
        self.assertIn("Expense Claim", str(ctx.exception))


class DrainSweepsCompanyOrphansTest(unittest.TestCase):
    """#1154: force-deleting a Company strands rows that nothing else removes.

    hrms `version-16`'s `Company.on_update` (`set_expense_claim_type_accounts`)
    writes an `Expense Claim Account` child row -- carrying `company` and
    `default_account` -- onto EVERY `Expense Claim Type`. Neither erpnext's
    `Company.on_trash` nor hrms's `handle_linked_docs` (whose
    `company_data_to_be_ignored` hook lists nine doctypes) removes it. So the
    drain's own `force=True` delete leaves both links dangling, and the NEXT
    Company insert in the shard dies in `_validate_links` while hrms saves the
    Expense Claim Type:

        LinkValidationError: Could not find Row #29: Company: <dead company>,
                             Row #29: Default Account: Expense Claims - <abbr>

    #1150 was one instance, fixed in its own teardown. This is the same defect at
    the choke point: BOTH drains (`_drain_captured_inserts` and
    `_drain_tracked_documents`) delete through `_remove_drained_record`, and
    `Company` is deliberately NOT in `DRAIN_EXEMPT_DOCTYPES`.

    hrms `version-16` fixed its half upstream in a2fc57c64 (release 16.54.0,
    2026-11-17): `Expense Claim Account` is now in `company_data_to_be_ignored`, so
    `handle_linked_docs` deletes these rows in `on_trash`. Older hrms installs
    (this bench's included) still strand them, so the sweep stays.

    The company here is built WITHOUT a chart of accounts and the stranded row is
    written by hand. Deliberate: creating the row is hrms's business and does not
    happen on this bench at all (the local hrms predates the function), while what
    this tests is the DELETION half -- identical either way, because the sweep
    keys on `company`.
    """

    def setUp(self):
        self.suffix = frappe.generate_hash(length=6)
        self.company = f"ZZ-Drain-Orphan-Co-{self.suffix}"
        self.abbr = f"ZDO{self.suffix[:3]}"
        self.addCleanup(self._cleanup_probe_rows)

    def _cleanup_probe_rows(self):
        frappe.db.delete("Expense Claim Account", {"company": self.company})
        if frappe.db.exists("Company", self.company):
            frappe.delete_doc("Company", self.company, force=True, ignore_permissions=True)
        frappe.db.commit()

    def _create_company(self, with_a_chart=False):
        """Build the probe company.

        `with_a_chart=False` is the cheap default: the sweep keys on `company`, so
        the chart is irrelevant to whether a seeded row is removed.

        `with_a_chart=True` matters for the DRIFT guard and nothing else. Every
        hrms `Company` hook -- `set_expense_claim_type_accounts` included, which is
        the one that writes the rows this whole issue is about -- returns on its
        first line when `ignore_chart_of_accounts` is set. A chart-less probe
        therefore triggers no hrms hook at all, so a guard built on it could never
        see a NEW hrms hook appear, which is the only thing it exists to catch.
        """
        if with_a_chart:
            frappe.get_doc(
                {
                    "doctype": "Company",
                    "company_name": self.company,
                    "abbr": self.abbr,
                    "default_currency": "EUR",
                    "country": "Netherlands",
                }
            ).insert()
            return
        frappe.local.flags.ignore_chart_of_accounts = True
        try:
            frappe.get_doc(
                {
                    "doctype": "Company",
                    "company_name": self.company,
                    "abbr": self.abbr,
                    "default_currency": "EUR",
                    "country": "Netherlands",
                }
            ).insert()
        finally:
            frappe.local.flags.ignore_chart_of_accounts = False

    def _strand_the_row_hrms_would_have_written(self):
        types = sorted(frappe.get_all("Expense Claim Type", pluck="name"))
        self.assertTrue(
            types,
            "no Expense Claim Type on this site, so the #1154 defect cannot be "
            "reproduced at all -- failing loudly rather than skipping",
        )
        doc = frappe.get_doc("Expense Claim Type", types[0])
        doc.append(
            "accounts",
            {"company": self.company, "default_account": f"Expense Claims - {self.abbr}"},
        )
        # Both links dangle once the Company goes, and Expense Claim Type's own
        # validate() cross-checks them -- so reproducing the stranded state means
        # bypassing it.
        doc.flags.ignore_links = True
        doc.flags.ignore_validate = True
        doc.flags.ignore_mandatory = True
        doc.save()

    def _orphans(self):
        return frappe.get_all(
            "Expense Claim Account", filters={"company": self.company}, pluck="name"
        )

    @staticmethod
    def _company_link_pairs(source, dt_field):
        return {
            (row.dt, row.fieldname)
            for row in frappe.get_all(
                source,
                filters={"fieldtype": "Link", "options": "Company"},
                fields=[f"{dt_field} as dt", "fieldname"],
            )
            if row.dt and row.fieldname
        }

    def _doctypes_with_a_company_link(self):
        """(doctype, fieldname) for every Link-to-Company field in the install."""
        return sorted(
            self._company_link_pairs("DocField", "parent")
            | self._company_link_pairs("Custom Field", "dt")
        )

    def test_the_drain_sweeps_the_rows_its_own_delete_strands(self):
        self._create_company()
        self._strand_the_row_hrms_would_have_written()
        self.assertTrue(
            self._orphans(),
            "sanity check: the seed must actually have stranded a row, or this test "
            "cannot tell a working sweep from a no-op",
        )

        _probe()._remove_drained_record("Company", self.company)

        self.assertFalse(
            frappe.db.exists("Company", self.company),
            "sanity check: the drain must delete the company",
        )
        self.assertEqual(
            self._orphans(),
            [],
            "the drain must remove the Expense Claim Account rows its force-delete "
            "strands -- nothing else does, and leaving them errors the next Company "
            "insert in the shard (#1154)",
        )

    def test_Company_is_NOT_drain_exempt(self):
        """The one line that silently disables everything above.

        Both drains consult `DRAIN_EXEMPT_DOCTYPES` before calling
        `_remove_drained_record`, and the new tests call that method directly --
        so adding "Company" to the frozenset turns the sweep off entirely and
        leaves 66/66 green (measured). `enhanced_test_factory.py` already records
        that Company WAS exempted once and that it was wrong; this makes undoing
        that decision fail loudly. Sibling of `test_ledger_derivatives_are_NOT_exempt`.
        """
        self.assertNotIn(
            "Company",
            EnhancedTestCase.DRAIN_EXEMPT_DOCTYPES,
            "exempting Company stops both drains ever reaching the orphan sweep, so "
            "every drained company strands its Expense Claim Account rows again (#1154)",
        )

    def test_the_sweep_reports_how_many_rows_it_removed(self):
        """The return value gates the log line, and nothing else pins it.

        Measured: `purge_company_orphans` could `return 0` while still deleting the
        rows, and both modules stayed green -- so `removed`, and the `if swept:`
        branch in `_remove_drained_record` that consumes it, were entirely
        unexercised. The count is the only record the drain leaves of a sweep
        having happened at all.
        """
        self._create_company()
        self.assertEqual(
            purge_company_orphans(self.company), 0, "nothing stranded yet, so nothing to sweep"
        )

        self._strand_the_row_hrms_would_have_written()
        self.assertEqual(
            purge_company_orphans(self.company),
            1,
            "the sweep must report the number of rows it actually removed",
        )
        self.assertEqual(self._orphans(), [], "and it must actually have removed them")

    def test_no_doctype_retains_rows_for_a_drained_company(self):
        """Drift guard for `COMPANY_ORPHAN_DOCTYPES`.

        The production sweep names ONE doctype because exactly one was measured to
        survive a force-delete. That measurement can go stale in a way nothing else
        would notice: erpnext or hrms can hook another doctype to `Company.on_update`
        at any release, and the symptom would again be four `setUpClass` errors in an
        unrelated shard rather than anything pointing here.

        Scanning every company-linked doctype is the honest check and far too
        expensive per teardown (190 queries per drained Company). It costs nothing
        run once, here.
        """
        # Chart-bearing on purpose -- see `_create_company`.
        self._create_company(with_a_chart=True)
        self._strand_the_row_hrms_would_have_written()

        _probe()._remove_drained_record("Company", self.company)

        pairs = self._doctypes_with_a_company_link()

        # Control: without this the test passes vacuously. An empty or broken scan
        # yields `survivors == {}` -- indistinguishable from "nothing drifted".
        self.assertIn(
            "Expense Claim Account",
            {dt for dt, _ in pairs},
            "the drift scan does not cover the one doctype already known to survive, "
            "so its empty result would mean nothing",
        )
        self.assertGreater(
            len(pairs),
            50,
            f"only {len(pairs)} company-linked fields found; the scan is not reaching "
            "the install's real doctype set",
        )
        # Per SOURCE, not just in total: with only the aggregate control, dropping
        # the `Custom Field` half of the scan leaves every assertion above
        # satisfied (219 DocField pairs still pass both), so a customisation-only
        # company link would go unwatched.
        for source_name, source_pairs in (
            ("DocField", self._company_link_pairs("DocField", "parent")),
            ("Custom Field", self._company_link_pairs("Custom Field", "dt")),
        ):
            self.assertTrue(
                source_pairs, f"the drift scan found no company links via {source_name}"
            )
            # Against the AGGREGATE, not just the helper: asserting the helper
            # returns rows leaves `_doctypes_with_a_company_link` free to drop the
            # source entirely and still pass (measured -- it did).
            self.assertTrue(
                source_pairs <= set(pairs),
                f"{source_name} contributes company links the scan does not include",
            )

        survivors, unqueryable = {}, {}
        for doctype, fieldname in pairs:
            try:
                if frappe.get_meta(doctype).issingle or not frappe.db.table_exists(doctype):
                    continue
                rows = frappe.get_all(doctype, filters={fieldname: self.company}, pluck="name")
            except Exception as e:  # noqa: BLE001 - reported below, never swallowed
                unqueryable[doctype] = str(e)
                continue
            if rows:
                survivors[doctype] = rows

        # Reported rather than ignored: a doctype this scan cannot read is a hole in
        # the guard, and silently skipping it would let the drift through unseen.
        self.assertEqual(unqueryable, {}, "the drift guard could not query these doctypes")
        self.assertEqual(
            survivors,
            {},
            "a doctype other than Expense Claim Account now survives a Company "
            "force-delete; add it to COMPANY_ORPHAN_DOCTYPES (#1154)",
        )

    def test_the_sweep_runs_even_when_the_delete_raises_after_removing_the_row(self):
        """The sweep sat on the success path only, so it failed OPEN (#1154).

        `_remove_drained_record` swept after `frappe.delete_doc` RETURNED. But
        frappe removes the row in `delete_from_table` and then keeps going --
        `after_delete`, `remove_all` (attachments), `delete_dynamic_links` (which
        runs SYNCHRONOUSLY under test, `now=frappe.in_test`), `add_to_deleted_
        document`'s `db_insert`, `notify_update`/`insert_feed`. Any of those
        raising leaves the Company row gone and the orphans stranded, and both
        drains then catch the exception and record an ordinary leak -- naming a
        Company row that no longer exists, while the rows that actually survived
        go unnamed and poison the next Company insert in the shard.

        That is the exact failure mode the e_boekhouden probe teardown already
        works around by sweeping "whether or not its delete raised". The choke
        point did not.

        `add_to_deleted_document` is patched rather than invented: it is a real
        step of frappe's own `delete_doc`, it runs after the row is gone, and the
        assertion below that the Company is already deleted is the control that
        proves this test is about that path and not some earlier one.
        """
        self._create_company()
        self._strand_the_row_hrms_would_have_written()
        self.assertTrue(
            self._orphans(),
            "sanity check: the seed must actually have stranded a row",
        )

        with mock.patch(
            "frappe.model.delete_doc.add_to_deleted_document",
            side_effect=RuntimeError("post-removal step failed"),
        ):
            with self.assertRaises(RuntimeError):
                _probe()._remove_drained_record("Company", self.company)

        self.assertFalse(
            frappe.db.exists("Company", self.company),
            "control: the raise has to land AFTER the row was removed, or this "
            "test is exercising a different path and proves nothing",
        )
        self.assertEqual(
            self._orphans(),
            [],
            "a delete that raises after removing the row strands exactly what a "
            "successful one does, so the sweep must still run (#1154)",
        )

    def test_a_delete_that_raises_BEFORE_removing_the_row_sweeps_nothing(self):
        """The `db.exists` guard on that error path, pinned.

        Sweeping is only correct once the parent is gone -- the same contract as
        `purge_ledger_rows`. A delete that fails BEFORE `delete_from_table`
        (the row lock timing out, `check_permission_and_not_submitted`, an
        `on_trash` hook raising) leaves a LIVE Company, and its `Expense Claim
        Account` rows are then ordinary rows with a valid parent, not orphans.

        Without this, dropping the guard is invisible: every other test here
        deletes the row successfully, so an unconditional sweep stays green
        across the whole module (measured -- it does).

        The raise is injected at `check_permission_and_not_submitted`, the step
        BEFORE `on_trash`, so nothing but the sweep can remove the seeded row.
        It used to be injected at `update_naming_series`, AFTER `on_trash`. That
        stopped working when hrms `version-16` (a2fc57c64, release 16.54.0) added
        `Expense Claim Account` to `company_data_to_be_ignored`: hrms's Company
        `on_trash` (`handle_linked_docs`) now deletes the row itself, so it was
        gone with the Company still alive and the test went red on every
        merge-queue run, whatever the PR.
        """
        self._create_company()
        self._strand_the_row_hrms_would_have_written()
        seeded = self._orphans()
        self.assertTrue(seeded, "sanity check: the seed must actually have stranded a row")

        with mock.patch(
            "frappe.model.delete_doc.check_permission_and_not_submitted",
            side_effect=RuntimeError("pre-removal step failed"),
        ) as pre_removal_step:
            with self.assertRaisesRegex(RuntimeError, "pre-removal step failed"):
                _probe()._remove_drained_record("Company", self.company)

        self.assertTrue(
            pre_removal_step.called,
            "control: the raise must come from the patched step (before on_trash), "
            "not from somewhere else in the delete",
        )
        self.assertTrue(
            frappe.db.exists("Company", self.company),
            "control: the raise has to land BEFORE the row was removed, or this "
            "test is exercising the orphan path instead of the guard",
        )
        self.assertEqual(
            self._orphans(),
            seeded,
            "the company is still alive, so its rows are not orphans and the "
            "sweep must leave them alone (#1154)",
        )


if __name__ == "__main__":
    unittest.main()
