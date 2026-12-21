"""#4279: ``frappe.db.sql(query, params)`` applies ``query % params``, so a literal
``LIKE '%Foo%'`` in a parameterised query raises ``ValueError: unsupported format
character`` before it runs.  Fixed sites bind the pattern as a parameter."""

import ast
import re
import subprocess
from pathlib import Path
from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.utils.migration import stock_migration_warehouse_fix as warehouse_fix

APP_ROOT = Path(__file__).resolve().parents[3]
# Held PR #3814 owns this file's repair; drop the entry when it merges.
KNOWN_UNFIXED = {"scripts/test_balance_transaction_processing.py"}
LONE_PERCENT = re.compile(r"%(?![s(%])")


def _lone_percent_sites(source):
    """Lines of sql/multisql/execute calls with a params arg and a lone % in the query text."""
    sites = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        if name not in ("sql", "multisql", "execute") or not node.args:
            continue
        has_params = len(node.args) >= 2 or any(k.arg in ("values", "args", "params") for k in node.keywords)
        text = "".join(
            c.value
            for c in ast.walk(node.args[0])
            if isinstance(c, ast.Constant) and isinstance(c.value, str)
        )
        if has_params and LONE_PERCENT.search(text.replace("%%", "")):
            sites.append(node.lineno)
    return sites


class TestLikePercentWithParams4279(EnhancedTestCase):
    def test_emergency_warehouse_fallback_finds_boekhouden_warehouse(self):
        # Fault injected: the first lookup raises so the function takes its
        # `except` fallback, the reachable path holding the parameterised LIKE.
        company = get_eur_test_company()
        frappe.get_doc(
            {
                "doctype": "Warehouse",
                "warehouse_name": "_Test4279 Boekhouden",
                "company": company,
            }
        ).insert()
        # Mock justified: fault injection only, forces the real fallback query to run on the real row above.
        with patch.object(warehouse_fix.frappe.db, "get_value", side_effect=RuntimeError("injected")):
            result = warehouse_fix.get_or_create_migration_warehouse_fixed(company)
        self.assertIn("Boekhouden", result)
        self.assertTrue(frappe.db.exists("Warehouse", {"name": result, "company": company}))

    def test_emergency_fallback_never_returns_another_companys_warehouse(self):
        company = get_eur_test_company()
        other_company = frappe.get_all("Company", filters={"name": ["!=", company]}, pluck="name")
        self.assertTrue(other_company, "control needs a second company")
        frappe.get_doc(
            {"doctype": "Warehouse", "warehouse_name": "_Test4279 Other Boekhouden", "company": other_company[0]}
        ).insert()
        self.assertFalse(
            frappe.db.exists("Warehouse", {"company": company, "name": ["like", "%Boekhouden%"]}),
            "own company must have no Boekhouden warehouse for this control",
        )
        real_get_value = frappe.db.get_value
        calls = []

        def first_call_raises(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("injected")
            return real_get_value(*args, **kwargs)

        # Mock justified: fault injection on the first lookup only; every later call passes through to the real DB.
        with patch.object(warehouse_fix.frappe.db, "get_value", side_effect=first_call_raises):
            result = warehouse_fix.get_or_create_migration_warehouse_fixed(company)
        self.assertEqual(frappe.db.get_value("Warehouse", result, "company"), company)

    def test_dead_duplicate_cleanup_is_gone(self):
        self.assertFalse(hasattr(warehouse_fix, "clean_duplicate_migration_warehouses"))
        self.assertFalse((APP_ROOT / "scripts/cleanup/robust_cleanup_all_data.py").exists())

    def test_ratchet_no_lone_percent_in_parameterised_sql(self):
        files = subprocess.check_output(["git", "ls-files", "*.py"], cwd=APP_ROOT, text=True).split()
        found = {f for f in files if (APP_ROOT / f).exists() and _lone_percent_sites((APP_ROOT / f).read_text())}
        # One-sided: held PR #3814 deletes the known file, which must not redden this.
        self.assertEqual(found - KNOWN_UNFIXED, set())

    def test_ratchet_detector_sees_the_bad_shape_and_spares_the_good(self):
        bad = "frappe.db.sql(\"SELECT 1 WHERE a LIKE '%x%'\", (c,))"
        self.assertEqual(_lone_percent_sites(bad), [1])
        for ok in (
            "frappe.db.sql(\"SELECT 1 WHERE a LIKE '%%x%%' AND b=%s\", (c,))",
            "frappe.db.sql(\"SELECT 1 WHERE a LIKE '%x%'\")",
            'frappe.db.sql("SELECT 1 WHERE a LIKE %s", (p,))',
        ):
            self.assertEqual(_lone_percent_sites(ok), [])
