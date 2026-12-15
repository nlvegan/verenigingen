"""A refund or chargeback whose webhook delivery was lost must still get booked (#2140).

Discovery ran only inside a payment-webhook delivery. ``sweep_missed_reversals``
lists the account's reversals at Mollie and books what is not booked yet through
the same discovery and the same reversal keys.

Only the Mollie HTTP client is stubbed (``MollieClient._get_mollie_client``); the
discovery, the booking and the ledger are real. The forward payment is a real
dues Sales Invoice + Payment Entry, so the booking is a real reversing Journal
Entry and the assertions read GL-backed ``outstanding_amount``.

Run:
    bench --site test_site_2 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_mollie_reversal_rediscovery_sweep_2140
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import frappe
from frappe.utils import getdate
from rq.timeouts import JobTimeoutException

from verenigingen.tests.payment.test_mollie_dues_reversal_booking import _DuesReversalFixture
from verenigingen.tests.support.mollie_settings import pin_mollie_test_mode
from verenigingen.verenigingen_payments.mollie.services import reversal_rediscovery_sweep
from verenigingen.verenigingen_payments.mollie.services.reversal_rediscovery_sweep import (
    sweep_missed_reversals,
)
from verenigingen.verenigingen_payments.mollie.services.webhook_wrapper_service_unified import (
    UnifiedWebhookWrapperService,
)


class _Page(list):
    """A one-page stand-in for the SDK's PaginationList."""

    def has_next(self):
        return False


class _FakeMollie:
    """The Mollie HTTP boundary: account-level lists plus per-payment lists."""

    def __init__(self, refunds=(), chargebacks=()):
        self._refunds = list(refunds)
        self._chargebacks = list(chargebacks)
        outer = self

        class _Resource:
            def __init__(self, items):
                self._items = items

            def list(self, **_):
                return _Page(self._items)

        class _Payments:
            def get(self, payment_id):
                class _Payment:
                    def __init__(self):
                        mine = lambda items: [i for i in items if i["paymentId"] == payment_id]  # noqa: E731
                        self.refunds = type(
                            "R", (), {"list": lambda s, **_: {"_embedded": {"refunds": mine(outer._refunds)}}}
                        )()
                        self.chargebacks = type("C", (), {"list": lambda s, **_: mine(outer._chargebacks)})()

                return _Payment()

        self.refunds = _Resource(self._refunds)
        self.chargebacks = _Resource(self._chargebacks)
        self.payments = _Payments()


def _iso_days_ago(days_ago=0):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


