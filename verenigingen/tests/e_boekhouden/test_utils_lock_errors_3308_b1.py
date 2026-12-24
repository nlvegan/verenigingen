"""#3308 batch 1: e-Boekhouden utils handlers must let a 1213/1205 reach the caller.

Same shape as #3060/#3061/#3029: a lock error is injected at the DRIVER (``Cursor.execute``,
``_lock_error_at_driver_3029``), on the real write (or, where the handler wraps a lookup, the
real read) inside the ``try`` the handler guards, and the test asserts the error class reaches
the caller. Both classes are checked (1213 -> QueryDeadlockError, 1205 -> QueryTimeoutError).

Probe shortcuts, stated: the deadlock is injected, not provoked, and no server ROLLBACK is
issued -- the question under test is only which handler catches it. Where a test needs the
FIRST write to fail with an ordinary error so the fallback write runs (stock account, import log
entry), a second injector sits outside the lock injector and swallows the first matching
statement. ``auto_create_ledger_mapping`` fetches a ledger over HTTP; the REST client and
``requests.get`` are stubbed (an external service, not business logic), the Account and Ledger
Mapping writes are real.

The last class is the static pin: every handler fixed here is listed with how many guarded
catch-alls its function must carry, so a later edit cannot quietly drop one.
"""

import ast
import itertools
import pathlib
import textwrap
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe

from verenigingen.e_boekhouden.utils import (
    eboekhouden_improved_item_naming as item_naming,
    eboekhouden_rest_full_migration as rest_mig,
    invoice_helpers,
)
from verenigingen.e_boekhouden.utils.stock_account_handler import StockAccountHandler
from verenigingen.e_boekhouden.utils.uom_manager import UOMManager
from verenigingen.tests.e_boekhouden.eboekhouden_company_test_base import EBoekhoudenCompanyTestBase
from verenigingen.tests.e_boekhouden.test_party_creation_lock_errors_3029 import _lock_error_at_driver_3029
from verenigingen.tests.support.non_resumable_ast import catches_bare_exception, reraises_non_resumable

_LOCK_ERRORS_3308 = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))
_SEQ_3308 = itertools.count(33081000)


@contextmanager
def _ordinary_error_once_3308(fragment, startswith):
    """The first matching statement raises an ORDINARY error. The wrapper captures
    ``Cursor.execute`` when the context is ENTERED, so entered after a lock injector it sits
    outside it: the failed statement never reaches the lock injector, and the lock error hits the
    handler's fallback write instead. Yields the list of matching statements."""
    hits = []
    cursor_cls = frappe.db._cursor.__class__
    inner_execute = cursor_cls.execute

    def execute(cursor, query, *args, **kwargs):
        if isinstance(query, str) and query.lstrip().upper().startswith(startswith) and fragment in query:
            hits.append(query)
            if len(hits) == 1:
                raise frappe.db.OperationalError(1064, "ordinary failure injected at the driver")
        return inner_execute(cursor, query, *args, **kwargs)

    # Mock justified: fault injection at the driver; calls through for every other statement
    with patch.object(cursor_cls, "execute", execute):
        yield hits


class _LockErrorCase3308(EBoekhoudenCompanyTestBase):
    def _reaches_caller_3308(self, fragment, startswith, call, ordinary_first=None):
        """``call(n)`` builds fixtures with a fresh number and returns the action; only the action
        runs under the injector. ``ordinary_first=(fragment, startswith)`` makes the first such
        statement fail with an ordinary error before the lock error is injected."""
        for code, error in _LOCK_ERRORS_3308:
            with self.subTest(code=code):
                act = call(next(_SEQ_3308))
                inject, hits = _lock_error_at_driver_3029(fragment, startswith, code)
                if ordinary_first:
                    with inject, _ordinary_error_once_3308(*ordinary_first) as ordinary_hits:
                        with self.assertRaises(error):
                            act()
                    self.assertTrue(ordinary_hits, "the ordinary failure must have fired")
                else:
                    with inject, self.assertRaises(error):
                        act()
                self.assertTrue(hits, "the injection must have fired")

    def _control_ordinary_error_3308(self, fragment, startswith, act):
        """An ordinary driver error at the same statement must NOT propagate: the handler's
        degrade-and-continue contract is intact. Returns what ``act`` returned."""
        with _ordinary_error_once_3308(fragment, startswith) as hits:
            result = act()
        self.assertTrue(hits, "the control's ordinary failure must have fired")
        return result


