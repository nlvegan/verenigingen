"""A class that forces ``Mollie Settings.test_mode`` must hand it back as it found it (#3899).

``test_mollie_gap_donation_financial_chain`` set ``test_mode=1`` in ``setUp`` and never restored
it, so every later class in the shard saw a sandbox flag it never asked for. The leak is only
visible from OUTSIDE the class that caused it, so each real caller is run here in a nested
unittest run and the Single is read from the database in this same process afterwards.

The site starts at ``test_mode=0`` (committed) so a leak of ``1`` is distinguishable.
"""

import io
import unittest

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.mollie_settings import (
    clear_mollie_config_cache,
    pin_mollie_test_mode,
)

# Every class that forces test_mode=1 in its Mollie settings setup.
CALLERS = [
    (
        "verenigingen.tests.payment.test_mollie_gap_donation_financial_chain",
        "TestMollieDonationFinancialChain",
    ),
    (
        "verenigingen.tests.payment.test_mollie_gap_donation_financial_chain",
        "TestMollieDonationChargebackBooking638",
    ),
    ("verenigingen.tests.payment.test_recurring_donation_charge", None),
    ("verenigingen.tests.payment.test_donation_subscription_activation", "TestDonationSubscriptionActivation"),
    ("verenigingen.tests.payment.test_mollie_integration_invariants", None),
]


def _test_mode():
    """Read the Single from the database, past frappe's per-process value cache."""
    row = frappe.db.sql(
        "select value from `tabSingles` where doctype=%s and field=%s",
        ("Mollie Settings", "test_mode"),
    )
    return int(row[0][0] or 0) if row else 0


def _forcing_class(module, class_name):
    """The class in ``module`` whose source forces test_mode (the one name when given)."""
    mod = __import__(module, fromlist=["x"])
    if class_name:
        return getattr(mod, class_name)
    import inspect

    for _, cls in inspect.getmembers(mod, inspect.isclass):
        if cls.__module__ == module and issubclass(cls, unittest.TestCase):
            source = inspect.getsource(cls)
            if '"test_mode", 1' in source or "pin_mollie_test_mode(self, 1)" in source:
                return cls
    raise AssertionError(f"no test_mode-forcing class in {module}")


class TestMollieTestModeRestored3899(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._start_from_zero()

    def _start_from_zero(self):
        """Each caller starts from 0, so one caller's leak cannot be mistaken for the next one's start.

        Pinned through the support helper, whose cleanup commits the restore: the nested callers
        commit, which makes this 0 permanent, so only a committed restore puts the site back.
        """
        pin_mollie_test_mode(self, 0)
        # get_single_value is cached per process; a stale 1 would be "restored" by the callers.
        frappe.db.value_cache.clear()

    def _run_first(self, cls):
        names = unittest.TestLoader().getTestCaseNames(cls)[:1]
        suite = unittest.TestSuite([cls(n) for n in names])
        result = unittest.TextTestRunner(verbosity=0, stream=io.StringIO()).run(suite)
        self.assertEqual(len(names), result.testsRun, "the nested run must really run the class's tests")
        self.assertEqual([], result.errors + result.failures, "the nested caller must itself pass")

    def test_every_caller_that_forces_test_mode_restores_it(self):
        for module, class_name in CALLERS:
            with self.subTest(module=module, cls=class_name):
                self._start_from_zero()
                cls = _forcing_class(module, class_name)
                self._run_first(cls)
                self.assertEqual(0, _test_mode(), f"{cls.__name__} leaked test_mode=1")

    def test_control_the_nested_run_does_force_test_mode(self):
        # Without this, "restored to 0" would also hold for a class that never wrote 1.
        seen = []

        class Probe(unittest.TestCase):
            def test_probe(self_inner):
                pin_mollie_test_mode(self_inner, 1)
                seen.append(_test_mode())

        unittest.TextTestRunner(verbosity=0, stream=io.StringIO()).run(unittest.TestSuite([Probe("test_probe")]))
        self.assertEqual([1], seen)
        self.assertEqual(0, _test_mode(), "pin_mollie_test_mode must put the value back via addCleanup")
