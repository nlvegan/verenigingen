"""#4547: the payment_history rebuild and the incremental trim use ONE cap and ONE ranking.

The rebuild (`PaymentHistoryService.load_payment_history_batched`) capped at
`Verenigingen Settings.max_payment_history_entries` and ranked by coverage end (posting date when
there is none, #4454); the trim (`get_payment_history_manager()._trim_history`) kept a hardcoded
30 ranked by posting_date. For a member with more invoices than the cap, the two paths kept
DIFFERENT rows.

The fixture makes the two orders disagree on purpose: three old-posted invoices whose coverage
ends recently, three new-posted invoices whose coverage ended long ago.

Probe shortcuts: coverage dates are written with db.set_value (exact ranking inputs), and the
trim is driven by calling `_trim_history()` on a manager over the rebuilt rows rather than
through an invoice event.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.invoice_payments import build_eur_membership_invoice
from verenigingen.tests.support.sepa_test_company import get_eur_test_company


class TestPaymentHistoryOneCapOneRanking4547(EnhancedTestCase):
    SPECS_4547 = {  # (posted days ago, coverage end days ago)
        "late_cov_a": (100, 10),
        "late_cov_b": (90, 20),
        "late_cov_c": (80, 30),
        "early_cov_d": (5, 400),
        "early_cov_e": (4, 380),
        "early_cov_f": (3, 360),
    }
    CAP_4547 = 3

    def _set_cap_4547(self, cap):
        previous = frappe.db.get_single_value("Verenigingen Settings", "max_payment_history_entries")
        frappe.db.set_single_value("Verenigingen Settings", "max_payment_history_entries", cap)
        self.addCleanup(
            frappe.db.set_single_value, "Verenigingen Settings", "max_payment_history_entries", previous
        )

    def _member_4547(self):
        get_eur_test_company()
        self._ensure_test_item("TEST-MEMBERSHIP")
        member = self.create_test_member(first_name="Cap", last_name="Rank4547", email="caprank4547@example.com")
        member.reload()
        if not member.customer:
            member.create_customer()
            member.reload()
        names = {}
        for key, (posted, cov_end) in self.SPECS_4547.items():
            invoice = build_eur_membership_invoice(self, member.customer, 10.0, add_days(today(), -posted))
            end = add_days(today(), -cov_end)
            frappe.db.set_value(
                "Sales Invoice",
                invoice.name,
                {"custom_coverage_start_date": add_days(end, -29), "custom_coverage_end_date": end},
            )
            names[key] = invoice.name
        member.reload()
        member.set("payment_history", [])
        return member, names

    def _by_coverage_4547(self, names):
        return {names[k] for k in ("late_cov_a", "late_cov_b", "late_cov_c")}

    def _rebuild_4547(self, member, cap=None):
        from verenigingen.services.member.payment.payment_history_service import get_payment_history_service

        result = get_payment_history_service().load_payment_history_batched(member, max_entries=cap)
        self.assertTrue(result.success, result)
        return [row.invoice for row in member.payment_history]

    def _trim_4547(self, member):
        from verenigingen.utils.member_financial_history_manager import get_payment_history_manager

        get_payment_history_manager(member)._trim_history()
        return [row.invoice for row in member.payment_history]

    def test_rebuild_and_trim_keep_the_same_top_n_by_coverage_end(self):
        member, names = self._member_4547()
        self._set_cap_4547(self.CAP_4547)
        self.assertGreater(len(names), self.CAP_4547, "control: more invoices than the cap")

        rebuilt = self._rebuild_4547(member)  # cap from the setting
        self.assertEqual(set(rebuilt), self._by_coverage_4547(names), "rebuild keeps top-N by coverage end")

        member.set("payment_history", [])
        self.assertEqual(len(self._rebuild_4547(member, cap=len(names))), len(names), "control: all rows")
        trimmed = self._trim_4547(member)

        self.assertEqual(set(trimmed), set(rebuilt), "trim keeps the rows the rebuild keeps")
        self.assertEqual(
            trimmed,
            [names["late_cov_c"], names["late_cov_b"], names["late_cov_a"]],
            "kept rows stay oldest-ranked first, as the rebuild writes them (#3973)",
        )

    def test_trim_cap_follows_the_setting(self):
        member, names = self._member_4547()
        self._set_cap_4547(5)
        self._rebuild_4547(member, cap=len(names))
        self.assertEqual(len(self._trim_4547(member)), 5, "a cap of 5 keeps 5, not a hardcoded 30")

    def test_row_without_coverage_ranks_by_posting_date_in_the_trim(self):
        member, names = self._member_4547()
        self._set_cap_4547(self.CAP_4547)
        self._rebuild_4547(member, cap=len(names))
        # the newest-posted row has no coverage end: it ranks by posting_date (#4454), so it is kept
        row = next(r for r in member.payment_history if r.invoice == names["early_cov_f"])
        row.coverage_start_date = None
        row.coverage_end_date = None
        kept = set(self._trim_4547(member))
        self.assertIn(names["early_cov_f"], kept)
        self.assertNotIn(names["late_cov_c"], kept, "control: it displaced the lowest coverage-ranked row")