class TestItemNamingLockErrors3308(_LockErrorCase3308):
    """eboekhouden_improved_item_naming: item group, item, item default and generic item writes."""

    def test_item_group_insert_lock_error_is_not_a_services_fallback(self):
        self.expectErrorLog()
        self._reaches_caller_3308(
            "`tabItem Group`",
            ("INSERT",),
            lambda n: lambda: item_naming._ensure_item_group_exists(f"Probe 3308 Group {n}"),
        )

    def test_item_group_ordinary_error_still_falls_back_to_services(self):
        result = self._control_ordinary_error_3308(
            "`tabItem Group`",
            ("INSERT",),
            lambda: item_naming._ensure_item_group_exists(f"Probe 3308 Group {next(_SEQ_3308)}"),
        )
        self.assertEqual(result, "Services")

    def _create_item_3308(self, n, company=None):
        return item_naming.get_or_create_item_improved(
            f"9{n % 10000:04d}",
            company or self.company,
            "Sales",
            description=f"Probe 3308 service {n}",
            unit="Unit",
        )

    def test_item_insert_lock_error_does_not_fall_back_to_a_generic_item(self):
        self.expectErrorLog()
        self._reaches_caller_3308(
            "`tabItem`", ("INSERT",), lambda n: lambda: self._create_item_3308(n)
        )

    def test_item_insert_ordinary_error_still_falls_back_to_the_generic_item(self):
        self.expectErrorLog()
        result = self._control_ordinary_error_3308(
            "`tabItem`", ("INSERT",), lambda: self._create_item_3308(next(_SEQ_3308))
        )
        self.assertEqual(result, "General Service")

    def _mapped_account_3308(self, code):
        """An Account whose name is ``<code> - <abbr>``, which is where map_grootboek_to_erpnext_account
        looks first, so ``allow_fallback=False`` finds it and the Item Default branch runs."""
        abbr = frappe.db.get_value("Company", self.company, "abbr")
        name = f"{code} - {abbr}"
        if frappe.db.exists("Account", name):
            return name
        parent = frappe.db.get_value(
            "Account", {"company": self.company, "root_type": "Income", "is_group": 1}, "name"
        )
        account = frappe.new_doc("Account")
        account.account_name = str(code)
        account.company = self.company
        account.parent_account = parent
        account.root_type = "Income"
        account.insert()
        return account.name

    def test_item_default_insert_lock_error_does_not_leave_an_item_without_its_account(self):
        self.expectErrorLog()

        def call(n):
            code = f"9{n % 10000:04d}"
            self._mapped_account_3308(code)
            return lambda: item_naming.get_or_create_item_improved(
                code, self.company, "Sales", description=f"Probe 3308 default {n}", unit="Unit"
            )

        self._reaches_caller_3308("`tabItem Default`", ("INSERT",), call)

    def test_item_default_account_lookup_lock_error_reaches_caller(self):
        """The Item Default account lookup (``map_grootboek_to_erpnext_account``) sits in its own
        handler inside the item creation; the code has no account of that name, so the lookup
        falls through to the Ledger Mapping read, which is where the error is injected."""
        self.expectErrorLog()
        # The fragment is the ORM read in map_grootboek_to_erpnext_account; earlier raw reads of
        # the same table belong to other handlers (resolve_ledger_code) that would take the hit.
        self._reaches_caller_3308(
            "`ledger_name` FROM `tabE-Boekhouden Ledger Mapping`",
            ("SELECT",),
            lambda n: lambda: item_naming.get_or_create_item_improved(
                f"9{n % 10000:04d}", self.company, "Sales", description=f"Probe 3308 lookup {n}", unit="Unit"
            ),
        )

    def test_item_default_ordinary_error_still_returns_the_item(self):
        n = next(_SEQ_3308)
        code = f"9{n % 10000:04d}"
        self._mapped_account_3308(code)
        result = self._control_ordinary_error_3308(
            "`tabItem Default`",
            ("INSERT",),
            lambda: item_naming.get_or_create_item_improved(
                code, self.company, "Sales", description=f"Probe 3308 default {n}", unit="Unit"
            ),
        )
        self.assertNotEqual(result, "General Service")
        self.assertTrue(frappe.db.exists("Item", result))

    def test_generic_item_insert_lock_error_is_not_a_validation_error(self):
        """The handler used to turn any failure into ``frappe.throw`` (a ValidationError), which
        hides the lock class from every caller's ``except NON_RESUMABLE_DB_ERRORS``."""
        self.expectErrorLog()

        def call(n):
            frappe.db.delete("Item", {"name": "General Service"})
            return lambda: item_naming.get_or_create_generic_item(self.company)

        self._reaches_caller_3308("`tabItem`", ("INSERT",), call)

    def test_generic_item_ordinary_error_still_throws_critical_error(self):
        self.expectErrorLog()
        frappe.db.delete("Item", {"name": "General Service"})
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._control_ordinary_error_3308(
                "`tabItem`", ("INSERT",), lambda: item_naming.get_or_create_generic_item(self.company)
            )
        self.assertIn("Unable to create generic fallback item", str(ctx.exception))


