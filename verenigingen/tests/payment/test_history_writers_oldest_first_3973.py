"""#3973 (ruling 2026-12-17, "oldest first, appended, in every history table"): every WRITER.

One test per writer that used to leave a table newest first, each through the real flow and
read back from the DB by idx: the Donation hook (add_donation_entry), the donor rebuild
(sync_donation_history) and the member payment_history rebuild (PaymentHistoryService).
The manager trim for payment_history is covered by the order assertions in
test_history_trim_keeps_newest_3240, and the integrity cleanup by
test_member_history_integrity (payment and fee sorts).
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.invoice_payments import build_eur_membership_invoice
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.utils.donation_history_manager import DonationHistoryManager


class TestHistoryWritersOldestFirst3973(EnhancedTestCase):
    def _donor_rows_3973(self, donor_name):
        return frappe.get_all(
            "Donation History",
            filters={"parent": donor_name, "parenttype": "Donor", "parentfield": "donor_history"},
            fields=["donation_reference", "donation_date", "idx"],
            order_by="idx asc",
        )

    def _donor_with_donations_3973(self, days_ago):
        donor = self.create_test_donor(donor_name="Order3973 Donor")
        # Created in the order given (newest first, oldest in the middle), so creation order,
        # name order and date order all differ.
        donations = [
            self.create_test_donation(donor=donor.name, donation_date=add_days(today(), -d))
            for d in days_ago
        ]
        return donor, {d.name: add_days(today(), -n) for d, n in zip(donations, days_ago)}

    def test_the_donation_hook_writes_donor_history_oldest_first(self):
        donor, dates = self._donor_with_donations_3973([1, 9, 5])
        rows = self._donor_rows_3973(donor.name)
        self.assertEqual(sorted(r.donation_reference for r in rows), sorted(dates), "all three rows present")
        self.assertEqual([r.idx for r in rows], [1, 2, 3])
        self.assertEqual(
            [str(r.donation_date) for r in rows],
            sorted(str(d) for d in dates.values()),
            "idx order must be oldest first by donation_date",
        )

    def test_the_donor_history_rebuild_writes_oldest_first(self):
        donor, dates = self._donor_with_donations_3973([2, 8, 4])
        donor.reload()
        donor.set("donor_history", [])
        donor.save()
        self.assertEqual(self._donor_rows_3973(donor.name), [], "control: the rebuild starts from empty")
        result = DonationHistoryManager.sync_donation_history(donor.name)
        self.assertTrue(result["success"], result)
        rows = self._donor_rows_3973(donor.name)
        self.assertEqual(len(rows), 3)
        self.assertEqual([r.idx for r in rows], [1, 2, 3])
        self.assertEqual([str(r.donation_date) for r in rows], sorted(str(d) for d in dates.values()))

    def test_the_payment_history_rebuild_writes_oldest_first_and_keeps_the_newest_n(self):
        from verenigingen.services.member.payment.payment_history_service import get_payment_history_service

        get_eur_test_company()
        self._ensure_test_item("TEST-MEMBERSHIP")
        member = self.create_test_member(
            first_name="Rebuild", last_name="Three973", email="rebuild3973@example.com"
        )
        member.reload()
        if not member.customer:
            member.create_customer()
            member.reload()
        member.set("payment_history", [])
        member.save()
        days_ago = [6, 1, 9, 3]
        invoices = {
            d: build_eur_membership_invoice(self, member.customer, 10.0, add_days(today(), -d))
            for d in days_ago
        }
        # Probe shortcut (db.set_value, not the billing flow): _fetch_invoices ranks by
        # custom_coverage_end_date when that column exists, and an invoice built without
        # coverage has NULL there, so without this the "newest 3" is undefined.
        for d, invoice in invoices.items():
            frappe.db.set_value("Sales Invoice", invoice.name, "custom_coverage_end_date", add_days(today(), -d))
        member.reload()
        result = get_payment_history_service().load_payment_history_batched(member, max_entries=3)
        self.assertTrue(result.success, result)
        member.save()
        rows = frappe.get_all(
            "Member Payment History",
            filters={"parent": member.name, "parenttype": "Member"},
            fields=["invoice", "posting_date", "idx"],
            order_by="idx asc",
        )
        newest_three = [invoices[d].name for d in sorted(days_ago)[:3]]
        self.assertEqual(sorted(r.invoice for r in rows), sorted(newest_three), "the cap keeps the NEWEST 3")
        self.assertEqual([r.idx for r in rows], [1, 2, 3])
        self.assertEqual(
            [str(r.posting_date) for r in rows],
            sorted(str(r.posting_date) for r in rows),
            "idx order must be oldest first by posting_date",
        )
        self.assertEqual([r.invoice for r in rows], [invoices[d].name for d in sorted(days_ago, reverse=True)[1:]])
