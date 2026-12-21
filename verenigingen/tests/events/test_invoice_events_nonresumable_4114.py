"""#4114: the Sales Invoice event emitters must not log-and-swallow a 1213/1205.

``emit_invoice_submitted`` / ``_cancelled`` / ``_updated_after_submit`` wrap
``_emit_invoice_event`` in ``except Exception`` and only log. A deadlock (the
server has already rolled the whole transaction back) or a lock-wait timeout
raised by the one read the hook does (``get_member_for_customer``) therefore
never reached ``submit()``'s caller, and the submit carried on over a dead
transaction. Ordinary errors must still be swallowed: event emission must not
block an invoice.

FAULT INJECTION: ``get_member_for_customer`` is patched to raise ONLY when its
caller is ``_emit_invoice_event`` (the hook's own read); every other caller on
the real submit/cancel path gets the real function, so the fault is injected at
the hook's seam and nowhere earlier. The transaction is NOT actually killed
(the test's fixtures would go with it); only the exception type is injected.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.attr_patching import swap_db_attr
from verenigingen.tests.support.invoice_hook_seam_faults import fault_at_invoice_hook_seam


class TestInvoiceEventNonResumable4114(EnhancedTestCase):
    def _member_invoice_draft(self):
        member = self.create_test_member(first_name="NonRes", last_name="Inv", birth_date="1990-01-01")
        member.db_set(
            "email", f"nonres.{frappe.generate_hash(length=8)}@example.invalid", update_modified=False
        )
        return self.create_test_sales_invoice(member.name)

    def test_deadlock_propagates_out_of_submit(self):
        invoice = self._member_invoice_draft()
        hits = fault_at_invoice_hook_seam(self, lambda: frappe.QueryDeadlockError("(1213, 'Deadlock found')"))
        with self.assertRaises(frappe.QueryDeadlockError):
            invoice.submit()
        self.assertTrue(hits, "the fault must have been raised from inside the hook")

    def test_lock_timeout_propagates_out_of_submit(self):
        invoice = self._member_invoice_draft()
        hits = fault_at_invoice_hook_seam(self, lambda: frappe.QueryTimeoutError("(1205, 'Lock wait timeout')"))
        with self.assertRaises(frappe.QueryTimeoutError):
            invoice.submit()
        self.assertTrue(hits)

    def test_deadlock_propagates_out_of_cancel(self):
        invoice = self._member_invoice_draft()
        invoice.submit()
        hits = fault_at_invoice_hook_seam(self, lambda: frappe.QueryDeadlockError("(1213, 'Deadlock found')"))
        with self.assertRaises(frappe.QueryDeadlockError):
            invoice.cancel()
        self.assertTrue(hits)

    def test_deadlock_propagates_out_of_update_after_submit_emitter(self):
        from verenigingen.events import invoice_events as ie

        invoice = self._member_invoice_draft()
        invoice.submit()
        hits = fault_at_invoice_hook_seam(self, lambda: frappe.QueryDeadlockError("(1213, 'Deadlock found')"))
        with self.assertRaises(frappe.QueryDeadlockError):
            ie.emit_invoice_updated_after_submit(frappe.get_doc("Sales Invoice", invoice.name))
        self.assertTrue(hits)

    def test_ordinary_error_in_hook_is_still_swallowed_and_submit_succeeds(self):
        """Control: a non-DB failure in event emission must not block the submit."""
        invoice = self._member_invoice_draft()
        hits = fault_at_invoice_hook_seam(self, lambda: RuntimeError("not a db error"))
        self.expectErrorLog("Invoice Event Emission Error")
        invoice.submit()
        self.assertTrue(hits, "the fault must have been raised from inside the hook")
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "docstatus"), 1)


class TestSiblingDocEventHooksNonResumable4114(EnhancedTestCase):
    """Sweep siblings: Sales Invoice before_validate and Payment Entry on_submit hooks
    that read the DB inside ``except Exception`` + log. Fault is injected at the hook's own
    first read (``frappe.db.get_value`` on Member); the hook is called with a real
    in-memory doc, the way the doc-event dispatcher calls it."""

    def _raise_on_member_lookup(self, exc):
        real = frappe.db.get_value

        def _fake(doctype, *args, **kwargs):
            if doctype == "Member":
                raise exc
            return real(doctype, *args, **kwargs)

        # Mock justified: fault injection, call-through spy
        self.addCleanup(swap_db_attr("get_value", _fake))

    def test_populate_member_chapter_propagates_deadlock_and_timeout(self):
        from verenigingen.services.billing.sales_invoice_hooks import populate_member_chapter

        for exc in (frappe.QueryDeadlockError("1213"), frappe.QueryTimeoutError("1205")):
            with self.subTest(exc=type(exc).__name__):
                self._raise_on_member_lookup(exc)
                doc = frappe._dict(customer="CUST-4114", custom_member_chapter=None, name="SI-4114")
                with self.assertRaises(type(exc)):
                    populate_member_chapter(doc)

    def test_populate_member_chapter_still_swallows_ordinary_error(self):
        from verenigingen.services.billing.sales_invoice_hooks import populate_member_chapter

        self._raise_on_member_lookup(RuntimeError("not a db error"))
        doc = frappe._dict(customer="CUST-4114", custom_member_chapter=None, name="SI-4114")
        populate_member_chapter(doc)  # must not raise

    def test_on_payment_submit_propagates_deadlock_and_timeout(self):
        from verenigingen.verenigingen_payments.utils.payment_notifications import on_payment_submit

        for exc in (frappe.QueryDeadlockError("1213"), frappe.QueryTimeoutError("1205")):
            with self.subTest(exc=type(exc).__name__):
                self._raise_on_member_lookup(exc)
                doc = frappe._dict(party_type="Customer", party="CUST-4114", paid_amount=10, name="PE-4114")
                with self.assertRaises(type(exc)):
                    on_payment_submit(doc, "on_submit")

    def test_on_payment_submit_still_swallows_ordinary_error(self):
        from verenigingen.verenigingen_payments.utils.payment_notifications import on_payment_submit

        self._raise_on_member_lookup(RuntimeError("not a db error"))
        self.expectErrorLog("Payment Notification Error")
        doc = frappe._dict(party_type="Customer", party="CUST-4114", paid_amount=10, name="PE-4114")
        on_payment_submit(doc, "on_submit")  # must not raise