class TestInvoiceHelpersLockErrors3308(_LockErrorCase3308):
    """invoice_helpers: payment terms, ledger lookup and auto-created Account / Ledger Mapping."""

    def test_payment_terms_insert_lock_error_is_not_net_30(self):
        self.expectErrorLog()
        self._reaches_caller_3308(
            "`tabPayment Terms Template`",
            ("INSERT",),
            lambda n: lambda: invoice_helpers.get_or_create_payment_terms(1000 + n % 9000),
        )

    def test_payment_terms_ordinary_error_names_no_template(self):
        self.expectErrorLog()
        result = self._control_ordinary_error_3308(
            "`tabPayment Terms Template`",
            ("INSERT",),
            lambda: invoice_helpers.get_or_create_payment_terms(1000 + next(_SEQ_3308) % 9000),
        )
        self.assertIsNone(result, "no template of another length, or one that may not exist (#4638)")

    def test_ledger_mapping_lookup_lock_error_is_not_an_unmapped_account(self):
        """``map_grootboek_to_erpnext_account`` returned None on any lookup error, which the
        caller reads as "no mapping" (#3199's shape)."""
        self._reaches_caller_3308(
            "`tabE-Boekhouden Ledger Mapping`",
            ("SELECT",),
            lambda n: lambda: invoice_helpers.map_grootboek_to_erpnext_account(
                f"7{n % 10000:04d}", "sales", self.company, [], allow_fallback=False
            ),
        )

    def test_ledger_mapping_lookup_ordinary_error_still_returns_none(self):
        result = self._control_ordinary_error_3308(
            "`tabE-Boekhouden Ledger Mapping`",
            ("SELECT",),
            lambda: invoice_helpers.map_grootboek_to_erpnext_account(
                f"7{next(_SEQ_3308) % 10000:04d}", "sales", self.company, [], allow_fallback=False
            ),
        )
        self.assertIsNone(result)

    def _auto_create_3308(self, n):
        """Run auto_create_ledger_mapping with the HTTP client stubbed. Returns a callable."""
        real_get_single = frappe.get_single
        payload = {"code": f"8{n % 10000:04d}", "description": f"Probe 3308 ledger {n}", "category": "OMS"}

        def get_single(doctype, *args, **kwargs):
            if doctype == "E-Boekhouden Settings":
                return SimpleNamespace(api_token="stub-token")
            return real_get_single(doctype, *args, **kwargs)

        def act():
            # Mock justified: External Service -- the e-Boekhouden HTTP API and its credentials,
            # not business logic. The Account / Ledger Mapping writes below are real.
            with (
                patch.object(frappe, "get_single", get_single),
                patch(
                    "verenigingen.e_boekhouden.utils.eboekhouden_rest_client.EBoekhoudenRESTClient"
                ) as client,
                patch("requests.get") as get,  # Mock justified: External Service - e-Boekhouden HTTP API
            ):
                client.return_value._get_session_token.return_value = "t"
                client.return_value.base_url = "http://stub.invalid"
                get.return_value.status_code = 200
                get.return_value.json.return_value = payload
                return invoice_helpers.auto_create_ledger_mapping(
                    1000000 + n, "sales", self.company, []
                )

        return act

    def test_auto_created_account_insert_lock_error_reaches_caller(self):
        self.expectErrorLog()
        self._reaches_caller_3308(
            "`tabAccount`", ("INSERT",), lambda n: self._auto_create_3308(n)
        )

    def test_auto_created_ledger_mapping_insert_lock_error_reaches_caller(self):
        self.expectErrorLog()
        self._reaches_caller_3308(
            "`tabE-Boekhouden Ledger Mapping`", ("INSERT",), lambda n: self._auto_create_3308(n)
        )

    def test_auto_create_outer_handler_lock_error_reaches_caller(self):
        """A lock error on the first Account read sits outside both inner handlers."""
        self._reaches_caller_3308(
            "`tabAccount`", ("SELECT",), lambda n: self._auto_create_3308(n)
        )

    def test_auto_create_ordinary_error_still_returns_none(self):
        self.expectErrorLog()
        result = self._control_ordinary_error_3308(
            "`tabAccount`", ("INSERT",), self._auto_create_3308(next(_SEQ_3308))
        )
        self.assertIsNone(result)


