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
    pin_mollie_settings_bank_account,
    pin_mollie_test_mode,
    pin_payments_settings,
    pin_verenigingen_settings,
)

FIELDS = ("mollie_bank_account", "mollie_clearing_account", "test_mode")

# (module, the class that repoints Mollie Settings in setUp; the first test of each is run. The dues class is one whose first test commits mid-test via _matched_member, the path that flushes the pins)
CALLERS = [
    ("verenigingen.tests.payment.test_recurring_donation_charge", "TestRecurringChargeWebhookWiring"),
    ("verenigingen.tests.payment.test_mollie_integration_invariants", "TestFullyProcessedPathDoesNotFetch"),
    ("verenigingen.tests.payment.test_donation_subscription_activation", "TestDonationSubscriptionActivation"),
    (
        "verenigingen.verenigingen_payments.mollie.tests.test_dues_payment_processor_coverage_sweep",
        "TestProcessDuesBankTransactionWithInvoice",
    ),
]

# The other Singles the four modules write. Their restores are ALSO in the skipped tearDownClass,
# so the injected failure would leak them; the guard pins them around the nested run and checks.
OTHER_SINGLES = {
    "Verenigingen Settings": ("company", "unrestricted_donation_account"),
    "Verenigingen Payments Settings": ("dues_income_account", "dues_payments_receivable_account"),
}


def _other_singles_3899b():
    """Those fields read from the database, past frappe's per-process value cache."""
    out = {}
    for doctype, fields in OTHER_SINGLES.items():
        rows = dict(
            frappe.db.sql(
                "select field, value from `tabSingles` where doctype=%s and field in %s", (doctype, fields)
            )
        )
        out.update({(doctype, f): rows.get(f) or None for f in fields})
    return out


def _run_with_other_singles_pinned(suite):
    """Run ``suite`` inside a probe test that pins the other Singles first.

    Returns ``(result, before, after)``: ``after`` is read once the probe's cleanups have run,
    so it shows what the pins put back after the nested class's teardown died.
    """
    frappe.db.value_cache.clear()
    before = _other_singles_3899b()
    box = []

    class Pinned(unittest.TestCase):
        def test_run(inner):
            pin_verenigingen_settings(inner, **{f: before[("Verenigingen Settings", f)] for f in OTHER_SINGLES["Verenigingen Settings"]})
            pin_payments_settings(inner, **{f: before[("Verenigingen Payments Settings", f)] for f in OTHER_SINGLES["Verenigingen Payments Settings"]})
            box.append(unittest.TextTestRunner(verbosity=0, stream=io.StringIO()).run(suite))

    unittest.TextTestRunner(verbosity=0, stream=io.StringIO()).run(unittest.TestSuite([Pinned("test_run")]))
    return box[0], before, _other_singles_3899b()


def _mollie_fields_3899b():
    """The Single's fields read from the database, past frappe's per-process value cache."""
    rows = dict(
        frappe.db.sql(
            "select field, value from `tabSingles` where doctype=%s and field in %s",
            ("Mollie Settings", FIELDS),
        )
    )
    # test_mode 0 and unset are the same state; fold them so the empty start compares equal.
    return {f: (None if rows.get(f) in (None, "", "0") else rows[f]) for f in FIELDS}


class TestMollieSettingsSurviveADyingTeardown3899b(EnhancedTestCase):
    def test_a_class_teardown_that_dies_leaks_no_mollie_setting(self):
        for module, class_name in CALLERS:
            with self.subTest(cls=class_name):
                cls = getattr(__import__(module, fromlist=["x"]), class_name)

                class DiesInTeardown(cls):
                    @classmethod
                    def tearDownClass(klass):
                        raise RuntimeError("injected: teardown dies before it restores")

                # A committed, empty start so a leak of the class's own accounts shows.
                pin_mollie_settings_bank_account(self, None)
                pin_mollie_clearing_account(self, None)
                pin_mollie_test_mode(self, 0)
                frappe.db.value_cache.clear()
                before = _mollie_fields_3899b()
                self.assertEqual(dict.fromkeys(FIELDS), before)

                names = unittest.TestLoader().getTestCaseNames(cls)[:1]
                result, others_before, others_after = _run_with_other_singles_pinned(
                    unittest.TestSuite([DiesInTeardown(n) for n in names])
                )

                self.assertEqual(1, result.testsRun)
                self.assertEqual([], result.failures)
                self.assertEqual(1, len(result.errors), result.errors)
                self.assertIn("tearDownClass", str(result.errors[0][0]))
                clear_mollie_config_cache()
                self.assertEqual(before, _mollie_fields_3899b(), f"{class_name} leaked Mollie Settings")
                self.assertEqual(others_before, others_after, f"{class_name} left other Singles unrestored")

    def test_control_the_callers_do_repoint_the_fields(self):
        # Without this, "unchanged" also holds for a class that never wrote the fields.
        seen = []

        class Probe(unittest.TestCase):
            def test_probe(self_inner):
                pin_mollie_settings_bank_account(self_inner, "Probe Bank - X")
                pin_mollie_clearing_account(self_inner, "Probe Clearing - X")
                pin_mollie_test_mode(self_inner, 1)
                seen.append(_mollie_fields_3899b())

        unittest.TextTestRunner(verbosity=0, stream=io.StringIO()).run(unittest.TestSuite([Probe("test_probe")]))
        self.assertEqual(
            [{"mollie_bank_account": "Probe Bank - X", "mollie_clearing_account": "Probe Clearing - X", "test_mode": "1"}],
            seen,
        )
