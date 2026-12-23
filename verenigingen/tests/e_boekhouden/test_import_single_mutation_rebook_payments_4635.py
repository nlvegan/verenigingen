"""Overwriting a paid invoice cancels and re-books its payments, as ONE operation (#4635, step two).

Maintainer ruling 2026-12-22: asked "refuse, or cancel and re-book the payments in one step?" the
answer was "cancel/rebook". Step one refused; this module pins the replacement:

* the overwrite of an invoice settled by importer-created payments cancels them, overwrites the
  invoice from the provider and books each payment again FROM ITS OWN MUTATION as fetched from
  the provider, in one database transaction (no commit inside the unit);
* a failure at ANY step leaves the books exactly as they were (names, docstatus, GL entries,
  payment references, outstanding), and a lock error propagates instead of becoming a result;
* whatever cannot be re-booked (a settler with no mutation to re-import, a payment that also
  settles other invoices, a bank line that is not the importer's, a draft, a credit note, a
  payment the provider no longer returns) still refuses BEFORE anything is touched.

Only the HTTP layer is stubbed (``requests.get`` / ``requests.post``), payloads per the provider's API
description (docs/eboekhouden/api/e-boekhouden-api-v1.json, GET /v1/mutation/{id}); integer mutation
types, no top-level ``amount``, no VAT lines. Faults are injected below ``frappe.db.sql`` with the shared
``driver_fault`` fixture, so nothing in the unit is mocked.

Run with:
    cd /home/frappeuser/frappe-bench && PYTHONPATH=<worktree> bench --site test_site_2 run-tests \
        --app verenigingen --module verenigingen.tests.e_boekhouden.test_import_single_mutation_rebook_payments_4635
"""

import MySQLdb
import frappe
from frappe.utils import add_days, flt, nowdate

from verenigingen.tests.e_boekhouden.test_import_single_mutation_overwrite_payments import (
    AMOUNT,
    INCOME_LEDGER,
    RECEIVABLE_LEDGER,
    SALES_RELATION,
    _OverwriteBase,
)
from verenigingen.tests.e_boekhouden.test_migration_single_mutation_dispatch import BANK_LEDGER
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault

OTHER_SALES_RELATION = 7400503
_EXPECTED_ERROR_LOGS_4635 = (
    "Import Error - Mutation",
    "E-Boekhouden Payment Import",
    "Overwrite of mutation",
    "Failed to delete",
)


def _books_state_4635(company):
    """Everything the overwrite unit can touch, keyed so two snapshots compare exactly: document names,
    docstatus, outstanding, every GL row (name included), payment references and bank-line links."""
    state = {}
    for doctype in ("Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry"):
        fields = ["name", "docstatus", "eboekhouden_mutation_nr"]
        if "Invoice" in doctype:
            fields.append("outstanding_amount")
        state[doctype] = sorted(
            frappe.get_all(doctype, filters={"company": company}, fields=fields, as_list=True)
        )
    state["Bank Transaction"] = sorted(
        frappe.get_all(
            "Bank Transaction",
            filters={"company": company},
            fields=["name", "docstatus", "reference_number", "status"],
            as_list=True,
        )
    )
    state["Bank Transaction Payments"] = sorted(
        frappe.get_all(
            "Bank Transaction Payments",
            fields=["parent", "payment_entry", "allocated_amount"],
            as_list=True,
        )
    )
    state["GL Entry"] = sorted(
        frappe.get_all(
            "GL Entry",
            filters={"company": company},
            fields=["name", "voucher_no", "account", "debit", "credit", "is_cancelled"],
            as_list=True,
        )
    )
    state["Payment Entry Reference"] = sorted(
        frappe.get_all(
            "Payment Entry Reference",
            fields=["parent", "reference_name", "allocated_amount"],
            as_list=True,
        )
    )
    return state


def _delete_of_4635(doctype, name):
    """Driver-fault predicate: the ONE statement that deletes row ``name`` of ``doctype`` (Frappe issues
    ``... WHERE `name`=%(param1)s`` with the name as a bound value). Narrower than a table-wide pattern: a
    delete of any other row of that table cannot satisfy it, so the fault cannot land on a row the test did
    not mean, and no statement text here is a table-wide delete for the #2904 source scan to mistake."""
    statement = f"DELETE FROM `tab{doctype}` WHERE `name`"

    def predicate(text, args):
        bound = args.values() if isinstance(args, dict) else (args or ())
        return text.startswith(statement) and name in bound

    return predicate


