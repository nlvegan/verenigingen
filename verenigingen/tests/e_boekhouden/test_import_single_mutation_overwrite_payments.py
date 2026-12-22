"""Re-importing an invoice with "Overwrite if exists" must not destroy payments that OTHER
mutations booked against it (audit finding M1-03).

Sequence the audit reproduced: import an invoice mutation, import a payment mutation that pays it,
re-import the invoice with overwrite, import the payment again. The overwrite cancelled the Payment
Entry (booked by a different mutation); the dedupe then refused to book it again because it still
counted the cancelled document, so the invoice silently went back to unpaid.

Only the HTTP layer is stubbed (``requests.get`` / ``requests.post``). The payloads are built from
the provider's published API description (docs/eboekhouden/api/e-boekhouden-api-v1.json, GET
/v1/mutation/{id}: id, type, date, description, termOfPayment, ledgerId, relationId, inExVat,
invoiceNumber, entryNumber, rows[ledgerId, amount, description, invoiceNumber, relationId]); there is
deliberately NO top-level ``amount`` (the spec has none) and no VAT. The client's own session,
mutation and relation parsing runs for real.

Run with:
    cd /home/frappeuser/frappe-bench && PYTHONPATH=<worktree> bench --site test_site_2 run-tests \
        --app verenigingen --module verenigingen.tests.e_boekhouden.test_import_single_mutation_overwrite_payments
"""

import inspect
import json
from unittest.mock import patch

import frappe
from frappe.utils import flt, nowdate

from verenigingen.e_boekhouden.doctype.e_boekhouden_migration.e_boekhouden_migration import (
    import_single_mutation,
)
from verenigingen.tests.e_boekhouden.test_migration_single_mutation_dispatch import (
    ABBR,
    BANK_LEDGER,
    _DispatchBase,
)

INCOME_LEDGER = "7400004"
RECEIVABLE_LEDGER = "7400010"
PAYABLE_LEDGER = "7400011"
EXPENSE_LEDGER_PI = "7400005"
SALES_RELATION = 7400501
PURCHASE_RELATION = 7400502
AMOUNT = 100.0


class _FakeResponse:
    """The slice of ``requests.Response`` the e-Boekhouden client reads."""

    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)
        self.headers = {}

    def json(self):
        return self._payload


class _EBoekhoudenHTTP:
    """Routes the provider's endpoints by path; anything unrouted is a 404 and is recorded."""

    def __init__(self, mutations):
        self.mutations = mutations
        self.unrouted = []
        self.timeouts = set()  # mutation ids whose GET times out (provider down for that call)

    def post(self, url, json=None, timeout=None, **kwargs):
        if url.endswith("/v1/session"):
            return _FakeResponse(200, {"token": "stub-session-token"})
        self.unrouted.append(("POST", url))
        return _FakeResponse(404, {})

    def get(self, url, headers=None, params=None, timeout=None, **kwargs):
        path = url.split("?")[0]
        if "/v1/mutation/" in path:
            if path.rsplit("/", 1)[1] in self.timeouts:
                import requests

                raise requests.exceptions.Timeout("provider timed out")
            mutation = self.mutations.get(path.rsplit("/", 1)[1])
            return _FakeResponse(200, mutation) if mutation else _FakeResponse(404, {})
        self.unrouted.append(("GET", url))
        return _FakeResponse(404, {})


