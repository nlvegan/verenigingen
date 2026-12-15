"""Mollie Settings fields must not depend on ``tearDownClass`` to be put back (#3899, slice 2).

Four modules pointed ``mollie_clearing_account`` / ``mollie_bank_account`` (and some ``test_mode``)
at their own fixtures and restored them only in ``tearDownClass``. A teardown that dies first left
the Single pointing at a deleted or foreign-company account for every later class in the shard.
Slice 1 fixed the gap-chain module (see ``test_mollie_test_mode_restored_3899``).

FAULT INJECTION: each nested subclass overrides ``tearDownClass`` to raise before restoring
anything. The real class body, setUp and tests run unchanged; the Single is read from the database
in this process afterwards.
"""

import io
import unittest

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.mollie_settings import (
    clear_mollie_config_cache,
    pin_mollie_clearing_account,
    pin_mollie_settings,
    pin_mollie_settings_bank_account,
    pin_mollie_test_mode,
    pin_payments_settings,
    pin_verenigingen_settings,
)

# Mollie Settings fields the four modules write. test_mode is seeded 0 (the modules force 1).
MOLLIE_FIELDS = (
    "mollie_bank_account",
    "mollie_clearing_account",
    "test_mode",
    "payment_processing_fees_account",
)

# The other Singles the four modules write. Their restores are ALSO in the skipped tearDownClass
# (still tearDownClass-only; out of #3899 scope), so the guard pins them around the nested run.
OTHER_SINGLES = {
    "Verenigingen Settings": ("company", "unrestricted_donation_account"),
    "Verenigingen Payments Settings": ("dues_income_account", "dues_payments_receivable_account"),
}

# (module, the class that repoints Mollie Settings in setUp; the first test of each is run. The dues
# class is one whose first test commits mid-test via _matched_member, the path that flushes the pins)
# The last element: the class writes payment_processing_fees_account (only the dues sweep does), so
# the fees account is seeded for it alone. An invalid fees account fails Mollie GL validation in
# the other classes, which never touch the field and so cannot leak it.
CALLERS = [
    ("verenigingen.tests.payment.test_recurring_donation_charge", "TestRecurringChargeWebhookWiring", False),
    (
        "verenigingen.tests.payment.test_mollie_integration_invariants",
        "TestFullyProcessedPathDoesNotFetch",
        False,
    ),
    (
        "verenigingen.tests.payment.test_donation_subscription_activation",
        "TestDonationSubscriptionActivation",
        False,
    ),
    (
        "verenigingen.verenigingen_payments.mollie.tests.test_dues_payment_processor_coverage_sweep",
        "TestProcessDuesBankTransactionWithInvoice",
        True,
    ),
]

SENTINEL = "Sentinel 3899b - X"


def _read_singles_3899b():
    """Every field the guard checks, read from the database past frappe's per-process value cache.

    test_mode 0 and unset are the same state, so they are folded together.
    """
    out = {}
    fields = {"Mollie Settings": MOLLIE_FIELDS, **OTHER_SINGLES}
    for doctype, names in fields.items():
        rows = dict(
            frappe.db.sql(
                "select field, value from `tabSingles` where doctype=%s and field in %s", (doctype, names)
            )
        )
        for f in names:
            out[(doctype, f)] = None if rows.get(f) in (None, "", "0") else rows[f]
    return out


def _seed_sentinels(inner, seed_fees=True):
    """Give every checked field a value the class under test does not write, via the existing pins.

    A class that leaks the value the site already held would otherwise be masked. Each pin
    restores the field to what it held before, on ``addCleanup``.
    """
    pin_mollie_settings_bank_account(inner, SENTINEL)
    pin_mollie_clearing_account(inner, SENTINEL)
    pin_mollie_test_mode(inner, 0)
    if seed_fees:
        pin_mollie_settings(inner, payment_processing_fees_account=SENTINEL)
    pin_verenigingen_settings(inner, **{f: SENTINEL for f in OTHER_SINGLES["Verenigingen Settings"]})
    pin_payments_settings(inner, **{f: SENTINEL for f in OTHER_SINGLES["Verenigingen Payments Settings"]})
    frappe.db.value_cache.clear()


def _run_seeded_3899b(suite, seed_fees):
    """Run ``suite`` inside a probe that seeds sentinels first.

    Returns ``(result, original, seeded, after_run, final)``: ``after_run`` is what the nested
    class left behind (its teardown died), ``final`` is read once the probe's pins have run.
    """
    frappe.db.value_cache.clear()
    original = _read_singles_3899b()
    box = {}

    class Seeded(unittest.TestCase):
        def test_run(inner):
            _seed_sentinels(inner, seed_fees)
            box["seeded"] = _read_singles_3899b()
            box["result"] = unittest.TextTestRunner(verbosity=0, stream=io.StringIO()).run(suite)
            frappe.db.value_cache.clear()
            clear_mollie_config_cache()
            box["after_run"] = _read_singles_3899b()

    unittest.TextTestRunner(verbosity=0, stream=io.StringIO()).run(unittest.TestSuite([Seeded("test_run")]))
    frappe.db.value_cache.clear()
    return box["result"], original, box["seeded"], box["after_run"], _read_singles_3899b()


class TestMollieSettingsSurviveADyingTeardown3899b(EnhancedTestCase):
    def test_a_class_teardown_that_dies_leaks_no_mollie_setting(self):
        for module, class_name, seed_fees in CALLERS:
            with self.subTest(cls=class_name):
                cls = getattr(__import__(module, fromlist=["x"]), class_name)

                class DiesInTeardown(cls):
                    @classmethod
                    def tearDownClass(klass):
                        raise RuntimeError("injected: teardown dies before it restores")

                names = unittest.TestLoader().getTestCaseNames(cls)[:1]
                result, original, seeded, after_run, final = _run_seeded_3899b(
                    unittest.TestSuite([DiesInTeardown(n) for n in names]), seed_fees
                )

                self.assertEqual(1, result.testsRun)
                self.assertEqual([], result.failures)
                self.assertEqual(1, len(result.errors), result.errors)
                self.assertIn("tearDownClass", str(result.errors[0][0]))
                mollie = [k for k in seeded if k[0] == "Mollie Settings"]
                self.assertEqual(
                    {k: seeded[k] for k in mollie},
                    {k: after_run[k] for k in mollie},
                    f"{class_name} leaked Mollie Settings",
                )
                self.assertEqual(original, final, f"{class_name} left a Single unrestored")

    def test_control_the_seed_is_visible_and_the_callers_do_repoint_the_fields(self):
        # Without this, "unchanged" also holds for a seed that never landed or a class that never wrote.
        seen = {}

        class Probe(unittest.TestCase):
            def test_probe(self_inner):
                _seed_sentinels(self_inner)
                seen["seeded"] = _read_singles_3899b()
                pin_mollie_settings_bank_account(self_inner, "Probe Bank - X")
                pin_mollie_test_mode(self_inner, 1)
                seen["probed"] = _read_singles_3899b()

        unittest.TextTestRunner(verbosity=0, stream=io.StringIO()).run(unittest.TestSuite([Probe("test_probe")]))
        ms = "Mollie Settings"
        self.assertEqual(SENTINEL, seen["seeded"][(ms, "mollie_bank_account")])
        self.assertEqual(SENTINEL, seen["seeded"][(ms, "payment_processing_fees_account")])
        self.assertEqual("Probe Bank - X", seen["probed"][(ms, "mollie_bank_account")])
        self.assertEqual("1", seen["probed"][(ms, "test_mode")])
