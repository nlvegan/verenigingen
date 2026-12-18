"""#4454: the capped invoice fetch of the payment_history rebuild.

`PaymentHistoryService._fetch_invoices` ranks by `custom_coverage_end_date` (the running-period
ledger). MariaDB sorts NULL last in DESC, so an invoice WITHOUT coverage dates was the first to
fall out of the cap however recent, and ties on the coverage end came back in undefined order.
Through the real rebuild (`load_payment_history_batched`) this asserts:
  * a RECENT invoice with NULL coverage is kept (ranked by its posting_date), and
  * a tie on coverage end is broken by posting_date desc, then name desc.

Probe shortcut: coverage dates are written with db.set_value, not the billing flow, so the
ranking inputs are exact.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.invoice_payments import build_eur_membership_invoice
from verenigingen.tests.support.sepa_test_company import get_eur_test_company


class TestPaymentHistoryFetchOrder4454(EnhancedTestCase):
    def _invoice_for_fetch_order_4454(self, customer, posted_days_ago, coverage_end_days_ago):
        invoice = build_eur_membership_invoice(self, customer, 10.0, add_days(today(), -posted_days_ago))
        coverage_end = (
            add_days(today(), -coverage_end_days_ago) if coverage_end_days_ago is not None else None
        )
        frappe.db.set_value("Sales Invoice", invoice.name, "custom_coverage_end_date", coverage_end)
        return invoice.name

    def _member_with_invoices_4454(self, with_twins=False):
        get_eur_test_company()
        self._ensure_test_item("TEST-MEMBERSHIP")
        member = self.create_test_member(
            first_name="Fetch", last_name="Order4454", email="fetchorder4454@example.com"
        )
        member.reload()
        if not member.customer:
            member.create_customer()
            member.reload()
        member.set("payment_history", [])
        member.save()

        # (posted_days_ago, coverage_end_days_ago). Three invoices TIE on coverage end; the
        # one that should win the tie is created FIRST, so its name sorts LOWEST: `name desc`
        # alone would order the tie group oldest-posted first, the opposite of `posting_date desc`.
        specs = {
            "tie_oldest": (220, 180),
            "tie_middle": (210, 180),
            "tie_newest": (200, 180),
            "older_period": (300, 270),
            "oldest_period": (400, 370),
            "recent_null": (1, None),
            # Control for a "NULLs first" wrong fix: an OLD invoice without coverage must NOT
            # crowd the cap, it ranks by its (ancient) posting_date.
            "ancient_null": (500, None),
            # Same posting_date AND same coverage end: only `name desc` orders these.
            "twin_a": (150, 120),
            "twin_b": (150, 120),
        }
        order = ["ancient_null", "oldest_period", "older_period", "tie_newest", "tie_middle", "tie_oldest"]
        if with_twins:
            order += ["twin_a", "twin_b"]
        order.append("recent_null")
        names = {
            key: self._invoice_for_fetch_order_4454(member.customer, *specs[key]) for key in order
        }
        return member, names

    def test_recent_null_coverage_invoice_is_kept_and_ties_are_deterministic(self):
        from verenigingen.services.member.payment.payment_history_service import get_payment_history_service

        member, names = self._member_with_invoices_4454()
        cap = 3
        self.assertGreater(len(names), cap, "control: more invoices than the cap")
        self.assertIsNone(
            frappe.db.get_value("Sales Invoice", names["recent_null"], "custom_coverage_end_date"),
            "control: the recent invoice really has no coverage dates",
        )

        member.reload()
        result = get_payment_history_service().load_payment_history_batched(member, max_entries=cap)
        self.assertTrue(result.success, result)
        kept = {row.invoice for row in member.payment_history}

        self.assertNotIn(names["ancient_null"], kept, "an OLD invoice without coverage does not crowd the cap")
        self.assertEqual(
            kept,
            {names["recent_null"], names["tie_newest"], names["tie_middle"]},
            "the cap keeps the newest 3: the recent NULL-coverage invoice (ranked by posting_date) "
            "and, of the three tied on coverage end, the two with the newest posting_date",
        )

    def test_fetch_order_of_a_coverage_tie_is_posting_date_then_name_desc(self):
        from verenigingen.services.member.payment.payment_history_service import get_payment_history_service

        member, names = self._member_with_invoices_4454(with_twins=True)
        fetched = [
            inv.name
            for inv in get_payment_history_service()._fetch_invoices(member.customer, len(names))
        ]
        self.assertEqual(
            fetched,
            [
                names["recent_null"],
                names["twin_b"],
                names["twin_a"],
                names["tie_newest"],
                names["tie_middle"],
                names["tie_oldest"],
                names["older_period"],
                names["oldest_period"],
                names["ancient_null"],
            ],
        )