class _RebookBase(_OverwriteBase):
    """Scenario builders: an invoice from one mutation, its payments from others, all through the importer."""

    def _create_commit_point_4635(self):
        """The unit under test must be able to restore this state: nothing after it may commit."""
        frappe.db.commit()

    def _book_invoice_with_payments_4635(self, amounts=(AMOUNT,), sales=True):
        if sales:
            invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
            make_payment = self._customer_payment_mutation
            doctype = "Sales Invoice"
        else:
            invoice_mutation = self._purchase_invoice_mutation(f"EBOW-{self._new_id()}")
            make_payment = self._supplier_payment_mutation
            doctype = "Purchase Invoice"
        self.assertTrue(self._import(invoice_mutation)["success"])
        payment_mutations = []
        for amount in amounts:
            payment_mutation = make_payment(invoice_mutation["invoiceNumber"], amount=amount)
            result = self._import(payment_mutation)
            self.assertTrue(result["success"], result)
            payment_mutations.append(payment_mutation)
        invoice = self._doc(doctype, invoice_mutation)
        self.assertEqual(flt(invoice.outstanding_amount), flt(AMOUNT - sum(amounts)), "precondition")
        self._create_commit_point_4635()
        return invoice_mutation, payment_mutations, doctype, invoice

    def _payment_names_4635(self, payment_mutations):
        return {
            str(m["id"]): frappe.db.get_value(
                "Payment Entry", {"eboekhouden_mutation_nr": str(m["id"])}, "name"
            )
            for m in payment_mutations
        }

    def _assert_unrefused_state_unchanged_4635(self, before, message=""):
        after = _books_state_4635(self.company)
        for key in before:
            self.assertEqual(before[key], after[key], f"{key} changed {message}")

    def _assert_rebooked_cleanly_4635(self, invoice_mutation, payment_mutations, doctype, old_names):
        """One live document per mutation, nothing cancelled or draft left behind, GL consistent."""
        invoice = self._doc(doctype, invoice_mutation)
        self.assertEqual(invoice.docstatus, 1)
        self.assertEqual(frappe.db.count(doctype, {"eboekhouden_mutation_nr": str(invoice_mutation["id"])}), 1)
        for payment_mutation in payment_mutations:
            number = str(payment_mutation["id"])
            rows = frappe.get_all(
                "Payment Entry",
                filters={"eboekhouden_mutation_nr": number},
                fields=["name", "docstatus"],
            )
            self.assertEqual([row.docstatus for row in rows], [1], f"mutation {number}: {rows}")
            self.assertEqual(
                frappe.get_all(
                    "Payment Entry Reference", filters={"parent": rows[0].name}, pluck="reference_name"
                ),
                [invoice.name],
                "the re-booked payment must be allocated to the NEW invoice",
            )
            self.assertEqual(
                frappe.db.count("Bank Transaction", {"reference_number": f"EB-{number}"}),
                1,
                "exactly one bank line per payment mutation",
            )
            self.assertEqual(
                frappe.get_all(
                    "Bank Transaction Payments",
                    filters={"parent": frappe.db.get_value("Bank Transaction", {"reference_number": f"EB-{number}"})},
                    pluck="payment_entry",
                ),
                [rows[0].name],
                "the bank line is linked to the re-booked payment",
            )
        live_vouchers = {invoice.name} | {
            frappe.db.get_value("Payment Entry", {"eboekhouden_mutation_nr": str(m["id"])}, "name")
            for m in payment_mutations
        }
        stranded = [
            row
            for row in frappe.get_all(
                "GL Entry",
                filters={"company": self.company, "is_cancelled": 0, "voucher_type": ["in", ("Sales Invoice", "Purchase Invoice", "Payment Entry")]},
                fields=["voucher_type", "voucher_no"],
            )
            if frappe.db.get_value(row.voucher_type, row.voucher_no, "docstatus") != 1
        ]
        self.assertEqual(stranded, [], "live GL rows must belong to existing submitted vouchers")
        account = self.receivable if doctype == "Sales Invoice" else self.payable
        net = sum(
            flt(row.debit) - flt(row.credit)
            for row in frappe.get_all(
                "GL Entry",
                filters={"company": self.company, "is_cancelled": 0, "account": account, "voucher_no": ["in", list(live_vouchers)]},
                fields=["debit", "credit"],
            )
        )
        stale = sum(
            flt(row.debit) - flt(row.credit)
            for row in frappe.get_all(
                "GL Entry",
                filters={"company": self.company, "is_cancelled": 1, "voucher_no": ["in", list(live_vouchers)]},
                fields=["debit", "credit"],
            )
        )
        self.assertAlmostEqual(stale, 0, 2, "ledger rows left by the cancelled documents net to zero")
        expected_open = flt(invoice.outstanding_amount)
        self.assertAlmostEqual(abs(net), expected_open, 2, "GL receivable/payable net equals the invoice outstanding")
        return invoice

    def _second_customer_4635(self):
        return self._party("Customer", "EBOW Customer 2", OTHER_SALES_RELATION)


