"""#4141 (slice apply_tax_exemption_from_source): the Sales Invoice before_validate hook
must not swallow a 1213/1205.

The hook reads ``Verenigingen Settings.tax_exempt_for_contributions`` through
``frappe.db.get_single_value`` inside ``try ... except Exception`` and, on any error,
logs and falls back to a second settings read. A deadlock (the server already rolled the
whole transaction back) or lock timeout therefore never reached ``save()``'s caller.
Ordinary errors must keep falling back: the invoice must still be created.

FAULT INJECTION: ``frappe.db.get_single_value`` is wrapped call-through and raises ONLY for
("Verenigingen Settings", "tax_exempt_for_contributions") when called from
``apply_tax_exemption_from_source`` itself -- the hook's own settings read. Every other
caller on the real insert/save path gets the real value. The exception type is injected;
the transaction is not really killed (the fixtures would go with it).
"""

import sys

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.attr_patching import swap_db_attr

_HOOK = "apply_tax_exemption_from_source"
_KEY = ("Verenigingen Settings", "tax_exempt_for_contributions")


class TestApplyTaxExemptionNonResumable4141(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        # The fallback reads the real setting; the control needs it ON so the fallback has
        # an observable effect. set_single_value is a probe shortcut for editing settings.
        previous = frappe.db.get_single_value(*_KEY)
        frappe.db.set_single_value(_KEY[0], _KEY[1], 1)
        self.addCleanup(frappe.db.set_single_value, _KEY[0], _KEY[1], previous or 0)
        member = self.create_test_member(first_name="TaxEx", last_name="Fault", birth_date="1990-01-01")
        member.db_set("email", f"taxex.{frappe.generate_hash(length=8)}@example.invalid", update_modified=False)
        self.member_name = member.name

    def _inject(self, exc_factory):
        real = frappe.db.get_single_value
        hits = []

        def _fake(doctype, fieldname=None, *args, **kwargs):
            if (doctype, fieldname) == _KEY and sys._getframe(1).f_code.co_name == _HOOK:
                hits.append(1)
                raise exc_factory()
            return real(doctype, fieldname, *args, **kwargs)

        # Mock justified: fault injection, call-through spy
        self.addCleanup(swap_db_attr("get_single_value", _fake))
        return hits

    def _new_draft(self):
        return self.create_test_sales_invoice(self.member_name, status="Draft")

    def test_deadlock_and_timeout_propagate_out_of_insert(self):
        for exc_class, text in (
            (frappe.QueryDeadlockError, "(1213, 'Deadlock found')"),
            (frappe.QueryTimeoutError, "(1205, 'Lock wait timeout')"),
        ):
            with self.subTest(exc=exc_class.__name__):
                hits = self._inject(lambda: exc_class(text))
                with self.assertRaises(exc_class):
                    self._new_draft()
                self.assertTrue(hits, "the fault must have been raised from inside the hook")

    def test_ordinary_error_still_falls_back_to_simple_exemption(self):
        """Control: a non-DB failure at the same read falls back (exempt_from_tax=1) and
        the invoice is created. The fallback's own effect is pinned: it flags the invoice
        exempt but never reaches the BTW handler, so btw_exemption_type stays empty."""
        hits = self._inject(lambda: RuntimeError("not a db error"))
        self.expectErrorLog("BTW Tax Exemption Error")
        invoice = self._new_draft()
        self.assertTrue(hits, "the fault must have been raised from inside the hook")
        self.assertTrue(frappe.db.exists("Sales Invoice", invoice.name))
        self.assertEqual(invoice.exempt_from_tax, 1)
        self.assertFalse(invoice.btw_exemption_type)