class TestStockAccountHandlerLockErrors3308(_LockErrorCase3308):
    ACCOUNT_3308 = "Stock Value (Opening Balance)"

    def setUp(self):
        super().setUp()
        abbr = frappe.db.get_value("Company", self.company, "abbr")
        self.assertFalse(
            frappe.db.exists("Account", f"{self.ACCOUNT_3308} - {abbr}"),
            "fixture precondition: the generic stock asset account must not exist yet",
        )
        self.handler = StockAccountHandler(self.company, [])

    def test_primary_account_insert_lock_error_does_not_retry_the_insert(self):
        self._reaches_caller_3308(
            "`tabAccount`", ("INSERT",), lambda n: self.handler.get_or_create_generic_asset_account
        )

    def test_fallback_account_insert_lock_error_does_not_fall_back_to_an_existing_account(self):
        self.expectErrorLog()
        self._reaches_caller_3308(
            "`tabAccount`",
            ("INSERT",),
            lambda n: self.handler.get_or_create_generic_asset_account,
            ordinary_first=("`tabAccount`", ("INSERT",)),
        )

    def test_ordinary_error_on_the_primary_insert_still_creates_the_fallback_account(self):
        """Control: an ordinary failure keeps the documented retry-without-account_type path."""
        self.expectErrorLog()
        result = self._control_ordinary_error_3308(
            "`tabAccount`", ("INSERT",), self.handler.get_or_create_generic_asset_account
        )
        self.assertTrue(frappe.db.exists("Account", result))
        self.assertEqual(frappe.db.get_value("Account", result, "account_type") or "", "")