class TestOverwriteCancelsAndRebooksPayments(_RebookBase):
    """The maintainer's ruling: one operation, invoice paid at the end, one submitted payment per mutation."""

    def test_a_paid_sales_invoice_is_overwritten_and_its_payment_booked_again(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        old = self._payment_names_4635(payment_mutations)

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        new = self._payment_names_4635(payment_mutations)
        number = str(payment_mutations[0]["id"])
        self.assertEqual(
            [
                {key: row[key] for key in ("mutation_id", "cancelled", "rebooked")}
                for row in result["rebooked_payments"]
            ],
            [{"mutation_id": number, "cancelled": old[number], "rebooked": new[number]}],
            "the result must name the old and the new document",
        )
        # Frappe hands a deleted document's number out again, so old and new may carry the same name.
        final = self._assert_rebooked_cleanly_4635(invoice_mutation, payment_mutations, doctype, old)
        self.assertEqual(flt(final.outstanding_amount), 0.0)

    def test_a_paid_purchase_invoice_is_overwritten_and_its_payment_booked_again(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635(
            sales=False
        )
        old = self._payment_names_4635(payment_mutations)

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        self.assertEqual(len(result["rebooked_payments"]), 1)
        final = self._assert_rebooked_cleanly_4635(invoice_mutation, payment_mutations, doctype, old)
        self.assertEqual(flt(final.outstanding_amount), 0.0)

    def test_two_payments_on_one_invoice_are_both_booked_again(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635(
            amounts=(40.0, 60.0)
        )
        old = self._payment_names_4635(payment_mutations)

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        self.assertEqual({row["mutation_id"] for row in result["rebooked_payments"]}, set(old))
        final = self._assert_rebooked_cleanly_4635(invoice_mutation, payment_mutations, doctype, old)
        self.assertEqual(flt(final.outstanding_amount), 0.0)

    def test_the_payment_is_booked_again_from_the_providers_current_data_not_from_the_old_document(self):
        """Mutant guard: re-booking by copying the OLD Payment Entry would keep its posting date."""
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        old = self._payment_names_4635(payment_mutations)
        old_date = frappe.db.get_value("Payment Entry", next(iter(old.values())), "posting_date")
        corrected_date = add_days(nowdate(), -1)
        self.assertNotEqual(str(old_date), corrected_date, "precondition: the provider data must differ")
        payment_mutations[0]["date"] = corrected_date  # the provider corrected the payment's date

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        new_name = self._payment_names_4635(payment_mutations)[str(payment_mutations[0]["id"])]
        self.assertEqual(str(frappe.db.get_value("Payment Entry", new_name, "posting_date")), corrected_date)

    def test_the_whole_unit_commits_once_at_the_end(self):
        """No commit inside the unit (option a): a commit mid-way would defeat every restore below."""
        from unittest.mock import patch

        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635(
            amounts=(40.0, 60.0)
        )

        # Spy only (wraps the real commit): the assertion is about WHEN the unit commits.
        with patch.object(frappe.db, "commit", wraps=frappe.db.commit) as commit_spy:
            result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        self.assertEqual(commit_spy.call_count, 1, "one commit for the whole overwrite unit")

    def test_an_unpaid_invoice_overwrite_is_unchanged(self):
        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation)["success"])

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        self.assertEqual(result.get("rebooked_payments", []), [])


class TestRebookAllocationAgainstTheChangedInvoice(_RebookBase):
    """The provider's invoice may differ from what was paid against: say what happens, never half-book."""

    def test_an_invoice_that_went_up_is_partly_paid_by_the_same_payment(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        invoice_mutation["rows"][0]["amount"] = 150.0

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        final = self._doc(doctype, invoice_mutation)
        self.assertEqual(flt(final.outstanding_amount), 50.0)
        new_name = self._payment_names_4635(payment_mutations)[str(payment_mutations[0]["id"])]
        self.assertEqual(
            frappe.db.get_value("Payment Entry", new_name, ["docstatus", "unallocated_amount"], as_dict=True),
            frappe._dict(docstatus=1, unallocated_amount=0),
        )

    def test_an_invoice_that_went_below_what_was_paid_is_refused_and_everything_restored(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        before = _books_state_4635(self.company)
        invoice_mutation["rows"][0]["amount"] = 80.0  # the payment of 100 would now over-pay it
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertIn("is larger than", result["error"])
        self.assertIn(str(payment_mutations[0]["id"]), result["error"])
        self._assert_unrefused_state_unchanged_4635(before, "after a refused over-payment")

    def test_a_payment_the_provider_detached_from_the_invoice_is_refused_and_everything_restored(self):
        """The booking succeeds but leaves the payment unallocated: the post-check refuses it."""
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        before = _books_state_4635(self.company)
        payment_mutations[0]["invoiceNumber"] = ""
        payment_mutations[0]["rows"][0].pop("invoiceNumber")
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertIn("unallocated", result["error"])
        self._assert_unrefused_state_unchanged_4635(before, "after a payment the provider detached")

    def test_a_changed_party_is_refused_and_everything_restored(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        before = _books_state_4635(self.company)
        self._second_customer_4635()
        invoice_mutation["relationId"] = OTHER_SALES_RELATION  # the invoice now belongs to someone else
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self._assert_unrefused_state_unchanged_4635(before, "after a refused party change")


class TestWhatCannotBeRebookedStillRefusesBeforeAnythingIsTouched(_RebookBase):
    def _assert_refused_4635(self, invoice_mutation, before, *names):
        result = self._import(invoice_mutation, overwrite_existing=True)
        self.assertFalse(result["success"], result)
        self.assertIn("was not overwritten", result["error"])
        self.assertIn("re-import each payment mutation", result["error"])
        for name in names:
            self.assertIn(name, result["error"])
        self._assert_unrefused_state_unchanged_4635(before, "by a refused overwrite")
        return result

    def test_a_payment_made_by_hand_has_no_mutation_to_re_import(self):
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation)["success"])
        invoice = self._doc("Sales Invoice", invoice_mutation)
        payment = get_payment_entry("Sales Invoice", invoice.name, bank_account=self.bank)
        payment.reference_no = "EBOW-HAND"
        payment.reference_date = nowdate()
        payment.insert()
        payment.submit()
        self.addCleanup(self._safe_delete, "Payment Entry", payment.name)
        self._create_commit_point_4635()
        before = _books_state_4635(self.company)

        self._assert_refused_4635(invoice_mutation, before, payment.name)

    def test_a_payment_that_also_settles_another_invoice_is_refused(self):
        first = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        second = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(first)["success"])
        self.assertTrue(self._import(second)["success"])
        payment_mutation = self._customer_payment_mutation(f"{first['invoiceNumber']},{second['invoiceNumber']}")
        payment_mutation["rows"] = [
            {
                "ledgerId": int(RECEIVABLE_LEDGER),
                "amount": AMOUNT,
                "description": "Betaling",
                "invoiceNumber": invoice["invoiceNumber"],
                "relationId": SALES_RELATION,
            }
            for invoice in (first, second)
        ]
        self.assertTrue(self._import(payment_mutation)["success"])
        payment_name = self._payment_names_4635([payment_mutation])[str(payment_mutation["id"])]
        self.assertEqual(
            len(frappe.get_all("Payment Entry Reference", filters={"parent": payment_name})),
            2,
            "precondition: the payment settles both invoices",
        )
        self._create_commit_point_4635()
        before = _books_state_4635(self.company)

        self._assert_refused_4635(first, before, payment_name)

    def test_a_payment_whose_bank_line_is_not_the_importers_is_refused(self):
        """Probe shortcut: the importer's bank line (reference EB-<mutation>) is re-pointed to a statement
        reference with db.set_value, which is what a line imported from a bank statement looks like."""
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        number = str(payment_mutations[0]["id"])
        bank_line = frappe.db.get_value("Bank Transaction", {"reference_number": f"EB-{number}"}, "name")
        self.assertTrue(bank_line, "precondition: the importer booked a bank line")
        frappe.db.set_value("Bank Transaction", bank_line, "reference_number", f"STMT-{number}")
        self._create_commit_point_4635()
        self.addCleanup(frappe.db.set_value, "Bank Transaction", bank_line, "reference_number", f"EB-{number}")
        before = _books_state_4635(self.company)

        self._assert_refused_4635(
            invoice_mutation, before, self._payment_names_4635(payment_mutations)[number], bank_line
        )

    def test_a_credit_note_against_the_invoice_is_refused(self):
        from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation)["success"])
        invoice = self._doc("Sales Invoice", invoice_mutation)
        credit_note = make_sales_return(invoice.name)
        credit_note.eboekhouden_mutation_nr = None  # the return copies the number, which is unique: a staff-made one has none
        credit_note.insert()
        credit_note.submit()
        self.addCleanup(self._safe_delete, "Sales Invoice", credit_note.name)
        self._create_commit_point_4635()
        before = _books_state_4635(self.company)

        self._assert_refused_4635(invoice_mutation, before, credit_note.name)

    def test_a_payment_the_provider_no_longer_returns_is_refused_without_touching_anything(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        before = _books_state_4635(self.company)
        del self.mutations[str(payment_mutations[0]["id"])]  # the provider now answers 404 for the payment

        self._assert_refused_4635(
            invoice_mutation, before, self._payment_names_4635(payment_mutations)[str(payment_mutations[0]["id"])]
        )

    def test_a_payment_mutation_that_is_no_longer_a_payment_is_refused(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        before = _books_state_4635(self.company)
        self.mutations[str(payment_mutations[0]["id"])] = {
            "id": payment_mutations[0]["id"],
            "type": 7,
            "date": nowdate(),
            "description": "EBOW now a memorial",
            "ledgerId": int(BANK_LEDGER),
            "rows": [{"ledgerId": int(INCOME_LEDGER), "amount": AMOUNT, "description": "x"}],
        }

        self._assert_refused_4635(invoice_mutation, before)

    def test_a_payment_that_cannot_be_booked_again_restores_everything(self):
        """The provider still returns the payment but it is not bookable: found INSIDE the unit, so the
        whole overwrite must be undone (not refused up front)."""
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        before = _books_state_4635(self.company)
        payment_mutations[0]["date"] = "2026-13-45"
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertNotIn("could not be completed", result["error"])
        self._assert_unrefused_state_unchanged_4635(before, "after an unbookable payment")


class TestARefusedBookingNeverCommits(_RebookBase):
    """Reviewer finding D1: a payment mutation that books nothing committed inside the unit, so the
    restore found its savepoint gone ("rollback could not be completed") and the old payment was lost."""

    def _empty_payment_mutation_4635(self, mutation_id):
        return {
            "id": mutation_id,
            "type": 3,
            "date": nowdate(),
            "description": "EBOW payment without rows or party",
            "ledgerId": int(BANK_LEDGER),
            "rows": [],
        }

    def test_overwriting_a_payment_with_a_replacement_that_books_nothing_restores_it(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        before = _books_state_4635(self.company)
        number = str(payment_mutations[0]["id"])
        self.mutations[number] = self._empty_payment_mutation_4635(payment_mutations[0]["id"])
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)

        result = self._import(payment_mutations[0], overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertNotIn("could not be completed", result["error"], "the savepoint must still exist")
        self._assert_unrefused_state_unchanged_4635(before, "after a payment that booked nothing")

    def test_a_payment_that_books_nothing_leaves_no_commit_behind_outside_the_overwrite_either(self):
        """Callers outside the overwrite: the handler's None return used to commit what it had written."""
        from unittest.mock import patch

        from verenigingen.e_boekhouden.utils.payment_processing.payment_entry_handler import (
            PaymentEntryHandler,
        )

        mutation = self._empty_payment_mutation_4635(self._new_id())
        handler = PaymentEntryHandler(self.company, self.cost_center)
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)

        # Spy only (wraps the real commit).
        with patch.object(frappe.db, "commit", wraps=frappe.db.commit) as commit_spy:
            booked = handler.process_payment_mutation(mutation)

        self.assertIsNone(booked)
        self.assertEqual(commit_spy.call_count, 0, "a booking that returned nothing must not commit")

    def test_a_payment_that_books_still_commits_outside_the_overwrite(self):
        """Control: the batch path's behaviour for a successful payment is unchanged (it commits)."""
        from unittest.mock import patch

        from verenigingen.e_boekhouden.utils.payment_processing.payment_entry_handler import (
            PaymentEntryHandler,
        )

        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation)["success"])
        payment_mutation = self._customer_payment_mutation(invoice_mutation["invoiceNumber"])
        handler = PaymentEntryHandler(self.company, self.cost_center)

        with patch.object(frappe.db, "commit", wraps=frappe.db.commit) as commit_spy:
            booked = handler.process_payment_mutation(payment_mutation)

        self.assertTrue(booked)
        self.assertEqual(commit_spy.call_count, 1)



