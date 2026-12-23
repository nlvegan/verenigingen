"""#4438: ``Member.refresh_payment_entry`` is an INCREMENTAL refresh.

Its three helper methods were deleted in afb87d539, so every call raised AttributeError, wrote an
Error Log row and fell back to a full rebuild. It now refreshes exactly the rows of the Sales
Invoices the Payment Entry references (update, or insert when there is no row yet) through the
history manager, and touches nothing else.

Real submitted invoices and Payment Entries throughout. PROBE SHORTCUT, on purpose: the "stale"
sentinel on the rows of the invoices that must NOT be touched is written with ``frappe.db.set_value``
on the child row. A full rebuild or an update-all would repair it; an exact-scope update cannot.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.driver_lock_fault import persistent_select_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

SENTINEL = 7777.0
ROW_FIELDS = ["name", "modified", "idx", "outstanding_amount", "payment_status", "posting_date"]


class TestRefreshPaymentEntryIncremental4438(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="Incr", last_name="Pay4438")
        self.link_member_to_customer(self.member)
        self.member.reload()

    # -- helpers ---------------------------------------------------------------------------------------

    def _submitted_invoice_4438(self, days_ago):
        invoice = self.create_test_sales_invoice(
            self.member.name,
            naming_series=f"IP4438-{frappe.generate_hash(length=8).upper()}-.#####",
            status="Draft",
            posting_date=add_days(today(), -days_ago),
        )
        invoice.submit()
        self.track_doc("Sales Invoice", invoice.name)
        return invoice

    def _pay_4438(self, invoice):
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        pe = get_payment_entry("Sales Invoice", invoice.name)
        pe.reference_no = f"IP4438-{frappe.generate_hash(length=6)}"
        pe.reference_date = today()
        pe.save()
        pe.submit()
        self.track_doc("Payment Entry", pe.name)
        return pe

    def _rows_4438(self):
        return {
            r.invoice: r
            for r in frappe.get_all(
                "Member Payment History",
                filters={"parent": self.member.name},
                fields=ROW_FIELDS + ["invoice"],
            )
        }

    def _snapshot_4438(self, row):
        return tuple(row[f] for f in ROW_FIELDS)

    def _seed_4438(self):
        self.assertTrue(self.member.load_payment_history())
        self.member.reload()

    def _error_log_count_4438(self, marker):
        return frappe.db.count("Error Log", {"creation": [">=", marker]})

    # -- the fix ------------------------------------------------------------------------------------------

    def test_only_the_paid_invoices_row_changes_and_nothing_is_rebuilt(self):
        inv_a, inv_b, inv_c = (self._submitted_invoice_4438(d) for d in (30, 20, 10))
        self._seed_4438()
        rows = self._rows_4438()
        self.assertEqual(set(rows), {inv_a.name, inv_b.name, inv_c.name})
        self.assertEqual(rows[inv_a.name].payment_status, "Unpaid", "precondition: A is unpaid")

        pe = self._pay_4438(inv_a)
        # B and C are made visibly stale: only an update that wrongly reaches them can repair this.
        for inv in (inv_b, inv_c):
            frappe.db.set_value(
                "Member Payment History",
                rows[inv.name].name,
                "outstanding_amount",
                SENTINEL,
                update_modified=False,
            )
        rows = self._rows_4438()
        before_b, before_c = self._snapshot_4438(rows[inv_b.name]), self._snapshot_4438(rows[inv_c.name])
        a_row_name = rows[inv_a.name].name
        marker = frappe.utils.now_datetime()

        self.member = frappe.get_doc("Member", self.member.name)
        result = self.member.refresh_payment_entry(pe.name)

        self.assertEqual(self._error_log_count_4438(marker), 0, "no Error Log row: no AttributeError fallback")
        self.assertEqual(result["status"], "incremental_update_completed")
        self.assertEqual(result["invoices_updated"], 1)
        after = self._rows_4438()
        self.assertEqual(set(after), {inv_a.name, inv_b.name, inv_c.name})
        self.assertEqual(after[inv_a.name].payment_status, "Paid")
        self.assertEqual(after[inv_a.name].outstanding_amount, 0)
        self.assertEqual(after[inv_a.name].name, a_row_name, "A's row was updated in place, not rebuilt")
        self.assertEqual(self._snapshot_4438(after[inv_b.name]), before_b)
        self.assertEqual(self._snapshot_4438(after[inv_c.name]), before_c)
        self.assertEqual(after[inv_b.name].outstanding_amount, SENTINEL, "a full rebuild would have healed B")

    def test_an_invoice_without_a_row_is_inserted_and_the_cap_still_trims(self):
        cap = 3
        previous = frappe.db.get_single_value("Verenigingen Settings", "max_payment_history_entries")
        frappe.db.set_single_value("Verenigingen Settings", "max_payment_history_entries", cap)
        self.addCleanup(
            frappe.db.set_single_value, "Verenigingen Settings", "max_payment_history_entries", previous
        )
        old = [self._submitted_invoice_4438(d) for d in (40, 30, 20)]
        self._seed_4438()
        self.assertEqual(set(self._rows_4438()), {i.name for i in old}, "precondition: a full cap")
        newest = self._submitted_invoice_4438(0)
        frappe.db.delete("Member Payment History", {"parent": self.member.name, "invoice": newest.name})
        self.assertNotIn(newest.name, self._rows_4438(), "precondition: the newest invoice has no row")
        pe = self._pay_4438(newest)

        self.member = frappe.get_doc("Member", self.member.name)
        result = self.member.refresh_payment_entry(pe.name)

        self.assertEqual(result["status"], "incremental_update_completed")
        after = self._rows_4438()
        self.assertEqual(after[newest.name].payment_status, "Paid")
        self.assertEqual(len(after), cap, "the cap trim applied to the incremental insert")
        self.assertNotIn(old[0].name, after, "the oldest row went out")
        self.assertEqual(set(after), {old[1].name, old[2].name, newest.name})

    def test_control_a_payment_entry_without_invoice_references_changes_nothing(self):
        inv_a = self._submitted_invoice_4438(10)
        self._seed_4438()
        rows = self._rows_4438()
        frappe.db.set_value(
            "Member Payment History", rows[inv_a.name].name, "outstanding_amount", SENTINEL, update_modified=False
        )
        before = self._snapshot_4438(self._rows_4438()[inv_a.name])
        unallocated = self.create_test_payment_entry(party=self.member.customer, paid_amount=10.0)
        self.assertFalse(unallocated.references, "control: this Payment Entry references no invoice")
        marker = frappe.utils.now_datetime()

        self.member = frappe.get_doc("Member", self.member.name)
        result = self.member.refresh_payment_entry(unallocated.name)

        self.assertEqual(result["status"], "skipped")
        self.assertEqual(self._error_log_count_4438(marker), 0)
        self.assertEqual(self._snapshot_4438(self._rows_4438()[inv_a.name]), before)

    def test_control_another_customers_invoice_gets_no_row_here(self):
        other = self.create_test_member(first_name="Other", last_name="Pay4438")
        self.link_member_to_customer(other)
        other.reload()
        other_invoice = self.create_test_sales_invoice(
            other.name,
            naming_series=f"IP4438-{frappe.generate_hash(length=8).upper()}-.#####",
            status="Draft",
        )
        other_invoice.submit()
        self.track_doc("Sales Invoice", other_invoice.name)
        pe = self._pay_4438(other_invoice)

        self.member = frappe.get_doc("Member", self.member.name)
        result = self.member.refresh_payment_entry(pe.name)

        self.assertEqual(result["status"], "skipped")
        self.assertNotIn(other_invoice.name, self._rows_4438())

    def test_an_ordinary_failure_of_the_incremental_path_falls_back_to_the_full_refresh(self):
        """Fault injected at the MySQLdb driver (ordinary error 1064, not a lock error) while the entry
        builder reads the invoice: the incremental write fails, one Error Log row is written and the full
        refresh runs and heals the member's history."""
        inv_a = self._submitted_invoice_4438(10)
        self._seed_4438()
        pe = self._pay_4438(inv_a)
        self.expectErrorLog("Incremental payment history update failed", "Financial History")
        self.member = frappe.get_doc("Member", self.member.name)

        with persistent_select_fault(("build_invoice_entry",), "Sales Invoice", 1064) as fired:
            result = self.member.refresh_payment_entry(pe.name)

        self.assertTrue(fired, "fault never reached the incremental invoice read")
        self.assertTrue(result, "the fallback full refresh ran")
        self.assertEqual(self._rows_4438()[inv_a.name].payment_status, "Paid", "the fallback healed the row")