class TestUomManagerLockErrors3308(_LockErrorCase3308):
    @staticmethod
    def _uom_action_3308(method, uom_name):
        """The constructor seeds ~30 UOMs through the same insert, so build the manager OUTSIDE the
        injector; otherwise the injected error hits the seeding, not the method under test."""
        manager = UOMManager()
        return lambda: getattr(manager, method)(uom_name)

    def test_ensure_uom_exists_lock_error_reaches_caller(self):
        self.expectErrorLog()
        self._reaches_caller_3308(
            "`tabUOM`",
            ("INSERT",),
            lambda n: self._uom_action_3308("_ensure_uom_exists", f"Probe3308Ensure{n}"),
        )

    def test_create_custom_uom_lock_error_reaches_caller(self):
        self.expectErrorLog()
        self._reaches_caller_3308(
            "`tabUOM`",
            ("INSERT",),
            lambda n: self._uom_action_3308("_create_custom_uom", f"Probe3308Custom{n}"),
        )

    def test_create_custom_uom_ordinary_error_still_returns_none(self):
        self.expectErrorLog()
        result = self._control_ordinary_error_3308(
            "`tabUOM`",
            ("INSERT",),
            self._uom_action_3308("_create_custom_uom", f"Probe3308Ctl{next(_SEQ_3308)}"),
        )
        self.assertIsNone(result)


class TestRestFullMigrationLockErrors3308(_LockErrorCase3308):
    def _account_3308(self, n, account_type="Receivable"):
        parent = frappe.db.get_value(
            "Account", {"company": self.company, "root_type": "Asset", "is_group": 1}, "name"
        )
        account = frappe.new_doc("Account")
        account.account_name = f"Probe 3308 Typed {n}"
        account.company = self.company
        account.parent_account = parent
        account.account_type = account_type
        account.root_type = "Asset"
        account.insert()
        return account.name

    def test_account_type_autofix_lock_error_reaches_caller(self):
        self.expectErrorLog()

        def call(n):
            account = self._account_3308(n)
            return lambda: rest_mig.ensure_account_type_is_correct(account, "Payable", [], auto_fix=True)

        self._reaches_caller_3308("`tabAccount`", ("UPDATE",), call)

    def test_account_type_autofix_ordinary_error_still_returns_false(self):
        self.expectErrorLog()
        account = self._account_3308(next(_SEQ_3308))
        result = self._control_ordinary_error_3308(
            "`tabAccount`",
            ("UPDATE",),
            lambda: rest_mig.ensure_account_type_is_correct(account, "Payable", [], auto_fix=True),
        )
        self.assertFalse(result)

    def test_setup_invoice_common_payment_terms_lock_error_reaches_caller(self):
        """The only caller of get_or_create_payment_terms swallowed whatever it raised."""
        self.expectErrorLog()

        def call(n):
            mutation = {"id": n, "date": frappe.utils.today(), "termOfPayment": 1000 + n % 9000}
            return lambda: rest_mig._setup_invoice_common(
                frappe.new_doc("Sales Invoice"), mutation, self.company, []
            )

        self._reaches_caller_3308("`tabPayment Terms Template`", ("INSERT",), call)

    def _zero_amount_mutation_3308(self, n):
        return {"id": n, "type": 1, "date": frappe.utils.today(), "description": "probe 3308", "rows": []}

    def test_zero_amount_log_entry_lock_error_reaches_caller(self):
        self._reaches_caller_3308(
            "`tabError Log`",
            ("INSERT",),
            lambda n: lambda: rest_mig._create_import_log_entry(
                self._zero_amount_mutation_3308(n), self.company, []
            ),
        )

    def test_zero_amount_comment_fallback_lock_error_reaches_caller(self):
        self._reaches_caller_3308(
            "`tabComment`",
            ("INSERT",),
            lambda n: lambda: rest_mig._create_import_log_entry(
                self._zero_amount_mutation_3308(n), self.company, []
            ),
            ordinary_first=("`tabError Log`", ("INSERT",)),
        )

    def test_zero_amount_log_entry_ordinary_errors_still_return_none(self):
        """Control: ordinary failures of both writes keep today's contract (None)."""
        with _ordinary_error_once_3308("`tabError Log`", ("INSERT",)) as log_hits:
            with _ordinary_error_once_3308("`tabComment`", ("INSERT",)) as comment_hits:
                result = rest_mig._create_import_log_entry(
                    self._zero_amount_mutation_3308(next(_SEQ_3308)), self.company, []
                )
        self.assertTrue(log_hits)
        self.assertTrue(comment_hits, "the Comment fallback must have been attempted")
        self.assertIsNone(result)