class TestReversalRediscoverySweep(_DuesReversalFixture):
    def setUp(self):
        super().setUp()
        # The sweep builds a MollieClient (only its SDK getter is patched), which refuses at test_mode=0
        # (no live key); pin it rather than rely on an earlier module leaving 1 (#4107).
        pin_mollie_test_mode(self, 1)

    def _refund(self, status="refunded", amount=20.0, payment_id=None, days_ago=0):
        return {
            "id": f"re_{frappe.generate_hash(length=8)}",
            "paymentId": payment_id or self.payment_id,
            "status": status,
            "amount": {"value": f"{amount:.2f}", "currency": "EUR"},
            "createdAt": _iso_days_ago(days_ago),
        }

    def _chargeback(self, amount=20.0, days_ago=0, reversed_at=None):
        return {
            "id": f"chb_{frappe.generate_hash(length=8)}",
            "paymentId": self.payment_id,
            "amount": {"value": f"{amount:.2f}", "currency": "EUR"},
            "createdAt": _iso_days_ago(days_ago),
            "reversedAt": reversed_at,
            "reason": {"code": "AC01", "description": "test"},
        }

    def _sweep(self, refunds=(), chargebacks=()):
        fake = _FakeMollie(refunds, chargebacks)
        with patch(
            "verenigingen.verenigingen_payments.mollie.core.client.MollieClient._get_mollie_client",
            return_value=fake,
        ):
            return sweep_missed_reversals()

    def test_a_refund_the_webhook_missed_is_booked(self):
        refund = self._refund()
        summary = self._sweep([refund])
        self.assertEqual(summary["errors"], [], summary)
        self.assertEqual(summary["reversals_booked"], 1)
        self.assertEqual(len(self._journal_entries_for(refund["id"])), 1)
        self.assertEqual(self._outstanding(), 20.0)

    def test_a_stranded_reversal_draft_is_finished_by_the_sweep(self):
        """#2535: the sweep's pre-filter asks find_booked_reversal with the Mollie reversal's amount.

        Probe shortcut, stated: the draft is stranded by refusing before_submit once.
        """
        from erpnext.accounts.doctype.journal_entry.journal_entry import JournalEntry

        refund = self._refund(amount=20.0)
        self.expectErrorLog(
            "Secure Operation Failed", "Mollie Journal Entry", "financial_entry_error", "Mollie Reversal Booking Failed"
        )
        with patch.object(JournalEntry, "before_submit", side_effect=frappe.ValidationError("refused")):
            self._reverse(20.0, reversal_id=refund["id"])
        drafts = frappe.get_all(
            "Journal Entry", filters={"cheque_no": f"{self.payment_id}_refund_{refund['id']}", "docstatus": 0}, pluck="name"
        )
        self.assertEqual(len(drafts), 1, "precondition: one stranded draft")

        summary = self._sweep([refund])

        self.assertEqual(summary["errors"], [], summary)
        self.assertEqual(frappe.db.get_value("Journal Entry", drafts[0], "docstatus"), 1)
        self.assertEqual(self._outstanding(), 20.0)

    def test_running_it_twice_books_once(self):
        refund = self._refund()
        self._sweep([refund])
        second = self._sweep([refund])
        self.assertEqual(second["reversals_booked"], 0)
        self.assertEqual(second["payments_checked"], 0, "an already booked refund must not be re-checked")
        self.assertEqual(len(self._journal_entries_for(refund["id"])), 1)
        self.assertEqual(self._outstanding(), 20.0, "the invoice was restored twice")

    def test_a_refund_the_webhook_already_booked_is_not_booked_again(self):
        refund = self._refund()
        _, booked = self._reverse(20.0, reversal_id=refund["id"])
        self.assertEqual(booked.get("status"), "success", booked)

        summary = self._sweep([refund])
        self.assertEqual(summary["reversals_booked"], 0)
        self.assertEqual(len(self._journal_entries_for(refund["id"])), 1)
        self.assertEqual(self._outstanding(), 20.0)

    def test_a_refund_not_yet_paid_out_is_skipped(self):
        """#1806: queued/pending/processing/failed/canceled books nothing."""
        statuses = ("queued", "pending", "processing", "failed", "canceled")
        refunds = [self._refund(status=s, amount=5.0) for s in statuses]
        summary = self._sweep(refunds)
        self.assertEqual(summary["reversals_booked"], 0, summary)
        # With the manager's own filter alone this would still book nothing; the
        # sweep's pre-filter is what keeps the payment from being checked at all.
        self.assertEqual(summary["payments_checked"], 0, "a non-paid refund must not make a candidate")
        for refund in refunds:
            self.assertEqual(self._journal_entries_for(refund["id"]), [], refund["status"])
        self.assertEqual(self._outstanding(), 0.0)

    def test_only_the_paid_out_refund_of_a_mixed_payment_is_booked(self):
        paid, queued = self._refund(amount=20.0), self._refund(status="queued", amount=10.0)
        summary = self._sweep([queued, paid])
        self.assertEqual(summary["reversals_booked"], 1, summary)
        self.assertEqual(len(self._journal_entries_for(paid["id"])), 1)
        self.assertEqual(self._journal_entries_for(queued["id"]), [])
        self.assertEqual(self._outstanding(), 20.0)

    def test_a_refund_of_a_payment_we_never_booked_is_left_alone(self):
        stranger = self._refund(payment_id="tr_unknown_2140")
        summary = self._sweep([stranger])
        self.assertEqual(summary["payments_not_ours"], 1)
        self.assertEqual(summary["reversals_booked"], 0)
        self.assertEqual(summary["errors"], [], "a foreign payment is not an error")

    def test_a_chargeback_the_webhook_missed_is_booked_once(self):
        chargeback = self._chargeback()
        summary = self._sweep(chargebacks=[chargeback])
        self.assertEqual(summary["errors"], [], summary)
        self.assertEqual(summary["reversals_booked"], 1)
        self.assertEqual(len(self._journal_entries_for(chargeback["id"], "chargeback")), 1)
        self.assertEqual(self._outstanding(), 20.0)

        self._sweep(chargebacks=[chargeback])
        self.assertEqual(len(self._journal_entries_for(chargeback["id"], "chargeback")), 1)
        self.assertEqual(self._outstanding(), 20.0)

    # ---- #2140 review round 2 ----------------------------------------------

    def _second_payment(self):
        """A second, independent booked dues payment. Returns (payment_id, invoice, restore())."""
        first = (self.payment_id, self.invoice)
        self.invoice = self._make_invoice(self.INVOICE_AMOUNT)
        self.payment_id = f"tr_dues_{frappe.generate_hash(length=8)}"
        self._make_forward_payment_entry()
        second = (self.payment_id, self.invoice)
        self.payment_id, self.invoice = first
        return second

    def _outstanding_of(self, invoice):
        return frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount")

    def test_a_refund_older_than_the_lookback_is_not_booked(self):
        """It may already be settled by hand; booking it would restore the invoice twice."""
        old = self._refund(days_ago=reversal_rediscovery_sweep._LOOKBACK_DAYS + 1)
        summary = self._sweep([old])
        self.assertEqual(summary["reversals_booked"], 0, summary)
        self.assertEqual(summary["payments_checked"], 0)
        self.assertEqual(self._journal_entries_for(old["id"]), [])
        self.assertEqual(self._outstanding(), 0.0)

    def test_a_refund_inside_the_lookback_but_behind_an_old_one_is_still_found(self):
        """Control for the stop-at-first-old rule: the list is newest-first, so it only
        stops AFTER the recent items. A recent one listed first must still book."""
        recent = self._refund(days_ago=reversal_rediscovery_sweep._LOOKBACK_DAYS - 1)
        old = self._refund(days_ago=reversal_rediscovery_sweep._LOOKBACK_DAYS + 1)
        summary = self._sweep([recent, old])
        self.assertEqual(summary["reversals_booked"], 1, summary)
        self.assertEqual(len(self._journal_entries_for(recent["id"])), 1)
        self.assertEqual(self._journal_entries_for(old["id"]), [])

    def test_the_cap_is_honoured_and_the_rest_drain_on_the_next_run(self):
        second_payment, second_invoice = self._second_payment()
        refunds = [self._refund(), self._refund(payment_id=second_payment)]
        with patch.object(reversal_rediscovery_sweep, "_MAX_PAYMENTS_PER_RUN", 1):
            first = self._sweep(refunds)
            self.assertEqual(first["payments_checked"], 1, first)
            self.assertEqual(first["reversals_booked"], 1, first)
            second = self._sweep(refunds)
        self.assertEqual(second["reversals_booked"], 1, second)
        self.assertEqual(self._outstanding(), 20.0)
        self.assertEqual(flt_(self._outstanding_of(second_invoice)), 20.0)
        for refund in refunds:
            key_jes = frappe.get_all(
                "Journal Entry",
                filters={"cheque_no": f"{refund['paymentId']}_refund_{refund['id']}", "docstatus": ["!=", 2]},
            )
            self.assertEqual(len(key_jes), 1, refund)

    def test_a_job_timeout_ends_the_sweep_instead_of_being_recorded(self):
        refund = self._refund()
        with patch.object(
            UnifiedWebhookWrapperService, "book_pending_reversals", side_effect=JobTimeoutException()
        ):
            with self.assertRaises(JobTimeoutException):
                self._sweep([refund])

    def test_a_job_timeout_while_listing_at_mollie_ends_the_sweep(self):
        """The listing is one of the long Mollie HTTP calls; its handler must re-raise a timeout."""
        fake = _FakeMollie([self._refund()])

        def timing_out_list(**_):
            raise JobTimeoutException()

        fake.refunds.list = timing_out_list
        with patch(
            "verenigingen.verenigingen_payments.mollie.core.client.MollieClient._get_mollie_client",
            return_value=fake,
        ):
            with self.assertRaises(JobTimeoutException):
                sweep_missed_reversals()

    def test_a_payment_mollie_404s_is_an_error_entry_not_a_silent_skip(self):
        """#1805: the webhook acks a 404, but the safety net must still record it booked nothing.

        The ids come from Mollie's own listing, so a 404 on ``payments.get`` for one is serious.
        """
        from mollie.api.error import NotFoundError

        refund = self._refund()
        fake = _FakeMollie([refund])

        def not_found(payment_id):
            raise NotFoundError({"status": 404, "title": "Not Found", "detail": "x"})

        fake.payments.get = not_found
        self.expectErrorLog("Mollie reversal rediscovery sweep: problem(s)")
        with patch(
            "verenigingen.verenigingen_payments.mollie.core.client.MollieClient._get_mollie_client",
            return_value=fake,
        ):
            summary = sweep_missed_reversals()

        self.assertEqual(summary["reversals_booked"], 0, summary)
        self.assertEqual([e["payment_id"] for e in summary["errors"]], [self.payment_id], summary)
        self.assertIn("404", summary["errors"][0]["error"])
        self.assertEqual(self._journal_entries_for(refund["id"]), [])

    # -- #4224: a refund/chargeback refused for its amount is COUNTED in the error summary the
    # staff alert (the "problem(s)" Error Log row) is built from; no retry, nothing booked.
    def _alert_rows_naming(self, started, reversal_id):
        return frappe.get_all(
            "Error Log",
            filters={
                "method": "Mollie reversal rediscovery sweep: problem(s)",
                "creation": [">=", started],
                "error": ["like", f"%{reversal_id}%"],
            },
            pluck="name",
        )

    def test_a_refund_without_an_amount_is_counted_in_the_alert_not_booked(self):
        self.expectErrorLog("Mollie refund refused", "Mollie reversal rediscovery sweep")
        started = frappe.utils.now_datetime()
        refused = self._refund()
        del refused["amount"]
        control = self._refund()
        summary = self._sweep([refused, control])
        mine = [e for e in summary["errors"] if e.get("reversal_id") == refused["id"]]
        self.assertEqual(len(mine), 1, summary)
        self.assertEqual(mine[0]["payment_id"], self.payment_id)
        self.assertEqual(self._journal_entries_for(refused["id"]), [])
        self.assertEqual(summary["reversals_booked"], 1, "the valid sibling is still booked")
        self.assertEqual(len(self._alert_rows_naming(started, refused["id"])), 1)

    def test_a_chargeback_without_an_amount_is_counted_in_the_alert_not_booked(self):
        self.expectErrorLog("Mollie chargeback refused", "Mollie reversal rediscovery sweep")
        started = frappe.utils.now_datetime()
        refused = self._chargeback()
        del refused["amount"]
        summary = self._sweep(chargebacks=[refused])
        mine = [e for e in summary["errors"] if e.get("reversal_id") == refused["id"]]
        self.assertEqual(len(mine), 1, summary)
        self.assertEqual(mine[0]["payment_id"], self.payment_id)
        self.assertEqual(summary["reversals_booked"], 0, summary)
        self.assertEqual(len(self._alert_rows_naming(started, refused["id"])), 1)

    def test_a_payment_that_fails_midway_leaves_nothing_and_the_next_one_books(self):
        """The stub writes an uncommitted row for the first payment and then raises."""
        second_payment, second_invoice = self._second_payment()
        bad, good = self._refund(), self._refund(payment_id=second_payment)
        real = UnifiedWebhookWrapperService.book_pending_reversals
        marker = f"sweep-2140-{frappe.generate_hash(length=8)}"

        def write_then_fail(wrapper, payment_id, state):
            if payment_id == self.payment_id:
                frappe.get_doc({"doctype": "Note", "title": marker, "content": "partial"}).insert()
                raise RuntimeError("boom midway")
            return real(wrapper, payment_id, state)

        with patch.object(UnifiedWebhookWrapperService, "book_pending_reversals", write_then_fail):
            self.expectErrorLog("Mollie reversal rediscovery sweep: problem(s)")
            summary = self._sweep([bad, good])

        self.assertEqual(len(summary["errors"]), 1, summary)
        self.assertEqual(summary["errors"][0]["payment_id"], self.payment_id)
        self.assertFalse(frappe.db.exists("Note", {"title": marker}), "the failed payment's partial row survived")
        self.assertEqual(summary["reversals_booked"], 1, summary)
        self.assertEqual(flt_(self._outstanding_of(second_invoice)), 20.0)
        self.assertEqual(self._outstanding(), 0.0)

    # ---- #3422: a booked chargeback Mollie later reports as reversed ---------

    def _counters_3422(self, chargeback):
        key = f"{chargeback['paymentId']}_chargeback_{chargeback['id']}_reversed"
        return frappe.get_all("Journal Entry", filters={"cheque_no": key, "docstatus": 1}, pluck="name")

    def test_a_booked_chargeback_later_reversed_is_countered_by_the_sweep_once(self):
        chargeback = self._chargeback()
        first = self._sweep(chargebacks=[chargeback])
        self.assertEqual(first["reversals_booked"], 1, first)
        self.assertEqual(self._outstanding(), 20.0, "precondition: the chargeback re-opened the invoice")
        reversed_cb = {**chargeback, "reversedAt": _iso_days_ago()}

        summary = self._sweep(chargebacks=[reversed_cb])

        self.assertEqual(summary["errors"], [], summary)
        self.assertEqual(summary["reversals_booked"], 1, summary)
        self.assertEqual(len(self._counters_3422(chargeback)), 1)
        self.assertEqual(self._outstanding(), 0.0, "the counter-entry must close the invoice again")
        self.assertEqual(len(self._journal_entries_for(chargeback["id"], "chargeback")), 1, "no second forward")

        again = self._sweep(chargebacks=[reversed_cb])
        self.assertEqual(again["payments_checked"], 0, "an already countered chargeback must not be re-checked")
        self.assertEqual(len(self._counters_3422(chargeback)), 1)
        self.assertEqual(self._outstanding(), 0.0)

    def test_a_booked_chargeback_not_reversed_is_not_rechecked(self):
        """Control: only a REVERSED booked chargeback is selected again (an always-select mutant is red)."""
        chargeback = self._chargeback()
        first = self._sweep(chargebacks=[chargeback])
        self.assertEqual(first["reversals_booked"], 1, first)

        again = self._sweep(chargebacks=[chargeback])

        self.assertEqual(again["payments_checked"], 0, again)
        self.assertEqual(again["reversals_booked"], 0, again)
        self.assertEqual(self._counters_3422(chargeback), [])

    def test_a_reversed_chargeback_that_was_never_booked_is_not_countered(self):
        """Control: a real reversed row with no forward booking has nothing to counter."""
        reversed_cb = self._chargeback(reversed_at=_iso_days_ago())
        summary = self._sweep(chargebacks=[reversed_cb])
        self.assertEqual(summary["errors"], [], summary)
        self.assertEqual(summary["reversals_booked"], 0, summary)
        self.assertEqual(self._counters_3422(reversed_cb), [])
        self.assertEqual(self._journal_entries_for(reversed_cb["id"], "chargeback"), [])
        self.assertEqual(self._outstanding(), 0.0)

    def test_a_counter_outside_the_lookback_is_not_booked_when_the_payment_is_selected_anyway(self):
        """The lookback keeps hand-settled old reversals from being re-booked.

        The old chargeback's reversedAt is also outside the lookback, so it is left alone
        under either a createdAt or a reversedAt lookback (#3468).

        An old booked-then-reversed chargeback (A, booked by the webhook path) shares a payment
        with a recent unbooked refund (R): the payment is selected for R, and A must be left alone.
        """
        old = self._chargeback(amount=5.0, days_ago=reversal_rediscovery_sweep._LOOKBACK_DAYS + 3)
        _, booked = self._reverse(5.0, "chargeback", reversal_id=old["id"])
        self.assertEqual(booked.get("status"), "success", booked)
        old_reversed = {**old, "reversedAt": _iso_days_ago(reversal_rediscovery_sweep._LOOKBACK_DAYS + 2)}
        refund = self._refund(amount=5.0)

        summary = self._sweep([refund], [old_reversed])

        self.assertEqual(summary["errors"], [], summary)
        self.assertEqual(summary["reversals_booked"], 1, summary)
        self.assertEqual(len(self._journal_entries_for(refund["id"])), 1, "control: the selected refund books")
        self.assertEqual(self._counters_3422(old), [], "an old chargeback's counter was booked past the lookback")

    # ---- #3468: the lookback for a reversed chargeback is on reversedAt ----

    def _booked_old_chargeback_3468(self, created_days_ago, amount=20.0):
        """A chargeback created long ago and booked by the webhook path (the real forward booking)."""
        chargeback = self._chargeback(amount=amount, days_ago=created_days_ago)
        _, booked = self._reverse(amount, "chargeback", reversal_id=chargeback["id"])
        self.assertEqual(booked.get("status"), "success", booked)
        self.assertEqual(self._outstanding(), amount, "precondition: the forward chargeback re-opened the invoice")
        return chargeback

    def test_a_chargeback_created_long_ago_but_reversed_now_is_countered_once(self):
        chargeback = self._booked_old_chargeback_3468(reversal_rediscovery_sweep._LOOKBACK_DAYS + 20)
        reversed_cb = {**chargeback, "reversedAt": _iso_days_ago()}

        summary = self._sweep(chargebacks=[reversed_cb])

        self.assertEqual(summary["errors"], [], summary)
        self.assertEqual(summary["reversals_booked"], 1, summary)
        self.assertEqual(len(self._counters_3422(chargeback)), 1)
        self.assertEqual(self._outstanding(), 0.0)

        again = self._sweep(chargebacks=[reversed_cb])
        self.assertEqual(again["payments_checked"], 0, "booked once: a countered chargeback is not re-checked")
        self.assertEqual(len(self._counters_3422(chargeback)), 1)
        self.assertEqual(self._outstanding(), 0.0)

    def test_a_chargeback_reversed_before_the_lookback_is_not_countered(self):
        """Control: created AND reversed long ago (possibly settled by hand) stays untouched.

        Fails an "anything inside the scan window" fix, which ignores reversedAt.
        """
        lookback = reversal_rediscovery_sweep._LOOKBACK_DAYS
        chargeback = self._booked_old_chargeback_3468(lookback + 20)
        reversed_cb = {**chargeback, "reversedAt": _iso_days_ago(lookback + 2)}

        summary = self._sweep(chargebacks=[reversed_cb])

        self.assertEqual(summary["payments_checked"], 0, summary)
        self.assertEqual(self._counters_3422(chargeback), [])
        self.assertEqual(self._outstanding(), 20.0)

    def test_an_old_unreversed_chargeback_is_still_judged_on_createdAt(self):
        """Control: the widened scan must not book an old, never-booked, not-reversed chargeback."""
        old = self._chargeback(days_ago=reversal_rediscovery_sweep._LOOKBACK_DAYS + 20)

        summary = self._sweep(chargebacks=[old])

        self.assertEqual(summary["payments_checked"], 0, summary)
        self.assertEqual(self._journal_entries_for(old["id"], "chargeback"), [])
        self.assertEqual(self._outstanding(), 0.0)

    def test_a_chargeback_created_beyond_the_scan_window_is_not_listed(self):
        """The bound: older than the scan window is out of reach, by design (documented on the constant)."""
        self.assertEqual(
            reversal_rediscovery_sweep._CHARGEBACK_SCAN_DAYS, 180, "changing the scan window must be deliberate"
        )
        chargeback = self._booked_old_chargeback_3468(190)  # hardcoded: must not move with the constant
        reversed_cb = {**chargeback, "reversedAt": _iso_days_ago()}

        summary = self._sweep(chargebacks=[reversed_cb])

        self.assertEqual(summary["payments_checked"], 0, summary)
        self.assertEqual(self._counters_3422(chargeback), [])

    def test_an_old_chargeback_reversed_now_but_never_booked_is_not_countered(self):
        """Control for what #3468 newly opens: old createdAt, recent reversedAt, forward never booked."""
        old = self._chargeback(days_ago=reversal_rediscovery_sweep._LOOKBACK_DAYS + 20)
        reversed_cb = {**old, "reversedAt": _iso_days_ago()}

        summary = self._sweep(chargebacks=[reversed_cb])

        self.assertEqual(summary["errors"], [], summary)
        self.assertEqual(summary["reversals_booked"], 0, summary)
        self.assertEqual(self._counters_3422(old), [])
        self.assertEqual(self._journal_entries_for(old["id"], "chargeback"), [])
        self.assertEqual(self._outstanding(), 0.0)

    def test_hitting_the_page_cap_is_reported_once_per_run(self):
        """Stub client (not the SDK) with endless pages; the sweep's own walk and logging are real."""

        class _Endless(list):
            def has_next(self):
                return True

        class _Client:
            def list_resource_page(self, resource, limit):
                return _Endless([])

            def get_next_payments_page(self, page):
                return _Endless([])

        title = "Mollie reversal rediscovery sweep: page cap hit"
        self.expectErrorLog(title)
        before = frappe.db.count("Error Log", {"method": title})
        with patch.object(reversal_rediscovery_sweep, "_MAX_PAGES", 2), patch.object(
            reversal_rediscovery_sweep, "MollieClient", _Client
        ):
            summary = sweep_missed_reversals()

        self.assertEqual(summary["page_cap_hit"], ["refunds", "chargebacks"], summary)
        self.assertEqual(frappe.db.count("Error Log", {"method": title}) - before, 1, "one row per run")

    def test_a_walk_that_ends_before_the_cap_is_not_reported(self):
        summary = self._sweep(chargebacks=[self._chargeback()])
        self.assertEqual(summary["page_cap_hit"], [], summary)

    def test_the_page_cap_bounds_a_long_chargeback_window(self):
        """Probe shortcut, stated: a stub client (not the SDK) counts page requests; the walk is the real one."""
        calls = {"next": 0}

        class _PageN(list):
            def has_next(self):
                return True

        class _Client:
            def list_resource_page(self, resource, limit):
                return _PageN([self._item()])

            def get_next_payments_page(self, page):
                calls["next"] += 1
                return _PageN([self._item()])

            def _item(self):
                return {"id": "chb_x", "paymentId": "tr_x", "createdAt": _iso_days_ago(1)}

        with patch.object(reversal_rediscovery_sweep, "_MAX_PAGES", 3):
            items = list(reversal_rediscovery_sweep._iter_pages(_Client(), "chargebacks"))

        self.assertEqual(len(items), 3)
        self.assertEqual(calls["next"], 2)


def flt_(value):
    return float(value or 0)
