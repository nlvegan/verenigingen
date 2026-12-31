"""
#4638: the importer read the payment term from the old SOAP key ``Betalingstermijn``. The REST
payload calls it ``termOfPayment``, so every imported invoice was due after 30 days.

The provider is stubbed (``_InvoiceClusterBase`` also refuses any outside connection).
Every import path creates invoices through ``_process_single_mutation`` or, for the transaction
coordinator, ``InvoiceProcessor``; both are covered here.

Run with:
    bench --site test_site_5 run-tests --app verenigingen \\
        --module verenigingen.tests.e_boekhouden.test_term_of_payment_4638
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate

from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import _process_single_mutation
from verenigingen.e_boekhouden.utils.processors.invoice_processor import InvoiceProcessor
from verenigingen.tests.e_boekhouden.test_rest_invoice_creation import _InvoiceClusterBase
from verenigingen.tests.e_boekhouden.test_utils_lock_errors_3308_b1 import _ordinary_error_once_3308

_UTILS = "verenigingen.e_boekhouden.utils"
_ABSENT = object()


class TestTermOfPayment4638(_InvoiceClusterBase):
    def setUp(self):
        super().setUp()
        self._new_run()

    def _new_run(self):
        # A run is one job or request: frappe.flags starts empty in each.
        frappe.flags.pop("eboekhouden_term_warnings", None)

    @staticmethod
    def _error_log_rows(mutation_id):
        return frappe.get_all(
            "Error Log",
            {"method": "E-Boekhouden payment term", "error": ["like", f"%Mutation {mutation_id}:%"]},
            pluck="error",
        )

    def _mutation_with_term(self, doctype, mutation_id, term, **overrides):
        # REST types: 1 = invoice received (purchase), 2 = invoice sent (sales).
        if doctype == "Sales Invoice":
            mutation = self._sales_mutation(id=mutation_id, type=2, **overrides)
        else:
            mutation = self._purchase_mutation(id=mutation_id, type=1, **overrides)
        mutation["rows"] = mutation.pop("Regels")
        if term is not _ABSENT:
            mutation["termOfPayment"] = term
        return mutation

    def _import(self, mutation):
        iterator = f"{_UTILS}.eboekhouden_rest_iterator.EBoekhoudenRESTIterator"
        with (
            patch(f"{iterator}.__init__", return_value=None),
            patch(f"{iterator}.fetch_mutation_detail", return_value=mutation),
        ):
            # The list endpoint's summary carries no term; only the detail does.
            summary = {k: v for k, v in mutation.items() if k != "termOfPayment"}
            return _process_single_mutation(summary, self.company, self.cost_center, [])

    def _assert_due_after(self, doc, mutation, days):
        expected = getdate(add_days(mutation["date"], days))
        saved = frappe.get_doc(doc.doctype, doc.name)
        self.assertEqual(saved.docstatus, 1)
        self.assertEqual(getdate(saved.due_date), expected)
        # ERPNext's daily Overdue job reads the schedule, not the header.
        self.assertEqual([getdate(row.due_date) for row in saved.payment_schedule], [expected])

    def _give_party_terms(self, days):
        template = frappe.get_doc(
            {
                "doctype": "Payment Terms Template",
                "template_name": f"4638 party terms {frappe.generate_hash(length=8)}",
                "terms": [
                    {
                        "due_date_based_on": "Day(s) after invoice date",
                        "credit_days": days,
                        "invoice_portion": 100,
                    }
                ],
            }
        ).insert()
        frappe.db.set_value("Customer", self.customer, "payment_terms", template.name)
        frappe.db.set_value("Supplier", self.supplier, "payment_terms", template.name)

    def _check(self, first_id, term, days):
        for offset, doctype in enumerate(("Sales Invoice", "Purchase Invoice")):
            with self.subTest(doctype=doctype, term=term):
                mutation = self._mutation_with_term(doctype, first_id + offset, term)
                doc = self._import(mutation)
                self.assertEqual(doc.doctype, doctype)
                self._assert_due_after(doc, mutation, days)

    def test_the_providers_term_sets_the_due_date(self):
        self._check(946381, 14, 14)

    def test_a_term_longer_than_the_fallback(self):
        self._check(946383, 60, 60)

    def test_a_numeric_string_is_read_as_days(self):
        self._check(946385, "14", 14)

    def test_a_whole_number_sent_as_a_float_is_read_as_days(self):
        self._check(946387, 14.0, 14)

    def test_nothing_sent_falls_back_to_30_days(self):
        self._check(946389, _ABSENT, 30)
        self._check(946391, None, 30)
        self._check(946393, "", 30)

    def test_the_transaction_coordinator_path(self):
        for mutation_id, doctype in ((946395, "Sales Invoice"), (946396, "Purchase Invoice")):
            with self.subTest(doctype=doctype):
                mutation = self._mutation_with_term(doctype, mutation_id, 14)
                doc = InvoiceProcessor(self.company, self.cost_center).process(mutation)
                self._assert_due_after(doc, mutation, 14)

    def test_the_partys_own_payment_terms_do_not_replace_the_providers(self):
        self._give_party_terms(45)
        self._check(946397, 14, 14)

    def test_a_credit_note_takes_the_term_too(self):
        mutation = self._mutation_with_term("Sales Invoice", 946401, 14, amount=-100.0)
        mutation["rows"][0]["amount"] = -100.0
        doc = self._import(mutation)
        self.assertEqual(doc.is_return, 1)
        # ERPNext keeps no payment schedule on a return.
        self.assertEqual(
            getdate(frappe.db.get_value("Sales Invoice", doc.name, "due_date")),
            getdate(add_days(mutation["date"], 14)),
        )

    def test_zero_keeps_30_days_and_is_logged(self):
        # The provider also sends 0 where no term applies (it does on payments).
        self.expectErrorLog()
        self._check(946403, 0, 30)
        self.assertEqual(len(self._error_log_rows(946403)), 1)

    def test_an_unusable_term_keeps_30_days_and_is_logged(self):
        # Refusing the invoice would leave its payment booked unallocated.
        self.expectErrorLog()
        for offset, term in enumerate((-5, "abc", "14.5", 14.5, 99999, 99999999999, True, "nan")):
            with self.subTest(term=term):
                self._new_run()
                mutation_id = 946410 + offset
                mutation = self._mutation_with_term("Sales Invoice", mutation_id, term)
                self._assert_due_after(self._import(mutation), mutation, 30)
                logged = self._error_log_rows(mutation_id)
                self.assertEqual(len(logged), 1)
                self.assertIn(repr(term), logged[0])

    def test_one_run_logs_each_kind_once(self):
        self.expectErrorLog()
        terms = {946420: 0, 946421: 0, 946422: -5, 946423: "abc"}
        for mutation_id, term in terms.items():
            mutation = self._mutation_with_term("Sales Invoice", mutation_id, term)
            self._assert_due_after(self._import(mutation), mutation, 30)
        self.assertEqual({m: len(self._error_log_rows(m)) for m in terms}, {946420: 1, 946421: 0, 946422: 1, 946423: 0})
        self._new_run()
        mutation = self._mutation_with_term("Sales Invoice", 946424, 0)
        self._import(mutation)
        self.assertEqual(len(self._error_log_rows(946424)), 1)

    def test_the_due_date_stands_when_its_template_cannot_be_created(self):
        self.expectErrorLog()
        for party_days in (7, 45):  # the party's own terms must not take over either
            self._give_party_terms(party_days)
            for offset, doctype in enumerate(("Sales Invoice", "Purchase Invoice")):
                with self.subTest(doctype=doctype, party_days=party_days):
                    mutation = self._mutation_with_term(doctype, 946430 + party_days * 2 + offset, 23)
                    with _ordinary_error_once_3308("`tabPayment Terms Template`", ("INSERT",)) as hits:
                        doc = self._import(mutation)
                    self.assertTrue(hits, "the template insert must have been attempted")
                    self._assert_due_after(doc, mutation, 23)