# (file under e_boekhouden/utils, function qualname) -> guarded catch-alls that function must carry.
FIXED_IN_3308_B1 = {
    ("eboekhouden_improved_item_naming.py", "_ensure_item_group_exists"): 1,
    ("eboekhouden_improved_item_naming.py", "get_or_create_item_improved"): 3,
    ("eboekhouden_improved_item_naming.py", "get_or_create_generic_item"): 1,
    ("invoice_helpers.py", "get_or_create_payment_terms"): 1,
    ("invoice_helpers.py", "auto_create_ledger_mapping"): 3,
    ("invoice_helpers.py", "map_grootboek_to_erpnext_account"): 1,
    ("stock_account_handler.py", "StockAccountHandler.get_or_create_generic_asset_account"): 2,
    ("uom_manager.py", "UOMManager._ensure_uom_exists"): 1,
    ("uom_manager.py", "UOMManager._create_custom_uom"): 1,
    ("eboekhouden_rest_full_migration.py", "ensure_account_type_is_correct"): 1,
    ("eboekhouden_rest_full_migration.py", "_create_import_log_entry"): 2,
    ("eboekhouden_rest_full_migration.py", "_setup_invoice_common"): 1,
}
UTILS_DIR_3308 = pathlib.Path(__file__).resolve().parents[2] / "e_boekhouden" / "utils"


def guarded_catch_alls_3308(source):
    """{function qualname: guarded catch-all count} for every ``except Exception`` in *source*.

    "Guarded" is the shared ratchet predicate: an EARLIER clause of the same ``try`` names the
    non-resumable classes and re-raises them unconditionally (bare raise, no return)."""
    tree = ast.parse(source)
    counts = {}

    def walk(node, scope):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                walk(child, scope + [child.name])
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, scope + [child.name])
            else:
                if isinstance(child, ast.Try):
                    for i, handler in enumerate(child.handlers):
                        if catches_bare_exception(handler) and handler.type is not None:
                            qual = ".".join(scope)
                            guarded = any(reraises_non_resumable(h) for h in child.handlers[:i])
                            counts[qual] = counts.get(qual, 0) + (1 if guarded else 0)
                walk(child, scope)

    walk(tree, [])
    return counts


class TestFixedHandlersStayGuarded3308(unittest.TestCase):
    """Static pin: the handlers fixed in batch 1 keep their ``except NON_RESUMABLE_DB_ERRORS: raise``."""

    def test_every_fixed_function_keeps_its_guards(self):
        counts_by_file = {}
        for (filename, qualname), expected in FIXED_IN_3308_B1.items():
            if filename not in counts_by_file:
                counts_by_file[filename] = guarded_catch_alls_3308((UTILS_DIR_3308 / filename).read_text())
            with self.subTest(function=f"{filename}:{qualname}"):
                self.assertGreaterEqual(counts_by_file[filename].get(qualname, 0), expected)

    def test_the_scan_sees_a_guarded_and_an_unguarded_handler(self):
        """Control: the same scan counts a guarded handler and does NOT count the unguarded one, and
        a guard that returns (swallows conditionally) is not a guard."""
        source = textwrap.dedent(
            """
            def guarded():
                try:
                    write()
                except NON_RESUMABLE_DB_ERRORS:
                    raise
                except Exception:
                    return None

            def unguarded():
                try:
                    write()
                except Exception:
                    return None

            def fake_guard():
                try:
                    write()
                except NON_RESUMABLE_DB_ERRORS:
                    return None
                except Exception:
                    return None
            """
        )
        self.assertEqual(guarded_catch_alls_3308(source), {"guarded": 1, "unguarded": 0, "fake_guard": 0})
