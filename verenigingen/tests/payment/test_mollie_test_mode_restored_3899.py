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
    pin_mollie_clearing_account,
    pin_mollie_settings_bank_account,
    pin_mollie_test_mode,
    pin_verenigingen_settings,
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


def _mollie_account_fields():
    """The two GL-account fields the gap chain points at its own accounts, read past the value cache."""
    rows = dict(
        frappe.db.sql(
            "select field, value from `tabSingles` where doctype=%s and field in (%s, %s)",
            ("Mollie Settings", "mollie_bank_account", "mollie_clearing_account"),
        )
    )
    return {f: rows.get(f) or None for f in ("mollie_bank_account", "mollie_clearing_account")}


def _verenigingen_fields():
    """Verenigingen Settings fields the gap chain writes, read past the value cache."""
    rows = dict(
        frappe.db.sql(
            "select field, value from `tabSingles` where doctype=%s and field in (%s, %s)",
            ("Verenigingen Settings", "company", "unrestricted_donation_account"),
        )
    )
    return {f: rows.get(f) or None for f in ("company", "unrestricted_donation_account")}


class TestMollieAccountFieldsRestored3899(EnhancedTestCase):
    """The gap chain also repoints ``mollie_bank_account`` / ``mollie_clearing_account`` (#3899 comments).

    Their only restore used to be ``tearDownClass``; a teardown that dies first left both pointing
    at a "_Test Company 2" account, and test_mollie_shared_payment_entry_factory then failed 2/25.
    FAULT INJECTION: the nested subclass raises from ``tearDownClass`` before restoring anything.
    """

    def test_the_account_fields_survive_a_class_teardown_that_dies(self):
        from verenigingen.tests.payment.test_mollie_gap_donation_financial_chain import (
            TestMollieDonationFinancialChain as Gap,
        )

        class DiesInTeardown(Gap):
            @classmethod
            def tearDownClass(cls):
                raise RuntimeError("injected: teardown dies before it restores")

        # Start from empty accounts (committed), so a leak of the gap chain's accounts shows.
        pin_mollie_settings_bank_account(self, None)
        pin_mollie_clearing_account(self, None)
        pin_mollie_test_mode(self, 0)
        frappe.db.value_cache.clear()
        before = _mollie_account_fields()
        self.assertEqual({"mollie_bank_account": None, "mollie_clearing_account": None}, before)
        # The injected teardown also skips the gap class's Verenigingen Settings restore; hand
        # those two fields back through addCleanup so this guard does not plant a dangling link.
        vs_before = _verenigingen_fields()
        # addCleanup is LIFO: registered BEFORE the pin, this check runs AFTER the pin restores.
        self.addCleanup(self._assert_verenigingen_fields_back, vs_before)
        pin_verenigingen_settings(self, **vs_before)

        name = "test_donation_journal_entry_link_is_persisted"
        result = unittest.TextTestRunner(verbosity=0, stream=io.StringIO()).run(
            unittest.TestSuite([DiesInTeardown(name)])
        )

        # Only the injected teardown error is expected; the test itself must have run and passed.
        self.assertEqual(1, result.testsRun)
        self.assertEqual([], result.failures)
        self.assertEqual(1, len(result.errors))
        self.assertIn("tearDownClass", str(result.errors[0][0]))
        self.assertEqual(before, _mollie_account_fields(), "the gap chain leaked Mollie Settings accounts")
        self.assertEqual(0, _test_mode(), "the gap chain leaked test_mode")

    def _assert_verenigingen_fields_back(self, expected):
        frappe.db.value_cache.clear()
        self.assertEqual(expected, _verenigingen_fields(), "the guard left Verenigingen Settings dirty")

    def test_control_the_nested_run_does_repoint_the_account_fields(self):
        # Without this, "unchanged" would also hold for a class that never wrote them.
        seen = []

        class Probe(unittest.TestCase):
            def test_probe(self_inner):
                pin_mollie_settings_bank_account(self_inner, "Probe Bank - X")
                pin_mollie_clearing_account(self_inner, "Probe Clearing - X")
                seen.append(_mollie_account_fields())

        unittest.TextTestRunner(verbosity=0, stream=io.StringIO()).run(unittest.TestSuite([Probe("test_probe")]))
        self.assertEqual([{"mollie_bank_account": "Probe Bank - X", "mollie_clearing_account": "Probe Clearing - X"}], seen)
