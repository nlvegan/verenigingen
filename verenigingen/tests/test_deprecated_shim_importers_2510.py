"""#2510 batches 1-2: no module imports the already-repointed ``verenigingen.utils`` shims.

The shims re-export from ``services/`` (or ``verenigingen_payments/``) behind a
DeprecationWarning, so a stale import keeps working and hides the old path. This
walks every .py file under ``verenigingen/`` and ``scripts/`` with ``ast`` (a raw grep
also matches hooks strings and prose) and refuses an import of a shim in the list.
"""

import ast
import os
import unittest

REPOINTED_SHIMS_2510 = (
    # batch 1
    "billing_constants",
    "chapter_membership_manager",
    "mollie_data_validator",
    "payment_alert_service",
    "sepa_parser",
    "sepa_sandbox",
    "volunteer_expense_setup",
    "volunteer_statistics",
    # batch 2
    "bank_integration",
    "chapter_utils",
    "donor_auto_creation",
    "donor_customer_sync",
    "donor_member_reconciliation",
    "mt940_import",
    "payment_utils",
    "volunteer_expense_portal_utils",
)
APP_ROOT_2510 = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def shim_imports_in_source_2510(source, shims=REPOINTED_SHIMS_2510):
    """Return (lineno, shim) for every absolute import of ``verenigingen.utils.<shim>``."""
    if not any(shim in source for shim in shims):  # skip ast.parse unless a shim name appears
        return []
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module]
            if node.module == "verenigingen.utils":
                names = [f"verenigingen.utils.{a.name}" for a in node.names]
        else:
            continue
        for name in names:
            parts = name.split(".")
            if parts[:2] == ["verenigingen", "utils"] and len(parts) > 2 and parts[2] in shims:
                found.append((node.lineno, parts[2]))
    return found


class TestDeprecatedShimImporters2510(unittest.TestCase):
    def test_scanner_sees_every_import_form(self):
        """Control: the scanner must flag each way of importing a shim."""
        source = (
            "from verenigingen.utils.sepa_parser import x\n"
            "import verenigingen.utils.sepa_sandbox\n"
            "from verenigingen.utils import billing_constants as bc\n"
            "def f():\n    from verenigingen.utils.mollie_data_validator import y\n"
            "from verenigingen.utils.error_handling import z\n"
            "from verenigingen.verenigingen_payments.utils.sepa_parser import ok\n"
            "from verenigingen.utils import donor_auto_creation\n"
        )
        self.assertEqual(
            [s for _, s in shim_imports_in_source_2510(source)],
            [
                "sepa_parser",
                "sepa_sandbox",
                "billing_constants",
                "donor_auto_creation",
                "mollie_data_validator",
            ],
        )
        self.assertEqual(shim_imports_in_source_2510("x = 1  # no shim name here\n"), [])

    def test_no_module_imports_a_repointed_shim(self):
        offenders = []
        roots = [os.path.join(APP_ROOT_2510, "verenigingen"), os.path.join(APP_ROOT_2510, "scripts")]
        for root in roots:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in ("node_modules", "__pycache__")]
                for filename in filenames:
                    if not filename.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, filename)
                    try:
                        with open(path, encoding="utf-8") as handle:
                            source = handle.read()
                        hits = shim_imports_in_source_2510(source)
                    except (SyntaxError, UnicodeDecodeError, ValueError):
                        continue
                    offenders += [f"{os.path.relpath(path, APP_ROOT_2510)}:{n} {s}" for n, s in hits]
        self.assertEqual(offenders, [], "import the canonical module, not the utils shim")
