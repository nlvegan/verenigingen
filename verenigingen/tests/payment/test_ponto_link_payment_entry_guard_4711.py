"""
#4711: the Ponto Payment Link gets the guard the Ponto Payment Request has (#2125).

A Payment Entry that already carries the link's reference must never be booked beside. A
matching SUBMITTED entry is linked (nothing booked); a DRAFT, several, or one for another party
raises ONE staff alert and nothing is booked or changed. Driven through the real paths: the
poll's ``refresh_status``, ``update_status_from_webhook`` and the webhook job
``_process_executed_payment``. Only the Ponto HTTP client is stubbed (``LINK_CLIENT``).
"""

from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from frappe.utils import today

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.payment.test_ponto_payment_entry_creation import _ensure_ponto_clearing_account
from verenigingen.tests.sepa import test_ponto_status_poll as poll
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.verenigingen_payments.ponto.api import webhook_handlers
from verenigingen.verenigingen_payments.ponto.core.submitted_rows import CONFLICT_MARKER, CONFLICT_TITLE

PENDING = "Pending Authorization"


def _is_link_row_lock(statement):
    """A locking read of the Ponto Payment Link table (lower-cased SQL text)."""
    return "for update" in statement and "`tabponto payment link`" in statement


class TestLinkGuardAgainstExistingPaymentEntry(poll._PollBase):
    """Fixtures: a link for 30 on an invoice of 60 (so a second booking is not refused as
    "already paid" and a double booking shows as a second entry)."""

    _invoiced_link = poll.TestLinkPaymentEntryViaPoll._invoiced_link

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = get_eur_test_company()
        cls.ponto_account = _ensure_ponto_clearing_account(cls.company)

    def tearDown(self):
        frappe.set_user("Administrator")
        super().tearDown()

    # --- helpers --------------------------------------------------------------

    def _hand_entry(self, link, submit=True, amount=None, invoice=None, reference=None):
        """A real Receive Payment Entry carrying the link's request id as Reference No."""
        invoice = invoice or link.sales_invoice
        pe = get_payment_entry(
            "Sales Invoice", invoice, party_amount=amount or link.amount, bank_account=self.ponto_account
        )
        pe.reference_no = reference or link.ponto_request_id
        pe.reference_date = today()
        pe.insert()
        if submit:
            pe.submit()
        self.factory.track_document("Payment Entry", pe.name, priority=6)
        return pe

    def _link_entries(self, link, docstatus=("in", [0, 1])):
        return frappe.get_all(
            "Payment Entry",
            filters={"reference_no": link.ponto_request_id, "docstatus": docstatus},
            pluck="name",
            order_by="creation asc",
        )

    def _link_row(self, link):
        return frappe.db.get_value(link.doctype, link.name, ["status", "payment_entry"], as_dict=True)

    def _poll_link_executed(self, link, answer="executed"):
        client = self._link_client({link.ponto_request_id: answer})
        with patch(poll.LINK_CLIENT, return_value=client):
            return frappe.get_doc("Ponto Payment Link", link.name).refresh_status()

    def _link_conflict_alerts(self, link):
        return frappe.get_all(
            "Notification Log",
            filters={
                "document_type": link.doctype,
                "document_name": link.name,
                "subject": ["like", f"{CONFLICT_MARKER}%"],
            },
            fields=["subject", "email_content", "for_user"],
        )

    def _expect_alert_rows(self):
        self.expectErrorLog(CONFLICT_MARKER, CONFLICT_TITLE, "Payment Entry Conflict")

    def _assert_alerted_once_and_untouched(self, link, polls=3):
        self._expect_alert_rows()
        counts = []
        for _ in range(polls):
            self.assertEqual(self._poll_link_executed(link)["status"], PENDING)
            counts.append(len(self._link_conflict_alerts(link)))
        self.assertGreater(counts[0], 0, "staff must be alerted")
        self.assertEqual(counts, [counts[0]] * polls, "repeated polls must not repeat the alert")
        self.assertEqual(self._link_row(link), {"status": PENDING, "payment_entry": None})
        text = self._link_conflict_alerts(link)[0].subject + (self._link_conflict_alerts(link)[0].email_content or "")
        self.assertIn(link.name, text)
        self.assertIn(link.ponto_request_id, text)

    # --- submitted entry: link it, book nothing ----------------------------------

    def test_poll_links_a_matching_submitted_entry_and_books_nothing(self):
        link = self._invoiced_link()
        pe = self._hand_entry(link)
        self.assertEqual(self._poll_link_executed(link)["status"], "Executed")
        self.assertEqual(self._link_entries(link), [pe.name], "no second Payment Entry")
        self.assertEqual(self._link_row(link), {"status": "Executed", "payment_entry": pe.name})
        self.assertEqual(self._link_conflict_alerts(link), [])

    def test_an_entry_that_already_settles_the_invoice_is_linked_not_dropped(self):
        link = self._invoiced_link()
        link.db_set("amount", frappe.db.get_value("Sales Invoice", link.sales_invoice, "outstanding_amount"))
        link.reload()
        pe = self._hand_entry(link)
        self.assertEqual(frappe.db.get_value("Sales Invoice", link.sales_invoice, "outstanding_amount"), 0)
        self.assertEqual(self._poll_link_executed(link)["status"], "Executed")
        self.assertEqual(self._link_row(link), {"status": "Executed", "payment_entry": pe.name})
        self.assertEqual(self._link_entries(link), [pe.name])
        self.assertEqual(self._link_conflict_alerts(link), [])

    def test_the_webhook_status_update_links_a_matching_submitted_entry(self):
        link = self._invoiced_link()
        pe = self._hand_entry(link)
        self.assertTrue(frappe.get_doc(link.doctype, link.name).update_status_from_webhook("Executed"))
        self.assertEqual(self._link_row(link), {"status": "Executed", "payment_entry": pe.name})
        self.assertEqual(self._link_entries(link), [pe.name])

    def test_the_webhook_job_still_relinks_a_matching_submitted_entry(self):
        link = self._invoiced_link(status="Executed")
        pe = self._hand_entry(link)
        result = webhook_handlers._process_executed_payment(frappe.get_doc(link.doctype, link.name))
        self.assertEqual(result["payment_entry"], pe.name)
        self.assertEqual(self._link_row(link)["payment_entry"], pe.name)
        self.assertEqual(self._link_entries(link), [pe.name])

    # --- draft / several / differing: alert once, change nothing -----------------

    def test_poll_with_a_draft_alerts_once_books_nothing_and_leaves_the_row(self):
        link = self._invoiced_link()
        draft = self._hand_entry(link, submit=False)
        self._assert_alerted_once_and_untouched(link)
        self.assertEqual(self._link_entries(link), [draft.name])
        self.assertEqual(frappe.db.get_value("Payment Entry", draft.name, "docstatus"), 0)

    def test_the_webhook_status_update_with_a_draft_alerts_and_leaves_the_row(self):
        self._expect_alert_rows()
        link = self._invoiced_link()
        draft = self._hand_entry(link, submit=False)
        self.assertFalse(frappe.get_doc(link.doctype, link.name).update_status_from_webhook("Executed"))
        self.assertEqual(self._link_row(link), {"status": PENDING, "payment_entry": None})
        self.assertEqual(self._link_entries(link), [draft.name])
        self.assertGreater(len(self._link_conflict_alerts(link)), 0)

    def test_the_webhook_job_with_a_draft_alerts_once_and_neither_raises_nor_books(self):
        self._expect_alert_rows()
        link = self._invoiced_link(status="Executed")
        draft = self._hand_entry(link, submit=False)
        for _ in range(3):
            result = webhook_handlers._process_executed_payment(frappe.get_doc(link.doctype, link.name))
            self.assertIsNone(result["payment_entry"])
        self.assertEqual(self._link_entries(link), [draft.name])
        self.assertEqual(self._link_row(link), {"status": "Executed", "payment_entry": None})
        self.assertEqual(len({a.for_user for a in self._link_conflict_alerts(link)}), len(self._link_conflict_alerts(link)))

    def test_two_submitted_entries_are_a_conflict_never_pick_first(self):
        link = self._invoiced_link()
        link.db_set("amount", 10.0)
        self._hand_entry(link, amount=10.0)
        self._hand_entry(link, amount=10.0)
        self._assert_alerted_once_and_untouched(link.reload())
        self.assertEqual(len(self._link_entries(link)), 2)

    def test_an_entry_for_another_customer_is_a_conflict_not_a_match(self):
        link = self._invoiced_link()
        other = self._invoiced_link()
        self.assertNotEqual(
            frappe.db.get_value("Sales Invoice", link.sales_invoice, "customer"),
            frappe.db.get_value("Sales Invoice", other.sales_invoice, "customer"),
            "premise: two different customers",
        )
        foreign = self._hand_entry(link, invoice=other.sales_invoice)
        self._assert_alerted_once_and_untouched(link)
        self.assertEqual(self._link_entries(link), [foreign.name])

    def test_an_entry_larger_than_the_link_is_a_conflict(self):
        link = self._invoiced_link()
        self._hand_entry(link, amount=link.amount * 2)
        self._assert_alerted_once_and_untouched(link)

    def test_the_job_treats_a_differing_entry_as_a_conflict_too(self):
        self._expect_alert_rows()
        link = self._invoiced_link(status="Executed")
        other = self._invoiced_link()
        foreign = self._hand_entry(link, invoice=other.sales_invoice)
        result = webhook_handlers._process_executed_payment(frappe.get_doc(link.doctype, link.name))
        self.assertIsNone(result["payment_entry"])
        self.assertEqual(self._link_row(link)["payment_entry"], None)
        self.assertEqual(self._link_entries(link), [foreign.name])
        self.assertGreater(len(self._link_conflict_alerts(link)), 0)

    # --- controls ----------------------------------------------------------------

    def test_a_cancelled_entry_is_ignored_and_one_new_entry_is_booked(self):
        link = self._invoiced_link()
        old = self._hand_entry(link)
        old.cancel()
        self.assertEqual(self._poll_link_executed(link)["status"], "Executed")
        booked = self._link_entries(link)
        self.assertEqual(len(booked), 1)
        self.assertNotEqual(booked[0], old.name)
        self.assertEqual(self._link_row(link), {"status": "Executed", "payment_entry": booked[0]})
        self.assertEqual(self._link_conflict_alerts(link), [])

    def test_no_entry_books_exactly_one(self):
        link = self._invoiced_link()
        self.assertEqual(self._poll_link_executed(link)["status"], "Executed")
        self.assertEqual(len(self._link_entries(link)), 1)
        self.assertEqual(self._link_conflict_alerts(link), [])

    def test_nothing_outstanding_and_no_entry_is_still_a_quiet_no_op(self):
        link = self._invoiced_link()
        frappe.db.set_value("Sales Invoice", link.sales_invoice, "outstanding_amount", 0)
        self.assertEqual(self._poll_link_executed(link)["status"], "Executed")
        self.assertEqual(self._link_entries(link), [])
        self.assertEqual(self._link_row(link), {"status": "Executed", "payment_entry": None})
        self.assertEqual(self._link_conflict_alerts(link), [])

    def test_an_executed_link_is_final_and_never_alerted_again(self):
        link = self._invoiced_link(status="Executed")
        self._hand_entry(link, submit=False)
        self.assertEqual(self._poll_link_executed(link, "pending")["status"], "Executed")
        self.assertEqual(self._link_conflict_alerts(link), [])

    # --- race: poll and webhook job for one link ----------------------------------

    def test_the_link_row_is_locked_before_the_payment_entries_are_read(self):
        link = self._invoiced_link()
        with driver_fault(1213, predicate=lambda text, args: False, record_seen=True) as fired:
            self._poll_link_executed(link)
        statements = [t.lower() for t in fired.seen]
        locks = [i for i, t in enumerate(statements) if _is_link_row_lock(t)]
        reads = [i for i, t in enumerate(statements) if "from `tabpayment entry`" in t and "reference_no" in t]
        self.assertTrue(locks and reads, (locks, reads))
        self.assertLess(locks[0], reads[0], "the link row must be locked before the entries are read")

    def test_a_poll_holding_a_stale_copy_does_not_book_after_the_job_did(self):
        # Control, not a discriminator: refresh_status re-reads the row first (as_system_update_from_db),
        # so this passes on develop too. The ordering test above is what pins the lock.
        link = self._invoiced_link()
        stale = frappe.get_doc(link.doctype, link.name)  # loaded before the job ran
        client = self._link_client({link.ponto_request_id: "executed"})
        frappe.get_doc(link.doctype, link.name).update_status_from_webhook("Executed")
        booked = self._link_entries(link)
        self.assertEqual(len(booked), 1)
        self.assertEqual(stale.status, PENDING)
        self.assertFalse(stale.payment_entry)
        with patch(poll.LINK_CLIENT, return_value=client):
            stale.refresh_status()
        self.assertEqual(self._link_entries(link), booked, "the stored link decides, not the stale copy")
        self.assertEqual(self._link_row(link), {"status": "Executed", "payment_entry": booked[0]})

    def test_the_job_after_a_booking_relinks_nothing_and_books_nothing(self):
        # Control: develop already relinked by reference; this pins that the new guard keeps doing so.
        link = self._invoiced_link()
        stale = frappe.get_doc(link.doctype, link.name)
        self.assertTrue(frappe.get_doc(link.doctype, link.name).update_status_from_webhook("Executed"))
        booked = self._link_entries(link)
        stale.db_set("status", "Executed")
        result = webhook_handlers._process_executed_payment(stale)
        self.assertEqual(result["payment_entry"], booked[0])
        self.assertEqual(self._link_entries(link), booked)

    # --- lock errors are never read as "no match" -----------------------------------

    def test_a_lock_timeout_or_deadlock_never_books_from_the_poll(self):
        for code in (1205, 1213):
            link = self._invoiced_link()
            with driver_fault(code, predicate=lambda text, args: _is_link_row_lock(text.lower())) as fired:
                with self.assertRaises(Exception):
                    self._poll_link_executed(link)
            self.assertTrue(fired, f"the {code} never fired: the link lock was not reached")
            self.assertEqual(self._link_entries(link), [])
            self.assertEqual(self._link_row(link), {"status": PENDING, "payment_entry": None})

    def test_a_lock_timeout_or_deadlock_reaches_the_caller_of_the_job(self):
        self.expectErrorLog("Ponto payment processing failed")
        for code, error in ((1205, frappe.QueryTimeoutError), (1213, frappe.QueryDeadlockError)):
            link = self._invoiced_link(status="Executed")
            doc = frappe.get_doc(link.doctype, link.name)
            with driver_fault(code, predicate=lambda text, args: _is_link_row_lock(text.lower())) as fired:
                with self.assertRaises(error):
                    webhook_handlers._process_executed_payment(doc)
            self.assertTrue(fired, f"the {code} never fired: the link lock was not reached")
            self.assertEqual(self._link_entries(link), [])

    # --- partial entries: only the cap may explain a smaller amount ----------------

    def test_a_partial_entry_while_the_invoice_still_owes_money_is_a_conflict(self):
        link = self._invoiced_link()  # link 30, invoice 60: the creator would book 30, not 5
        self._hand_entry(link, amount=5.0)
        self.assertGreater(frappe.db.get_value("Sales Invoice", link.sales_invoice, "outstanding_amount"), 0)
        self._assert_alerted_once_and_untouched(link)

    def _settling_partial_entry(self):
        """Link 90 on an invoice of 60: the creator caps at 60, so an entry of 60 is what it books."""
        link = self._invoiced_link()
        link.db_set("amount", 90.0)
        link.reload()
        pe = self._hand_entry(link, amount=60.0)
        self.assertEqual(frappe.db.get_value("Sales Invoice", link.sales_invoice, "outstanding_amount"), 0)
        return link, pe

    def test_a_partial_entry_that_settled_the_invoice_is_linked(self):
        link, pe = self._settling_partial_entry()
        self.assertEqual(self._poll_link_executed(link)["status"], "Executed")
        self.assertEqual(self._link_row(link), {"status": "Executed", "payment_entry": pe.name})
        self.assertEqual(self._link_entries(link), [pe.name])
        self.assertEqual(self._link_conflict_alerts(link), [])

    def test_an_entry_of_zero_is_a_conflict_even_on_a_settled_invoice(self):
        link, pe = self._settling_partial_entry()
        frappe.db.set_value("Payment Entry", pe.name, "paid_amount", 0)
        self._assert_alerted_once_and_untouched(link)

    # --- every compared field decides -----------------------------------------------

    def _assert_a_differing_field_is_a_conflict(self, field, value):
        link = self._invoiced_link()
        pe = self._hand_entry(link)
        frappe.db.set_value("Payment Entry", pe.name, field, value)
        self._assert_alerted_once_and_untouched(link)
        self.assertEqual(self._link_entries(link), [pe.name])

    def test_another_company_is_a_conflict(self):
        self._assert_a_differing_field_is_a_conflict("company", "Another Company 4711")

    def test_a_pay_entry_is_a_conflict(self):
        self._assert_a_differing_field_is_a_conflict("payment_type", "Pay")

    def test_another_currency_is_a_conflict(self):
        self._assert_a_differing_field_is_a_conflict("paid_to_account_currency", "USD")

    # --- the stored link decides, even when its entry does not carry the reference ----

    def test_the_job_leaves_alone_a_link_whose_stored_entry_does_not_carry_the_reference(self):
        link = self._invoiced_link(status="Executed")
        stale = frappe.get_doc(link.doctype, link.name)  # read before the other path booked
        other = self._hand_entry(link, reference="UNRELATED-4711")
        frappe.db.set_value(link.doctype, link.name, "payment_entry", other.name, update_modified=False)
        self.assertFalse(stale.payment_entry)
        result = webhook_handlers._process_executed_payment(stale)
        self.assertEqual(result["payment_entry"], other.name)
        self.assertEqual(self._link_entries(link), [], "nothing carrying the reference was booked")
        self.assertEqual(frappe.db.count("Payment Entry", {"party": other.party, "docstatus": 1}), 1)

    def test_the_status_webhook_leaves_alone_a_link_whose_stored_entry_does_not_carry_the_reference(self):
        link = self._invoiced_link()
        stale = frappe.get_doc(link.doctype, link.name)
        other = self._hand_entry(link, reference="UNRELATED-4711")
        frappe.db.set_value(
            link.doctype,
            link.name,
            {"status": "Executed", "payment_entry": other.name},
            update_modified=False,
        )
        self.assertFalse(stale.update_status_from_webhook("Executed"))
        self.assertEqual(self._link_entries(link), [])
        self.assertEqual(frappe.db.count("Payment Entry", {"party": other.party, "docstatus": 1}), 1)

    # --- two real connections --------------------------------------------------------

    def _create_committed_link_4711(self):
        """Commit a link so a SEPARATE process sees it (its own connection would not see this
        test's open transaction)."""
        link = self._make_poll_link()
        frappe.db.commit()
        self.addCleanup(self._cleanup_committed_link_4711, link.name)
        return link

    def _cleanup_committed_link_4711(self, name):
        frappe.db.rollback()
        frappe.db.delete("Ponto Payment Link", {"name": name})
        frappe.db.commit()

    def _book_in_another_process_4711(self, name, entry):
        import os
        import subprocess
        import sys
        import textwrap

        from frappe.utils import get_bench_path

        script = textwrap.dedent(
            f"""
            import frappe
            frappe.init(site={frappe.local.site!r})
            frappe.connect()
            frappe.db.set_value("Ponto Payment Link", {name!r}, "payment_entry", {entry!r})
            frappe.db.commit()
            frappe.destroy()
            """
        )
        done = subprocess.run(
            [sys.executable, "-c", script],
            cwd=os.path.join(get_bench_path(), "sites"),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_lock_read_sees_a_booking_committed_after_this_transactions_snapshot(self):
        from verenigingen.verenigingen_payments.ponto.services.payment_entry_service import (
            link_payment_entry_verdict,
        )

        link = self._create_committed_link_4711()
        doc = frappe.get_doc(link.doctype, link.name)  # this transaction's snapshot is taken here
        self._book_in_another_process_4711(link.name, "ACC-PAY-OTHER-PATH-4711")
        self.assertFalse(
            frappe.db.get_value(link.doctype, link.name, "payment_entry"),
            "control: a plain read still answers from the old snapshot",
        )
        verdict = link_payment_entry_verdict(doc)
        self.assertEqual((verdict.action, verdict.entries), ("booked", ["ACC-PAY-OTHER-PATH-4711"]))