class _OverwriteBase(_DispatchBase):
    """Adds the income / receivable / payable ledgers, parties and the HTTP stub."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.income = cls._account("EBOW Income", "Income Account", "Income")
        cls.expense_pi = cls._account("EBOW Expense", "Expense Account", "Expense")
        cls._map_ledger(INCOME_LEDGER, cls.income, "EBOW Income")
        cls._map_ledger(RECEIVABLE_LEDGER, cls.receivable, "EBOW Debtors")
        cls._map_ledger(PAYABLE_LEDGER, cls.payable, "EBOW Creditors")
        cls._map_ledger(EXPENSE_LEDGER_PI, cls.expense_pi, "EBOW Expense")
        cls._bank_account_for(cls.bank)
        cls.customer = cls._party("Customer", "EBOW Customer", SALES_RELATION)
        cls.supplier = cls._party("Supplier", "EBOW Supplier", PURCHASE_RELATION)
        cls._create_persist_fixtures()

    @classmethod
    def _create_persist_fixtures(cls):
        """The imports under test commit, so the fixtures must outlive a rollback."""
        frappe.db.commit()

    @classmethod
    def _bank_account_for(cls, gl_account):
        """The payment importer needs a Bank Account document behind the bank ledger."""
        if frappe.db.exists("Bank Account", {"account": gl_account}):
            return
        if not frappe.db.exists("Bank", "EBOW Bank"):
            bank = frappe.new_doc("Bank")
            bank.bank_name = "EBOW Bank"
            bank.insert()
        doc = frappe.new_doc("Bank Account")
        doc.account_name = "EBOW Bank Account"
        doc.bank = "EBOW Bank"
        doc.account = gl_account
        doc.company = cls.company
        doc.is_company_account = 1
        doc.insert()

    @classmethod
    def _party(cls, doctype, name, relation_id):
        existing = frappe.db.get_value(doctype, {"eboekhouden_relation_code": str(relation_id)}, "name")
        if existing:
            return existing
        doc = frappe.new_doc(doctype)
        if doctype == "Customer":
            doc.customer_name = name
            doc.customer_group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
            doc.territory = frappe.db.get_value("Territory", {"is_group": 0}, "name")
        else:
            doc.supplier_name = name
            doc.supplier_group = frappe.db.get_value("Supplier Group", {"is_group": 0}, "name")
        doc.eboekhouden_relation_code = str(relation_id)
        doc.insert()
        return doc.name

    def setUp(self):
        super().setUp()
        self.migration = self._migration()
        self.mutations = {}
        self.http = _EBoekhoudenHTTP(self.mutations)
        for target in ("get", "post"):
            patcher = patch(f"requests.{target}", side_effect=getattr(self.http, target))
            patcher.start()
            self.addCleanup(patcher.stop)

    # ---- payloads, per the provider's API description ----

    _next_id = [int(__import__("time").time()) % 1000000 * 100]  # unique per run: a killed run leaves rows

    def _new_id(self):
        self._next_id[0] += 1
        return self._next_id[0]

    def _stub(self, mutation):
        self.mutations[str(mutation["id"])] = mutation
        self._cleanup_mutation_docs(mutation["id"])
        return mutation

    def _sales_invoice_mutation(self, invoice_number):
        return self._stub(
            {
                "id": self._new_id(),
                "type": 2,
                "date": nowdate(),
                "description": f"EBOW invoice {invoice_number}",
                "termOfPayment": 30,
                "ledgerId": int(RECEIVABLE_LEDGER),
                "relationId": SALES_RELATION,
                "inExVat": "EX",
                "invoiceNumber": invoice_number,
                "entryNumber": "",
                "rows": [{"ledgerId": int(INCOME_LEDGER), "amount": AMOUNT, "description": "Contributie"}],
            }
        )

    def _customer_payment_mutation(self, invoice_number, amount=AMOUNT):
        return self._stub(
            {
                "id": self._new_id(),
                "type": 3,
                "date": nowdate(),
                "description": f"EBOW payment {invoice_number}",
                "ledgerId": int(BANK_LEDGER),
                "relationId": SALES_RELATION,
                "invoiceNumber": invoice_number,
                "entryNumber": "",
                "rows": [
                    {
                        "ledgerId": int(RECEIVABLE_LEDGER),
                        "amount": amount,
                        "description": "Betaling",
                        "invoiceNumber": invoice_number,
                        "relationId": SALES_RELATION,
                    }
                ],
            }
        )

    def _purchase_invoice_mutation(self, invoice_number):
        return self._stub(
            {
                "id": self._new_id(),
                "type": 1,
                "date": nowdate(),
                "description": f"EBOW purchase {invoice_number}",
                "termOfPayment": 30,
                "ledgerId": int(PAYABLE_LEDGER),
                "relationId": PURCHASE_RELATION,
                "inExVat": "EX",
                "invoiceNumber": invoice_number,
                "entryNumber": "",
                "rows": [{"ledgerId": int(EXPENSE_LEDGER_PI), "amount": AMOUNT, "description": "Inkoop"}],
            }
        )

    def _supplier_payment_mutation(self, invoice_number, amount=AMOUNT):
        return self._stub(
            {
                "id": self._new_id(),
                "type": 4,
                "date": nowdate(),
                "description": f"EBOW supplier payment {invoice_number}",
                "ledgerId": int(BANK_LEDGER),
                "relationId": PURCHASE_RELATION,
                "invoiceNumber": invoice_number,
                "entryNumber": "",
                "rows": [
                    {
                        "ledgerId": int(PAYABLE_LEDGER),
                        "amount": amount,
                        "description": "Betaling",
                        "invoiceNumber": invoice_number,
                        "relationId": PURCHASE_RELATION,
                    }
                ],
            }
        )

    # ---- the import entry point under test ----

    def _import(self, mutation, **kwargs):
        return import_single_mutation(self.migration.name, str(mutation["id"]), **kwargs)

    def _doc(self, doctype, mutation):
        return frappe.db.get_value(
            doctype,
            {"eboekhouden_mutation_nr": str(mutation["id"])},
            ["name", "docstatus", "outstanding_amount"] if "Invoice" in doctype else ["name", "docstatus"],
            as_dict=True,
        )

    def _book_invoice_and_payment(self, sales=True):
        """Steps 1-2 of the audit sequence, through the real importer, overwrite off."""
        if sales:
            invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
            payment_mutation = self._customer_payment_mutation(invoice_mutation["invoiceNumber"])
            invoice_doctype = "Sales Invoice"
        else:
            invoice_mutation = self._purchase_invoice_mutation(f"EBOW-{self._new_id()}")
            payment_mutation = self._supplier_payment_mutation(invoice_mutation["invoiceNumber"])
            invoice_doctype = "Purchase Invoice"
        first = self._import(invoice_mutation, overwrite_existing=False)
        self.assertTrue(first["success"], first)
        second = self._import(payment_mutation, overwrite_existing=False)
        self.assertTrue(second["success"], second)
        invoice = self._doc(invoice_doctype, invoice_mutation)
        payment = self._doc("Payment Entry", payment_mutation)
        self.assertEqual(
            (invoice.docstatus, flt(invoice.outstanding_amount)),
            (1, 0.0),
            f"precondition: the payment must settle the invoice: {invoice} / {payment}",
        )
        self.assertEqual(payment.docstatus, 1)
        return invoice_mutation, payment_mutation, invoice_doctype, invoice, payment


class TestOverwriteKeepsPaymentsOfOtherMutations(_OverwriteBase):
    def test_control_without_overwrite_the_sequence_ends_correct(self):
        """Overwrite off: the re-import is refused and everything stays booked."""
        invoice_mutation, payment_mutation, doctype, invoice, payment = self._book_invoice_and_payment()

        again = self._import(invoice_mutation, overwrite_existing=False)
        payment_again = self._import(payment_mutation, overwrite_existing=False)

        self.assertFalse(again["success"])
        self.assertFalse(payment_again["success"])
        self.assertEqual(self._doc(doctype, invoice_mutation).outstanding_amount, 0)
        self.assertEqual(self._doc("Payment Entry", payment_mutation).docstatus, 1)

    def test_overwrite_of_a_paid_sales_invoice_cancels_and_rebooks_the_payment(self):
        """Step one REFUSED this; the maintainer ruled on 2026-12-22 (#4635) that the overwrite cancels the
        payment and books it again as one operation. The full proof is in
        test_import_single_mutation_rebook_payments_4635; this keeps the outcome next to the old refusal."""
        invoice_mutation, payment_mutation, doctype, invoice, payment = self._book_invoice_and_payment()

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        self.assertEqual(result["rebooked_payments"][0]["cancelled"], payment.name)
        after_invoice = self._doc(doctype, invoice_mutation)
        self.assertEqual(after_invoice.docstatus, 1)
        self.assertEqual(flt(after_invoice.outstanding_amount), 0.0, "the invoice is paid again")
        self.assertEqual(
            frappe.db.count("Payment Entry", {"eboekhouden_mutation_nr": str(payment_mutation["id"])}),
            1,
            "one payment for the mutation, no cancelled leftover",
        )
        self.assertEqual(self._doc("Payment Entry", payment_mutation).docstatus, 1)

    def test_overwrite_of_a_paid_purchase_invoice_cancels_and_rebooks_the_payment(self):
        invoice_mutation, payment_mutation, doctype, invoice, payment = self._book_invoice_and_payment(
            sales=False
        )

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        self.assertEqual(result["rebooked_payments"][0]["cancelled"], payment.name)
        after_invoice = self._doc(doctype, invoice_mutation)
        self.assertEqual((after_invoice.docstatus, flt(after_invoice.outstanding_amount)), (1, 0.0))
        self.assertEqual(self._doc("Payment Entry", payment_mutation).docstatus, 1)

    def test_overwrite_of_an_unpaid_invoice_still_replaces_it(self):
        """The refusal must not block the legitimate overwrite (the control for the guard)."""
        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation, overwrite_existing=False)["success"])
        first_name = self._doc("Sales Invoice", invoice_mutation).name

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        replaced = self._doc("Sales Invoice", invoice_mutation)
        self.assertEqual(replaced.docstatus, 1)
        self.assertEqual(flt(replaced.outstanding_amount), AMOUNT)
        self.assertEqual(
            frappe.db.count("Sales Invoice", {"eboekhouden_mutation_nr": str(invoice_mutation["id"])}), 1
        )
        self.assertTrue(first_name)

    def test_overwriting_the_payment_mutation_itself_still_rebooks_it(self):
        """Overwriting the PAYMENT mutation replaces its own Payment Entry; the invoice stays settled."""
        invoice_mutation, payment_mutation, doctype, invoice, payment = self._book_invoice_and_payment()

        result = self._import(payment_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        self.assertEqual(flt(self._doc(doctype, invoice_mutation).outstanding_amount), 0.0)
        rebooked = self._doc("Payment Entry", payment_mutation)
        self.assertEqual(rebooked.docstatus, 1)


class TestOverwriteDefaultIsOff(_OverwriteBase):
    def test_the_server_default_is_off(self):
        default = inspect.signature(import_single_mutation).parameters["overwrite_existing"].default
        self.assertIs(default, False)

    def test_the_dialog_default_is_off(self):
        import os

        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration

        js_path = os.path.join(os.path.dirname(e_boekhouden_migration.__file__), "e_boekhouden_migration.js")
        with open(js_path) as handle:
            source = handle.read()
        start = source.index("fieldname: 'overwrite_existing'")
        field = source[start : source.index("}", start)]
        self.assertIn("default: 0", field)

    def test_calling_without_the_argument_refuses_an_existing_mutation(self):
        """The plausible wrong fix flips only the JS default: omitting the argument must not overwrite."""
        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation)["success"])
        first_name = self._doc("Sales Invoice", invoice_mutation).name

        result = self._import(invoice_mutation)

        self.assertFalse(result["success"], result)
        self.assertEqual(self._doc("Sales Invoice", invoice_mutation).name, first_name)


class TestOverwriteOtherSettlements(_OverwriteBase):
    def test_a_journal_entry_that_settles_the_invoice_blocks_the_overwrite_too(self):
        """A manual Journal Entry against the invoice is a payment from no mutation at all."""
        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation, overwrite_existing=False)["success"])
        invoice = self._doc("Sales Invoice", invoice_mutation)
        journal_entry = self._settle_with_journal_entry(invoice.name)

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertIn(journal_entry, result["error"])
        after = self._doc("Sales Invoice", invoice_mutation)
        self.assertEqual((after.name, after.docstatus), (invoice.name, 1))
        self.assertEqual(frappe.db.get_value("Journal Entry", journal_entry, "docstatus"), 1)

    def test_a_payment_carrying_the_invoices_own_mutation_number_is_refused_too(self):
        """No payment is exempt. Probe shortcut: the importer never books an invoice and a payment under one
        mutation number (every writer of eboekhouden_mutation_nr was grepped), so the shared number is
        set by hand with db.set_value to prove that such a payment would still be refused."""
        invoice_mutation, payment_mutation, doctype, invoice, payment = self._book_invoice_and_payment()
        frappe.db.set_value(
            "Payment Entry", payment.name, "eboekhouden_mutation_nr", str(invoice_mutation["id"])
        )

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertIn(payment.name, result["error"])
        self.assertEqual(self._doc(doctype, invoice_mutation).name, invoice.name)
        self.assertEqual(frappe.db.get_value("Payment Entry", payment.name, "docstatus"), 1)

    def test_a_draft_payment_against_the_invoice_blocks_the_overwrite(self):
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation, overwrite_existing=False)["success"])
        invoice = self._doc("Sales Invoice", invoice_mutation)
        draft = get_payment_entry("Sales Invoice", invoice.name, bank_account=self.bank)
        draft.reference_no = "EBOW-DRAFT"
        draft.reference_date = nowdate()
        draft.insert()
        self.addCleanup(self._safe_delete, "Payment Entry", draft.name)
        self.assertEqual(
            frappe.get_all("Payment Entry Reference", filters={"parent": draft.name}, pluck="reference_name"),
            [invoice.name],
            "precondition: the draft is allocated to the invoice",
        )

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertIn(draft.name, result["error"])
        self.assertEqual(self._doc("Sales Invoice", invoice_mutation).name, invoice.name)
        self.assertEqual(
            frappe.get_all("Payment Entry Reference", filters={"parent": draft.name}, pluck="reference_name"),
            [invoice.name],
            "the draft keeps its allocation",
        )

    def test_the_manual_sequence_the_refusals_describe_still_ends_with_the_invoice_paid(self):
        """cancel the payment by hand -> overwrite the invoice -> re-import the payment with overwrite. The
        refusal messages for what cannot be booked again (a Journal Entry, a hand-made payment) still tell
        staff to do exactly this."""
        invoice_mutation, payment_mutation, doctype, invoice, payment = self._book_invoice_and_payment()
        frappe.get_doc("Payment Entry", payment.name).cancel()
        self.assertTrue(self._import(invoice_mutation, overwrite_existing=True)["success"])
        self.assertTrue(self._import(payment_mutation, overwrite_existing=True)["success"])

        final = self._doc(doctype, invoice_mutation)
        self.assertEqual(flt(final.outstanding_amount), 0.0)
        self.assertEqual(
            frappe.db.count(
                "Payment Entry", {"eboekhouden_mutation_nr": str(payment_mutation["id"]), "docstatus": 1}
            ),
            1,
        )
        self.assertEqual(
            frappe.db.count("Payment Entry", {"eboekhouden_mutation_nr": str(payment_mutation["id"])}), 1
        )

    def test_the_journal_entry_refusal_tells_staff_the_manual_sequence(self):
        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation, overwrite_existing=False)["success"])
        invoice = self._doc("Sales Invoice", invoice_mutation)
        self._settle_with_journal_entry(invoice.name)

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertIn("re-import each payment mutation", result["error"])

    def _settle_with_journal_entry(self, invoice_name):
        je = frappe.new_doc("Journal Entry")
        je.company = self.company
        je.posting_date = nowdate()
        je.voucher_type = "Journal Entry"
        je.append("accounts", {"account": self.bank, "debit_in_account_currency": AMOUNT})
        je.append(
            "accounts",
            {
                "account": self.receivable,
                "party_type": "Customer",
                "party": self.customer,
                "credit_in_account_currency": AMOUNT,
                "reference_type": "Sales Invoice",
                "reference_name": invoice_name,
            },
        )
        je.insert()
        je.submit()
        self.addCleanup(self._safe_delete, "Journal Entry", je.name)
        return je.name


class TestOverwriteFailureLeavesTheBooksAsTheyWere(_OverwriteBase):
    def test_a_failed_fetch_does_not_delete_the_existing_invoice(self):
        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation, overwrite_existing=False)["success"])
        invoice = self._doc("Sales Invoice", invoice_mutation)
        del self.mutations[str(invoice_mutation["id"])]  # the provider now answers 404

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        after = self._doc("Sales Invoice", invoice_mutation)
        self.assertEqual((after.name, after.docstatus), (invoice.name, 1))

    def test_a_replacement_that_cannot_be_booked_restores_the_old_invoice(self):
        """The delete and the re-import are one unit: when the re-import fails the old invoice returns."""
        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation, overwrite_existing=False)["success"])
        invoice = self._doc("Sales Invoice", invoice_mutation)
        invoice_mutation["date"] = "2026-13-45"  # the provider's corrected version is not bookable

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        after = self._doc("Sales Invoice", invoice_mutation)
        self.assertIsNotNone(after, "the old invoice must be restored when the replacement fails")
        self.assertEqual((after.name, after.docstatus), (invoice.name, 1))
        self.assertEqual(
            frappe.db.count("GL Entry", {"voucher_no": invoice.name, "is_cancelled": 0}) > 0, True
        )


    def test_a_replacement_that_yields_only_a_log_row_keeps_the_old_invoice(self):
        """A zero-amount type 7 memorial books an Error Log row, which used to count as the replacement:
        the old invoice was deleted and the import reported success."""
        from verenigingen.tests.e_boekhouden.test_migration_single_mutation_dispatch import EXPENSE_LEDGER

        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation, overwrite_existing=False)["success"])
        invoice = self._doc("Sales Invoice", invoice_mutation)
        self.mutations[str(invoice_mutation["id"])] = {
            "id": invoice_mutation["id"],
            "type": 7,
            "date": nowdate(),
            "description": "EBOW zero memorial",
            "ledgerId": int(BANK_LEDGER),
            "rows": [{"ledgerId": int(EXPENSE_LEDGER), "amount": 0, "description": "nil"}],
        }

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertIn("Error Log", result["error"])
        after = self._doc("Sales Invoice", invoice_mutation)
        self.assertIsNotNone(after, "the old invoice must be restored")
        self.assertEqual((after.name, after.docstatus), (invoice.name, 1))

    def test_a_rollback_that_could_not_restore_is_reported_not_hidden(self):
        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration

        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation, overwrite_existing=False)["success"])
        invoice_mutation["date"] = "2026-13-45"

        # Mock justified: the savepoint helper's False return (a nested commit cleared the savepoint) has
        # no natural trigger inside this unit of work.
        with patch.object(e_boekhouden_migration, "rollback_to_savepoint", return_value=False):
            result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"])
        self.assertIn("rollback could not be completed", result["error"])
        self.assertTrue(
            frappe.db.exists(
                "Error Log", {"method": ["like", f"Overwrite of mutation {invoice_mutation['id']} could not%"]}
            )
        )


class TestACancelledDocumentIsNotAnImport(_OverwriteBase):
    def _book_and_cancel_payment(self):
        invoice_mutation, payment_mutation, doctype, invoice, payment = self._book_invoice_and_payment()
        frappe.get_doc("Payment Entry", payment.name).cancel()  # staff cancelled it by hand
        self.assertEqual(self._doc("Payment Entry", payment_mutation).docstatus, 2)
        return invoice_mutation, payment_mutation, payment

    def test_the_refusal_says_the_document_is_cancelled(self):
        _invoice_mutation, payment_mutation, payment = self._book_and_cancel_payment()

        result = self._import(payment_mutation, overwrite_existing=False)

        self.assertFalse(result["success"])
        self.assertIn(payment.name, result["error"])
        self.assertIn("(cancelled)", result["error"])

    def test_overwrite_is_the_way_back_and_settles_the_invoice_again(self):
        invoice_mutation, payment_mutation, _payment = self._book_and_cancel_payment()

        result = self._import(payment_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        self.assertEqual(flt(self._doc("Sales Invoice", invoice_mutation).outstanding_amount), 0.0)
        self.assertEqual(self._doc("Payment Entry", payment_mutation).docstatus, 1)

    def test_the_payment_handler_does_not_return_a_cancelled_payment_as_imported(self):
        from verenigingen.e_boekhouden.utils.payment_processing.payment_entry_handler import (
            PaymentEntryHandler,
        )

        _invoice_mutation, payment_mutation, payment = self._book_and_cancel_payment()
        handler = PaymentEntryHandler(self.company, self.cost_center)

        with self.assertRaises(frappe.ValidationError) as caught:
            handler.process_payment_mutation(payment_mutation)

        self.assertIn(payment.name, str(caught.exception))
        self.assertIn("cancelled", str(caught.exception))

    def test_a_live_payment_is_still_returned_as_already_imported_by_the_handler(self):
        """Control: only a CANCELLED payment is refused; a submitted one is the idempotent no-op."""
        from verenigingen.e_boekhouden.utils.payment_processing.payment_entry_handler import (
            PaymentEntryHandler,
        )

        _invoice_mutation, payment_mutation, _doctype, _invoice, payment = self._book_invoice_and_payment()
        handler = PaymentEntryHandler(self.company, self.cost_center)

        self.assertEqual(handler.process_payment_mutation(payment_mutation), payment.name)

    def test_the_single_mutation_dedupe_does_not_return_a_cancelled_document_as_the_import(self):
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import _process_single_mutation

        _invoice_mutation, payment_mutation, payment = self._book_and_cancel_payment()

        with self.assertRaises(frappe.ValidationError) as caught:
            _process_single_mutation(payment_mutation, self.company, self.cost_center, [])

        self.assertIn(payment.name, str(caught.exception))

    def test_the_single_mutation_dedupe_still_returns_a_live_document(self):
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import _process_single_mutation

        _invoice_mutation, payment_mutation, _doctype, _invoice, payment = self._book_invoice_and_payment()

        doc = _process_single_mutation(payment_mutation, self.company, self.cost_center, [])

        self.assertEqual(doc.name, payment.name)


class TestTheOtherOverwritePathFailsClosed(_OverwriteBase):
    def test_update_existing_imports_cannot_detach_the_payments_of_a_paid_invoice(self):
        """import_manager._update_document also cancels and re-imports. Measured on develop it left the
        payment submitted but unlinked, so the invoice went back to unpaid without any error."""
        from verenigingen.e_boekhouden.utils.import_manager import EBoekhoudenImportManager

        invoice_mutation, payment_mutation, doctype, invoice, payment = self._book_invoice_and_payment()
        manager = EBoekhoudenImportManager.__new__(EBoekhoudenImportManager)  # skip the Settings lookup
        manager.company = self.company
        manager.cost_center = self.cost_center

        with self.assertRaises(frappe.ValidationError) as caught:
            manager._update_document(
                {"doctype": doctype, "name": invoice.name, "mutation_id": invoice_mutation["id"]},
                invoice_mutation,
            )

        self.assertIn(payment.name, str(caught.exception))
        self.assertEqual(
            frappe.get_all("Payment Entry Reference", filters={"parent": payment.name}, pluck="reference_name"),
            [invoice.name],
            "the payment must stay allocated to the invoice",
        )
        self.assertEqual(self._doc("Payment Entry", payment_mutation).docstatus, 1)
        after = self._doc(doctype, invoice_mutation)
        self.assertEqual((after.name, after.docstatus, flt(after.outstanding_amount)), (invoice.name, 1, 0.0))