class TestTheGatewaySkipNeverLeavesAnOverwrittenDocumentWithoutReplacement(_RebookBase):
    """Step-one review: the "payment gateway adjustment" skip branch deleted the document being overwritten,
    got no replacement and committed. Reached here with the settings the importer reads: a second supplier
    payment on an invoice that is already paid, on the gateway ledger, with the gateway prefix."""

    PREFIX = "GW4635-"

    def _cleanup_gateway_settings_4635(self, previous):
        frappe.db.set_single_value("E-Boekhouden Settings", previous)
        frappe.db.commit()

    def _gateway_scenario_4635(self):
        invoice_number = f"{self.PREFIX}{self._new_id()}"
        invoice_mutation = self._purchase_invoice_mutation(invoice_number)
        self.assertTrue(self._import(invoice_mutation)["success"])
        first = self._supplier_payment_mutation(invoice_number)
        self.assertTrue(self._import(first)["success"])
        second = self._supplier_payment_mutation("", amount=30.0)  # no invoice yet: booked unallocated
        second["rows"][0].pop("invoiceNumber")
        booked = self._import(second)
        self.assertTrue(booked["success"], booked)
        second["invoiceNumber"] = invoice_number  # the provider now ties it to the invoice that is already paid
        previous = {
            field: frappe.db.get_single_value("E-Boekhouden Settings", field)
            for field in ("payment_gateway_virtual_account", "payment_gateway_invoice_prefix")
        }
        self.addCleanup(self._cleanup_gateway_settings_4635, previous)
        frappe.db.set_single_value(
            "E-Boekhouden Settings",
            {"payment_gateway_virtual_account": self.bank, "payment_gateway_invoice_prefix": self.PREFIX},
        )
        return second

    def test_overwriting_a_payment_the_gateway_logic_would_skip_keeps_the_document(self):
        second = self._gateway_scenario_4635()
        self._create_commit_point_4635()
        before = _books_state_4635(self.company)

        result = self._import(second, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertIn("payment gateway adjustment", result["error"])
        self._assert_unrefused_state_unchanged_4635(before, "by an overwrite that would be skipped")

    def test_without_an_existing_document_the_gateway_skip_is_still_a_success(self):
        """Control: the skip itself is unchanged when there is nothing to replace."""
        second = self._gateway_scenario_4635()
        for name in frappe.get_all("Payment Entry", filters={"eboekhouden_mutation_nr": str(second["id"])}, pluck="name"):
            self._safe_delete("Payment Entry", name)

        result = self._import(second, overwrite_existing=False)

        self.assertTrue(result["success"], result)
        self.assertTrue(result.get("skipped"))


# Each fault lands on the first matching write AFTER the step it is named for. ``describe`` is what is
# already done when it fires.
_FAULTS_4635 = {
    "payments_cancelled_invoice_delete": (
        ("delete", "Sales Invoice"),
        0,
        "both payments and the invoice are cancelled; the invoice delete fails",
    ),
    "invoice_deleted_before_reimport": (
        "INSERT INTO `tabSales Invoice`",
        0,
        "payments cancelled, invoice deleted; the replacement invoice cannot be inserted",
    ),
    "invoice_reimported_before_first_payment": (
        "INSERT INTO `tabPayment Entry`",
        0,
        "new invoice booked; the first payment cannot be booked again",
    ),
    "first_payment_rebooked_before_second": (
        "INSERT INTO `tabPayment Entry`",
        1,
        "new invoice and payment 1 booked; payment 2 cannot be booked",
    ),
    "second_payment_submit": (
        "INSERT INTO `tabGL Entry`",
        None,  # latch, see _fault_4635
        "new invoice, payment 1 and payment 2's insert done; payment 2's submit fails",
    ),
}


class TestEveryStepOfTheUnitFailsClosed(_RebookBase):
    """The forced-failure table: a fault at every step leaves the books as they were."""

    def _scenario_4635(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635(
            amounts=(40.0, 60.0)
        )
        self._invoice_name_4635 = invoice.name
        return invoice_mutation, payment_mutations, _books_state_4635(self.company)

    def _fault_4635(self, step, code, persistent=False, **extra):
        match, skip, _ = _FAULTS_4635[step]
        if isinstance(match, tuple):  # ("delete", doctype): the delete of the invoice this scenario booked
            return driver_fault(
                code,
                predicate=_delete_of_4635(match[1], self._invoice_name_4635),
                write_only=True,
                skip=skip,
                persistent=persistent,
                **extra,
            )
        if skip is None:  # fire on the first ledger insert after the SECOND payment was inserted
            seen = {"payments": 0}

            def latch(text, args):
                if text.startswith("INSERT INTO `tabPayment Entry`"):
                    seen["payments"] += 1
                return seen["payments"] >= 2 and text.startswith("INSERT INTO `tabGL Entry`")

            return driver_fault(code, predicate=latch, write_only=True, persistent=persistent, **extra)
        return driver_fault(code, match=match, write_only=True, skip=skip, persistent=persistent, **extra)

    def _run_soft_4635(self, step):
        invoice_mutation, payment_mutations, before = self._scenario_4635()
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)
        # Persistent: the importer retries a failed new-processor booking through the legacy path, which
        # would otherwise get past a one-shot fault and succeed.
        with self._fault_4635(
            step, 1064, persistent=True, error_class=MySQLdb.ProgrammingError
        ) as fired:
            result = self._import(invoice_mutation, overwrite_existing=True)
        self.assertTrue(fired, f"the fault for {step} never fired")
        self.assertFalse(result["success"], result)
        self.assertNotIn("could not be completed", result["error"])
        self._assert_unrefused_state_unchanged_4635(before, f"after a failure at {step}")
        return invoice_mutation, payment_mutations

    def test_failure_after_the_payments_are_cancelled(self):
        self._run_soft_4635("payments_cancelled_invoice_delete")

    def test_failure_after_the_invoice_is_deleted(self):
        self._run_soft_4635("invoice_deleted_before_reimport")

    def test_failure_after_the_invoice_is_reimported(self):
        self._run_soft_4635("invoice_reimported_before_first_payment")

    def test_failure_after_payment_one_is_booked_and_before_payment_two(self):
        self._run_soft_4635("first_payment_rebooked_before_second")

    def test_failure_while_the_last_payment_is_submitted(self):
        self._run_soft_4635("second_payment_submit")

    def test_a_rerun_after_a_failed_overwrite_completes_it(self):
        invoice_mutation, payment_mutations = self._run_soft_4635("first_payment_rebooked_before_second")

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        self.assertEqual(len(result["rebooked_payments"]), 2)
        self._assert_rebooked_cleanly_4635(invoice_mutation, payment_mutations, "Sales Invoice", {})

    def _run_lock_4635(self, step, code, error_class):
        invoice_mutation, payment_mutations, before = self._scenario_4635()
        extra = {"rollback_sql": "ROLLBACK"} if code == 1213 else {}
        with self._fault_4635(step, code, **extra) as fired:
            with self.assertRaises(error_class):
                self._import(invoice_mutation, overwrite_existing=True)
        self.assertTrue(fired, f"the fault for {step} never fired")
        # The request layer rolls the transaction back when the error reaches it; a commit inside the
        # unit would make this a no-op and the comparison below would fail.
        frappe.db.rollback()
        self._assert_unrefused_state_unchanged_4635(before, f"after a lock error {code} at {step}")

    def test_a_lock_wait_timeout_while_the_invoice_is_deleted_propagates_and_restores(self):
        self._run_lock_4635("payments_cancelled_invoice_delete", 1205, frappe.QueryTimeoutError)

    def test_a_lock_wait_timeout_between_the_payments_propagates_and_restores(self):
        self._run_lock_4635("first_payment_rebooked_before_second", 1205, frappe.QueryTimeoutError)

    def test_a_deadlock_while_the_invoice_is_reimported_propagates_and_restores(self):
        self._run_lock_4635("invoice_deleted_before_reimport", 1213, frappe.QueryDeadlockError)

    def test_a_deadlock_between_the_payments_propagates_and_restores(self):
        self._run_lock_4635("first_payment_rebooked_before_second", 1213, frappe.QueryDeadlockError)
