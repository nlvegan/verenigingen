"""A test that writes ``Mollie Settings.mollie_bank_account`` must hand it back as it found it (#4307).

``test_payment_entry_factory_coverage`` wrote the Single with a raw ``frappe.db.set_value`` and
relied on the per-test rollback to undo it. That works only while NOTHING commits in the test; the
first ``frappe.db.commit()`` reached by the code under test (production services commit) makes
the write permanent, and the uncommitted restore is then rolled back. The Single is shared by
every later class in the shard, which is how a test company's account ended up configured on a
site and reddened the Mollie money-path modules.

FAULT INJECTION: each real caller is subclassed and its test body is followed by a
``frappe.db.commit()``, standing in for the commit a service inside the test would make. The
Single is read from the database in this same process afterwards, past frappe's value cache.
"""

import io
import unittest

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.mollie_settings import (
    clear_mollie_config_cache,
    pin_mollie_settings_bank_account,
)

SENTINEL = "SENTINEL-4307-NOT-AN-ACCOUNT"

# (module, class, test method that writes mollie_bank_account with a raw set_value)
WRITERS = [
    (
        "verenigingen.verenigingen_payments.mollie.services.shared.test_payment_entry_factory_coverage",
        "TestGetAccountsConfiguredMollieBankAccount",
        "test_configured_mollie_bank_account_is_honored_over_fallback",
    ),
]


def _bank_account_field():
    """Read the Single from the database, past frappe's per-process value cache."""
    row = frappe.db.sql(
        "select value from `tabSingles` where doctype=%s and field=%s",
        ("Mollie Settings", "mollie_bank_account"),
    )
    return (row[0][0] if row else None) or None


def _create_committing_class(cls, method_name):
    """``cls`` with ``method_name`` followed by a commit: what a service under test does."""
    original = getattr(cls, method_name)

    def run_then_commit(self):
        original(self)
        frappe.db.commit()

    return type("Committing" + cls.__name__, (cls,), {method_name: run_then_commit})


def _create_committed_baseline(test_case):
    """Make the sentinel the COMMITTED value (a pin alone is uncommitted), restored by the pin at cleanup."""
    pin_mollie_settings_bank_account(test_case, SENTINEL)
    frappe.db.commit()
    clear_mollie_config_cache()


class TestMollieBankAccountFieldRestored4307(EnhancedTestCase):
    def test_a_writer_that_commits_in_its_body_still_restores_the_field(self):
        for module, class_name, method_name in WRITERS:
            with self.subTest(writer=f"{class_name}.{method_name}"):
                cls = _create_committing_class(getattr(__import__(module, fromlist=["x"]), class_name), method_name)
                self._assert_restored_after_run(cls(method_name))

    def _assert_restored_after_run(self, case):
        _create_committed_baseline(self)
        self.assertEqual(SENTINEL, _bank_account_field(), "premise: the committed baseline is the sentinel")

        result = unittest.TextTestRunner(verbosity=0, stream=io.StringIO()).run(unittest.TestSuite([case]))

        self.assertEqual(1, result.testsRun)
        self.assertEqual([], result.failures + result.errors, "the writer's own test must pass")
        self.assertEqual(SENTINEL, _bank_account_field(), "the writer leaked Mollie Settings.mollie_bank_account")
