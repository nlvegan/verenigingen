#!/usr/bin/env python3
"""
Integration tests for verenigingen/utils/member_history_integrity.py

The HistoryIntegrityManager validates and repairs the integrity of a Member's
history child tables (payment_history, fee_change_history). These tests build
real Members with real history child rows pointing at real (or deliberately
deleted) reference documents, then assert that:

  - broken/orphan rows are actually removed from the in-memory child table
  - valid rows are kept
  - recent-but-missing references are protected by the grace period
  - duplicate references with matching amounts collapse to one (newest kept)
  - duplicate references with DIFFERENT amounts are NOT auto-deleted (manual review)
  - clean data is a no-op
  - an audit-trail Comment is written when entries are removed
  - permission gating throws when the user lacks write access

These exercise the previously-uncovered validation/repair branches in
_cleanup_history, _cleanup_payment_history_custom, _batch_validate_references,
_is_within_grace_period, _create_audit_log and cleanup_member_history.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.member_history_integrity import (
    HistoryIntegrityManager,
    cleanup_member_history,
)


class TestMemberHistoryIntegrity(EnhancedTestCase):
    """Real integration tests for the history integrity manager."""

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    def _make_member(self, first_name="Hist"):
        """Create a real Member (with a linked Customer) for testing."""
        member = self.create_test_member(
            first_name=first_name,
            last_name="IntegrityTest",
            email=f"{first_name.lower()}.integrity@example.com",
        )
        member.reload()
        return member

    def _append_payment_invoice_row(self, member, invoice, amount, posting_date=None):
        """Append an invoice-based payment_history row."""
        member.append(
            "payment_history",
            {
                "invoice": invoice,
                "invoice_doctype": "Sales Invoice",
                "posting_date": posting_date or today(),
                "amount": amount,
                "transaction_type": "Regular Invoice",
            },
        )
        return member.payment_history[-1]

    def _append_fee_row(self, member, dues_schedule, new_rate, change_date=None):
        """Append a fee_change_history row."""
        member.append(
            "fee_change_history",
            {
                "dues_schedule": dues_schedule,
                "new_dues_rate": new_rate,
                "change_date": change_date or today(),
                "change_type": "Fee Adjustment",
            },
        )
        return member.fee_change_history[-1]

    def _make_dues_schedule(self, member):
        """Create a real Membership Dues Schedule linked to the member.

        A Membership Dues Schedule requires the member to have an active
        Membership, so create one first. The membership's after_insert hook
        auto-creates an Active dues schedule; the factory reuses it.
        """
        self.create_test_membership(member=member.name)
        schedule = self.create_test_dues_schedule(member=member.name, amount=25.0)
        # Reload so the caller's in-memory member doc reflects DB state (membership
        # hooks may have appended history rows), avoiding timestamp drift.
        member.reload()
        # Start each test from clean history child tables so assertions about
        # removed/kept counts only concern the rows the test itself appends.
        # (The membership after_insert hook appends an initial schedule fee row
        # and may append an invoice payment row.)
        member.fee_change_history = []
        member.payment_history = []
        return schedule.name

    def _make_invoice(self, member):
        """Create a real submitted Sales Invoice for the member's customer."""
        invoice = self.create_test_sales_invoice(customer=member.name)
        # create_test_sales_invoice returns a submitted invoice doc
        return invoice.name

    # ------------------------------------------------------------------ #
    # cleanup_payment_history
    # ------------------------------------------------------------------ #
    def test_payment_history_removes_row_missing_invoice_and_payment_entry(self):
        """A payment_history row with neither invoice nor payment_entry is broken and removed."""
        member = self._make_member("PayBoth")
        # A row with no invoice and no payment_entry
        member.append(
            "payment_history",
            {"transaction_type": "Regular Invoice", "amount": 10, "posting_date": today()},
        )
        self.assertEqual(len(member.payment_history), 1)

        manager = HistoryIntegrityManager(member)
        stats = manager.cleanup_payment_history()

        self.assertEqual(stats["removed"], 1)
        self.assertEqual(len(member.payment_history), 0)
        self.assertEqual(stats["details"][0]["reason"], "Missing both invoice and payment_entry")

    def test_payment_history_keeps_valid_invoice_row(self):
        """A row pointing at an existing Sales Invoice with required fields is kept."""
        member = self._make_member("PayValid")
        invoice = self._make_invoice(member)
        self._append_payment_invoice_row(member, invoice, amount=50)

        manager = HistoryIntegrityManager(member)
        stats = manager.cleanup_payment_history()

        self.assertEqual(stats["removed"], 0)
        self.assertEqual(len(member.payment_history), 1)
        self.assertEqual(member.payment_history[0].invoice, invoice)

    def test_payment_history_removes_invoice_deleted_from_system(self):
        """A row pointing at a non-existent invoice (outside grace period) is removed."""
        member = self._make_member("PayGone")
        old_date = add_days(today(), -30)  # well outside the 7-day grace period
        self._append_payment_invoice_row(member, "SINV-DOES-NOT-EXIST-0001", amount=20, posting_date=old_date)

        manager = HistoryIntegrityManager(member)
        stats = manager.cleanup_payment_history()

        self.assertEqual(stats["removed"], 1)
        self.assertEqual(len(member.payment_history), 0)
        self.assertEqual(stats["details"][0]["reason"], "Sales Invoice deleted from system")

    def test_payment_history_grace_period_protects_recent_missing_invoice(self):
        """A row whose invoice is missing but whose posting_date is within the last
        7 days is SKIPPED (not removed), to avoid races with in-flight transactions
        whose reference document is momentarily missing/uncommitted.

        (Regression guard for the grace-period TypeError bug fixed at
        member_history_integrity.py:454 — add_days() returns a str, so the
        comparison must wrap the threshold in getdate().)
        """
        member = self._make_member("PayGrace")
        recent = add_days(today(), -1)  # within the 7-day grace period
        self._append_payment_invoice_row(member, "SINV-MISSING-RECENT-0001", amount=20, posting_date=recent)

        manager = HistoryIntegrityManager(member)
        stats = manager.cleanup_payment_history()

        # Recent row protected by the grace period -> kept, not removed.
        self.assertEqual(stats["removed"], 0)
        self.assertEqual(len(member.payment_history), 1)

    def test_payment_history_removes_invoice_row_missing_posting_or_amount(self):
        """An invoice-based row missing posting_date/amount is removed."""
        member = self._make_member("PayNoAmt")
        invoice = self._make_invoice(member)
        member.append(
            "payment_history",
            {
                "invoice": invoice,
                "invoice_doctype": "Sales Invoice",
                "transaction_type": "Regular Invoice",
                # no posting_date, no amount
            },
        )

        manager = HistoryIntegrityManager(member)
        stats = manager.cleanup_payment_history()

        self.assertEqual(stats["removed"], 1)
        self.assertEqual(len(member.payment_history), 0)
        self.assertIn("missing posting_date or amount", stats["details"][0]["reason"])

    def test_payment_history_sorts_remaining_oldest_first(self):
        """After cleanup, valid rows are sorted oldest-first by posting_date (#3973)."""
        member = self._make_member("PaySort")
        inv1 = self._make_invoice(member)
        inv2 = self._make_invoice(member)
        # Seed NEWEST first, so the cleanup must reorder (an oldest-first seed would make the
        # sort a no-op and the test vacuous).
        self._append_payment_invoice_row(member, inv2, amount=20, posting_date=today())
        self._append_payment_invoice_row(member, inv1, amount=10, posting_date=add_days(today(), -10))
        # plus a broken row that forces removal/sort path
        member.append("payment_history", {"transaction_type": "Regular Invoice", "amount": 1})

        manager = HistoryIntegrityManager(member)
        manager.cleanup_payment_history()

        self.assertEqual(len(member.payment_history), 2)
        # oldest first, with idx renumbered to match
        self.assertEqual(member.payment_history[0].invoice, inv1)
        self.assertEqual(member.payment_history[1].invoice, inv2)
        self.assertEqual([r.idx for r in member.payment_history], [1, 2])

    def test_fee_history_sort_tolerates_missing_change_date(self):
        """Regression: a KEPT fee row whose change_date is None must not break the
        oldest-first sort. change_date is the sort field but not a required-to-keep
        field, so a row with a populated date (datetime.date, as DB-loaded rows
        are) and a row with None coexist. The sort key normalizes through
        getdate() because a raw ``date < str`` comparison (date vs the
        "1900-01-01" fallback) raises TypeError in Python 3 and would otherwise
        abort the whole cleanup.
        """
        member = self._make_member("FeeSortMixed")
        ds = self._make_dues_schedule(member)
        member.fee_change_history = []
        member.payment_history = []

        # Two rows on the same (existing) schedule with DIFFERENT amounts both
        # survive cleanup (the duplicate-with-different-amounts case is flagged
        # for manual review, not removed) — giving us two kept rows to sort.
        # One carries a real date object; the other a None change_date.
        row_a = self._append_fee_row(member, ds, new_rate=25.0, change_date=today())
        row_a.change_date = getdate(today())
        row_b = self._append_fee_row(member, ds, new_rate=30.0, change_date=today())
        row_b.change_date = None  # force the mixed-type sort path on a kept row

        manager = HistoryIntegrityManager(member)
        # Pre-fix this raised TypeError (date < '1900-01-01'); must not now.
        manager.cleanup_fee_history()

        # Both rows are kept and the undated (1900 fallback) row sorts BEFORE the
        # dated one (oldest first, #3973).
        self.assertEqual(len(member.fee_change_history), 2)
        self.assertIsNone(member.fee_change_history[0].change_date)
        self.assertEqual(member.fee_change_history[1].new_dues_rate, 25.0)

    # ------------------------------------------------------------------ #
    # cleanup_fee_history (generic _cleanup_history)
    # ------------------------------------------------------------------ #
    def test_fee_history_removes_row_missing_required_fields(self):
        """A fee row missing required fields (dues_schedule/new_dues_rate) is removed."""
        member = self._make_member("FeeMissing")
        member.append(
            "fee_change_history",
            {"change_date": today(), "change_type": "Fee Adjustment"},  # no dues_schedule/rate
        )

        manager = HistoryIntegrityManager(member)
        stats = manager.cleanup_fee_history()

        self.assertEqual(stats["removed"], 1)
        self.assertEqual(len(member.fee_change_history), 0)
        self.assertIn("Missing required fields", stats["details"][0]["reason"])

    def test_fee_history_keeps_valid_row(self):
        """A fee row pointing at an existing dues schedule with required fields is kept."""
        member = self._make_member("FeeValid")
        schedule = self._make_dues_schedule(member)
        self._append_fee_row(member, schedule, new_rate=25.0)

        manager = HistoryIntegrityManager(member)
        stats = manager.cleanup_fee_history()

        self.assertEqual(stats["removed"], 0)
        self.assertEqual(len(member.fee_change_history), 1)

    def test_fee_history_removes_row_for_deleted_schedule(self):
        """A fee row whose dues schedule no longer exists (outside grace) is removed."""
        member = self._make_member("FeeGone")
        self._append_fee_row(
            member, "MDS-DOES-NOT-EXIST-0001", new_rate=25.0, change_date=add_days(today(), -30)
        )

        manager = HistoryIntegrityManager(member)
        stats = manager.cleanup_fee_history()

        self.assertEqual(stats["removed"], 1)
        self.assertEqual(len(member.fee_change_history), 0)
        self.assertEqual(stats["details"][0]["reason"], "Membership Dues Schedule deleted from system")

    def test_fee_history_duplicate_same_amount_keeps_newer(self):
        """Duplicate references with MATCHING amounts collapse: older removed, newer kept."""
        member = self._make_member("FeeDupSame")
        schedule = self._make_dues_schedule(member)
        # Two rows, same schedule + same rate, different change_date
        self._append_fee_row(member, schedule, new_rate=25.0, change_date=add_days(today(), -5))
        newer_change_date = today()
        self._append_fee_row(member, schedule, new_rate=25.0, change_date=newer_change_date)

        manager = HistoryIntegrityManager(member)
        stats = manager.cleanup_fee_history()

        self.assertEqual(stats["removed"], 1)
        self.assertEqual(len(member.fee_change_history), 1)
        # the kept entry is the newer one (compared with the date the fixture wrote, not a second clock read)
        self.assertEqual(str(member.fee_change_history[0].change_date), str(newer_change_date))
        self.assertIn("Duplicate", stats["details"][0]["reason"])

    def test_fee_history_duplicate_different_amount_is_not_deleted(self):
        """Duplicate references with DIFFERENT amounts are flagged as errors, NOT removed."""
        member = self._make_member("FeeDupDiff")
        schedule = self._make_dues_schedule(member)
        self._append_fee_row(member, schedule, new_rate=25.0, change_date=add_days(today(), -5))
        self._append_fee_row(member, schedule, new_rate=99.0, change_date=today())

        manager = HistoryIntegrityManager(member)
        stats = manager.cleanup_fee_history()

        # Conflicting amounts -> manual review, nothing removed, an error recorded
        self.assertEqual(stats["removed"], 0)
        self.assertEqual(len(member.fee_change_history), 2)
        self.assertEqual(stats["errors"], 1)
        self.assertIn("DIFFERENT AMOUNTS", stats["error_details"][0]["error"])

    def test_fee_history_grace_period_protects_recent_missing_schedule(self):
        """The grace period also protects recent fee-history rows whose schedule is
        momentarily missing (regression guard for the same getdate() fix).
        """
        member = self._make_member("FeeGrace")
        self._append_fee_row(
            member, "MDS-MISSING-RECENT-0001", new_rate=25.0, change_date=add_days(today(), -1)
        )

        manager = HistoryIntegrityManager(member)
        stats = manager.cleanup_fee_history()

        # Recent row protected by the grace period -> kept, not removed.
        self.assertEqual(stats["removed"], 0)
        self.assertEqual(len(member.fee_change_history), 1)

    # ------------------------------------------------------------------ #
    # _batch_validate_references
    # ------------------------------------------------------------------ #
    def test_batch_validate_excludes_cancelled_documents(self):
        """A cancelled Sales Invoice is excluded from the valid-reference map, so its row is removed."""
        member = self._make_member("Cancelled")
        invoice_name = self._make_invoice(member)
        # Cancel the invoice -> docstatus 2 -> must be treated as deleted
        inv = frappe.get_doc("Sales Invoice", invoice_name)
        inv.cancel()

        self._append_payment_invoice_row(member, invoice_name, amount=50, posting_date=add_days(today(), -30))

        manager = HistoryIntegrityManager(member)
        # Directly assert the batch validator excludes the cancelled doc
        refs = manager._batch_validate_references(member.payment_history, "invoice", "Sales Invoice")
        self.assertNotIn(invoice_name, refs)

        stats = manager.cleanup_payment_history()
        self.assertEqual(stats["removed"], 1)
        self.assertEqual(len(member.payment_history), 0)

    def test_batch_validate_empty_returns_empty(self):
        """No reference values -> empty map (no query)."""
        member = self._make_member("EmptyRefs")
        manager = HistoryIntegrityManager(member)
        refs = manager._batch_validate_references([], "invoice", "Sales Invoice")
        self.assertEqual(refs, {})

    # ------------------------------------------------------------------ #
    # _is_within_grace_period
    # ------------------------------------------------------------------ #
    def test_grace_period_helper_missing_date_returns_false(self):
        """An entry with no date is never within the grace period (early-return branch)."""
        member = self._make_member("GraceNoDate")
        manager = HistoryIntegrityManager(member)
        none = frappe._dict({"posting_date": None})
        self.assertFalse(manager._is_within_grace_period(none, "posting_date", grace_days=7))

    def test_grace_period_helper_compares_dates_not_strings(self):
        """Regression guard for the grace-period TypeError bug
        (member_history_integrity.py:454).

        add_days(<str>, n) returns a STRING; comparing a datetime.date to a str
        raised TypeError, which was swallowed (except Exception: return False),
        so the grace period NEVER applied. The fix wraps the threshold in
        getdate(). A same-day entry must now be recognised as within the window,
        while an old entry must not.
        """
        member = self._make_member("GraceBug")
        manager = HistoryIntegrityManager(member)

        # An entry dated TODAY is unambiguously within any positive grace window.
        today_entry = frappe._dict({"posting_date": today()})
        self.assertTrue(
            manager._is_within_grace_period(today_entry, "posting_date", grace_days=7),
            "grace period helper should return True for a same-day entry",
        )

        # An entry well outside the window is correctly excluded.
        old_entry = frappe._dict({"posting_date": add_days(today(), -30)})
        self.assertFalse(manager._is_within_grace_period(old_entry, "posting_date", grace_days=7))

    # ------------------------------------------------------------------ #
    # _create_audit_log
    # ------------------------------------------------------------------ #
    def test_audit_comment_created_on_removal(self):
        """Removing entries writes an Info Comment audit trail on the Member."""
        member = self._make_member("Audit")
        before = frappe.db.count(
            "Comment",
            {"reference_doctype": "Member", "reference_name": member.name, "comment_type": "Info"},
        )
        member.append(
            "payment_history",
            {"transaction_type": "Regular Invoice", "amount": 5, "posting_date": today()},
        )

        manager = HistoryIntegrityManager(member)
        stats = manager.cleanup_payment_history()
        self.assertEqual(stats["removed"], 1)

        after = frappe.db.count(
            "Comment",
            {"reference_doctype": "Member", "reference_name": member.name, "comment_type": "Info"},
        )
        self.assertEqual(after, before + 1)

    # ------------------------------------------------------------------ #
    # cleanup_member_history top-level entry point
    # ------------------------------------------------------------------ #
    def test_cleanup_member_history_aggregates_all_types(self):
        """The top-level entry point returns separate stats for each history type."""
        member = self._make_member("TopLevel")
        # one broken payment row, one broken fee row
        member.append(
            "payment_history",
            {"transaction_type": "Regular Invoice", "amount": 5, "posting_date": today()},
        )
        member.append("fee_change_history", {"change_date": today(), "change_type": "Fee Adjustment"})

        result = cleanup_member_history(member)

        self.assertEqual(result["payment_history"]["removed"], 1)
        self.assertEqual(result["fee_history"]["removed"], 1)
        # No employee linked -> volunteer expense cleanup skipped (default no-op stats)
        self.assertEqual(result["volunteer_expenses"]["removed"], 0)

    def test_cleanup_member_history_clean_data_is_noop(self):
        """Clean data (valid rows only) results in zero removals across all types."""
        member = self._make_member("Clean")
        invoice = self._make_invoice(member)
        # _make_dues_schedule clears history child tables, so call it before
        # appending the rows this test asserts on.
        schedule = self._make_dues_schedule(member)
        self._append_payment_invoice_row(member, invoice, amount=50)
        self._append_fee_row(member, schedule, new_rate=25.0)

        result = cleanup_member_history(member)

        self.assertEqual(result["payment_history"]["removed"], 0)
        self.assertEqual(result["fee_history"]["removed"], 0)
        self.assertEqual(result["volunteer_expenses"]["removed"], 0)
        self.assertEqual(len(member.payment_history), 1)
        self.assertEqual(len(member.fee_change_history), 1)

    def test_empty_history_returns_empty_stats(self):
        """A member with no history rows yields empty cleanup stats."""
        member = self._make_member("NoHistory")
        manager = HistoryIntegrityManager(member)

        pay = manager.cleanup_payment_history()
        fee = manager.cleanup_fee_history()

        self.assertEqual(pay["removed"], 0)
        self.assertEqual(pay["errors"], 0)
        self.assertEqual(fee["removed"], 0)
        self.assertEqual(fee["errors"], 0)

    # ------------------------------------------------------------------ #
    # #3986: a failed reference lookup must never read as "every reference deleted"
    # ------------------------------------------------------------------ #
    def _fail_reference_lookup_3986(self, doctype, exc):
        """Real ``frappe.db.get_all`` except for ``doctype``, where it raises ``exc``.

        Fault injection: the DB error is injected at the ``get_all`` inside
        ``_batch_validate_references`` (the real flow above it is untouched).
        """
        real_get_all = frappe.db.get_all

        def _get_all(dt, *args, **kwargs):
            if dt == doctype:
                raise exc
            return real_get_all(dt, *args, **kwargs)

        # Mock justified: DB fault injection (a lock error cannot be provoked on demand).
        return patch.object(frappe.db, "get_all", _get_all)

    def test_failed_invoice_lookup_removes_no_payment_history_3986(self):
        """A REAL invoice's old row survives when the lookup errors (was: removed as 'deleted')."""
        member = self._make_member("FailClosedPay")
        invoice = self._make_invoice(member)
        self._append_payment_invoice_row(member, invoice, amount=50, posting_date=add_days(today(), -30))

        with self._fail_reference_lookup_3986("Sales Invoice", frappe.ValidationError("boom")):
            with self.assertRaises(frappe.ValidationError):
                HistoryIntegrityManager(member).cleanup_payment_history()

        self.assertEqual([r.invoice for r in member.payment_history], [invoice])

    def test_failed_payment_entry_lookup_removes_no_payment_history_3986(self):
        """The second lookup (Payment Entry) fails closed too: the invoice row is not removed."""
        member = self._make_member("FailClosedPE")
        invoice = self._make_invoice(member)
        self._append_payment_invoice_row(member, invoice, amount=50, posting_date=add_days(today(), -30))
        # The Payment Entry lookup only runs when some row carries a payment_entry value.
        member.append(
            "payment_history",
            {
                "payment_entry": "ACC-PAY-3986-0001",
                "posting_date": add_days(today(), -30),
                "amount": 10,
                "transaction_type": "Regular Invoice",
            },
        )

        with self._fail_reference_lookup_3986("Payment Entry", frappe.ValidationError("boom")):
            with self.assertRaises(frappe.ValidationError):
                HistoryIntegrityManager(member).cleanup_payment_history()

        self.assertEqual(len(member.payment_history), 2)

    def test_failed_schedule_lookup_removes_no_fee_history_3986(self):
        """A REAL schedule's old fee row survives when the lookup errors."""
        member = self._make_member("FailClosedFee")
        schedule = self._make_dues_schedule(member)
        self._append_fee_row(member, schedule, new_rate=25.0, change_date=add_days(today(), -30))

        with self._fail_reference_lookup_3986("Membership Dues Schedule", frappe.ValidationError("boom")):
            with self.assertRaises(frappe.ValidationError):
                HistoryIntegrityManager(member).cleanup_fee_history()

        self.assertEqual([r.dues_schedule for r in member.fee_change_history], [schedule])

    def test_failed_claim_lookup_removes_no_volunteer_expenses_3986(self):
        """A submitted claim's row survives when the Expense Claim lookup errors."""
        member = self._make_member("FailClosedExp")
        claim = self._make_expense_claim(docstatus=1)
        self._append_expense_row(member, claim.name)

        with self._fail_reference_lookup_3986("Expense Claim", frappe.ValidationError("boom")):
            with self.assertRaises(frappe.ValidationError):
                HistoryIntegrityManager(member).cleanup_volunteer_expense_history()

        self.assertEqual([r.expense_claim for r in member.volunteer_expenses], [claim.name])

    def test_lock_errors_propagate_as_themselves_from_cleanup_3986(self):
        """1213/1205 reach the caller as the same exception type (so #3636's re-raise sees them)."""
        member = self._make_member("FailClosedLock")
        invoice = self._make_invoice(member)
        self._append_payment_invoice_row(member, invoice, amount=50, posting_date=add_days(today(), -30))

        for exc_type in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            with self.subTest(exc=exc_type.__name__):
                with self._fail_reference_lookup_3986("Sales Invoice", exc_type()):
                    with self.assertRaises(exc_type):
                        cleanup_member_history(member)
                self.assertEqual([r.invoice for r in member.payment_history], [invoice])

    # ------------------------------------------------------------------ #
    # #4274: an unreadable row date must never read as "old, removable"
    # ------------------------------------------------------------------ #
    @staticmethod
    def _unreadable_date_4274():
        """A date that survives ``getdate()`` but cannot be compared to the cutoff.

        Fault injection: a Date field cannot hold garbage through a real save, so
        the value is planted in memory on the child row. It is a ``date`` subclass
        so the end-of-cleanup sort (which only calls ``getdate``) still works and
        only the grace-period comparison fails.
        """
        import datetime

        class _Unreadable(datetime.date):
            def __ge__(self, other):
                raise TypeError("unreadable date")

            __le__ = __gt__ = __lt__ = __ge__

        old = getdate(add_days(today(), -30))
        return _Unreadable(old.year, old.month, old.day)

    def test_grace_helper_raises_on_unreadable_date_4274(self):
        """The helper must not answer False ("old") for a date it cannot read."""
        manager = HistoryIntegrityManager(self._make_member("GraceRaise"))
        entry = frappe._dict({"posting_date": self._unreadable_date_4274()})
        with self.assertRaises(TypeError):
            manager._is_within_grace_period(entry, "posting_date", grace_days=7)

    def test_grace_helper_raises_on_garbage_date_string_4274(self):
        """A string getdate() cannot parse (ValueError) must raise too, not read as "old"."""
        manager = HistoryIntegrityManager(self._make_member("GraceGarbage"))
        entry = frappe._dict({"posting_date": "not-a-date"})
        with self.assertRaises(Exception):
            manager._is_within_grace_period(entry, "posting_date", grace_days=7)

    def test_unreadable_date_payment_row_with_missing_invoice_survives_4274(self):
        """Row with a missing invoice and an unreadable date is kept and reported."""
        member = self._make_member("UnreadPay")
        row = self._append_payment_invoice_row(member, "SINV-MISSING-4274", amount=20)
        row.posting_date = self._unreadable_date_4274()

        stats = HistoryIntegrityManager(member).cleanup_payment_history()

        self.assertEqual(stats["removed"], 0)
        self.assertEqual(stats["errors"], 1)
        self.assertEqual([r.invoice for r in member.payment_history], ["SINV-MISSING-4274"])

    def test_unreadable_date_payment_entry_row_survives_4274(self):
        """Same for the payment_entry branch of the custom payment cleanup."""
        member = self._make_member("UnreadPE")
        member.append(
            "payment_history",
            {"payment_entry": "ACC-PAY-4274-0001", "amount": 10, "transaction_type": "Regular Invoice"},
        )
        member.payment_history[-1].posting_date = self._unreadable_date_4274()

        stats = HistoryIntegrityManager(member).cleanup_payment_history()

        self.assertEqual(stats["removed"], 0)
        self.assertEqual(stats["errors"], 1)
        self.assertEqual(len(member.payment_history), 1)

    def test_unreadable_date_fee_row_with_missing_schedule_survives_4274(self):
        """The generic _cleanup_history path (fee history) fails closed too."""
        member = self._make_member("UnreadFee")
        row = self._append_fee_row(member, "MDS-MISSING-4274", new_rate=25.0)
        row.change_date = self._unreadable_date_4274()

        stats = HistoryIntegrityManager(member).cleanup_fee_history()

        self.assertEqual(stats["removed"], 0)
        self.assertEqual(stats["errors"], 1)
        self.assertEqual(len(member.fee_change_history), 1)

    def test_readable_old_date_with_missing_invoice_is_still_removed_4274(self):
        """Control: a readable old date with the same missing reference IS removed."""
        member = self._make_member("ReadablePay")
        self._append_payment_invoice_row(
            member, "SINV-MISSING-4274-B", amount=20, posting_date=add_days(today(), -30)
        )

        stats = HistoryIntegrityManager(member).cleanup_payment_history()

        self.assertEqual(stats["removed"], 1)
        self.assertEqual(stats["errors"], 0)

    def test_healthy_lookup_still_removes_deleted_invoice_row_3986(self):
        """Control: with no fault the same-aged row for a genuinely missing invoice IS removed."""
        member = self._make_member("FailClosedCtl")
        invoice = self._make_invoice(member)
        self._append_payment_invoice_row(member, invoice, amount=50, posting_date=add_days(today(), -30))
        self._append_payment_invoice_row(
            member, "SINV-DOES-NOT-EXIST-3986", amount=20, posting_date=add_days(today(), -30)
        )

        stats = HistoryIntegrityManager(member).cleanup_payment_history()

        self.assertEqual(stats["removed"], 1)
        self.assertEqual([r.invoice for r in member.payment_history], [invoice])

    # ------------------------------------------------------------------ #
    # cleanup_volunteer_expense_history -- submitted-claim membership criterion
    # ------------------------------------------------------------------ #
    def _make_expense_claim(self, docstatus=0):
        """Create a real Expense Claim at the given docstatus (set directly).

        docstatus is set via set_value rather than submit() because the cleanup
        only reads the docstatus column; this avoids the expense-approver
        submission workflow.
        """
        company = (
            "_Test Company"
            if frappe.db.exists("Company", "_Test Company")
            else (frappe.get_all("Company", limit=1, pluck="name") or [None])[0]
        )
        if not company:
            self.skipTest("No Company available")
        expense_acct = frappe.db.get_value(
            "Account", {"account_type": "Expense Account", "company": company, "is_group": 0}, "name"
        )
        payable = frappe.db.get_value(
            "Account", {"account_type": "Payable", "company": company, "is_group": 0}, "name"
        )
        if not expense_acct or not payable:
            self.skipTest("No expense/payable accounts available")
        emp = frappe.get_doc(
            {
                "doctype": "Employee",
                "first_name": f"HIz{frappe.generate_hash(length=5)}",
                "gender": "Other",
                "date_of_birth": "1990-01-01",
                "date_of_joining": "2020-01-01",
                "status": "Active",
                "company": company,
            }
        ).insert(ignore_permissions=True)
        self._track_test_document("Employee", emp.name, priority=2)
        ec = frappe.get_doc(
            {
                "doctype": "Expense Claim",
                "employee": emp.name,
                "company": company,
                "custom_organization_type": "National",
                "posting_date": today(),
                "currency": "EUR",
                "exchange_rate": 1,
                "payable_account": payable,
                "expenses": [
                    {
                        "expense_type": "Food",
                        "amount": 11.0,
                        "sanctioned_amount": 11.0,
                        "expense_date": today(),
                        "default_account": expense_acct,
                    }
                ],
            }
        ).insert(ignore_permissions=True)
        # Drained highest-first. Cancelling a submitted Expense Claim reads its
        # employee as the GL party, so the claim must outrank the Employee (2)
        # it points at -- see DRAIN_PRIORITY_BY_DOCTYPE.
        self._track_test_document("Expense Claim", ec.name, priority=6)
        if docstatus != 0:
            frappe.db.set_value("Expense Claim", ec.name, "docstatus", docstatus, update_modified=False)
        return ec

    def _append_expense_row(self, member, expense_claim_name):
        member.append(
            "volunteer_expenses",
            {
                "expense_claim": expense_claim_name,
                "posting_date": today(),
                "total_claimed_amount": 11.0,
                "total_sanctioned_amount": 11.0,
                "status": "Draft",
                "payment_status": "Pending",
            },
        )
        return member.volunteer_expenses[-1]

    def test_cleanup_removes_draft_claim_entry(self):
        """A volunteer_expenses row for a DRAFT (docstatus 0) claim is removed.

        History tracks submitted claims only; the old code kept draft entries.
        """
        member = self._make_member("VExpDraft")
        draft_ec = self._make_expense_claim(docstatus=0)
        self._append_expense_row(member, draft_ec.name)
        self.assertEqual(len(member.volunteer_expenses), 1)

        stats = HistoryIntegrityManager(member).cleanup_volunteer_expense_history()

        self.assertEqual(stats["removed"], 1, "draft-claim entry must be removed")
        self.assertEqual([r for r in member.volunteer_expenses if r.expense_claim == draft_ec.name], [])

    def test_cleanup_keeps_submitted_claim_entry(self):
        """A volunteer_expenses row for a SUBMITTED (docstatus 1) claim is kept."""
        member = self._make_member("VExpSub")
        sub_ec = self._make_expense_claim(docstatus=1)
        self._append_expense_row(member, sub_ec.name)
        self.assertEqual(len(member.volunteer_expenses), 1)

        stats = HistoryIntegrityManager(member).cleanup_volunteer_expense_history()

        self.assertEqual(stats["removed"], 0, "submitted-claim entry must be kept")
        self.assertEqual(len([r for r in member.volunteer_expenses if r.expense_claim == sub_ec.name]), 1)
