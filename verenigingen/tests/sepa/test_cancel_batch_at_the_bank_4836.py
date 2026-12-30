"""Cancelling a Direct Debit Batch that the bank may still collect (#4836).

A cancelled batch lets its invoices go, so they can go in a second file. With a file, cancelling is refused
until a treasurer confirms that the bank will not collect it. The files are made by the real generator.
"""

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.desk.doctype.bulk_update.bulk_update import submit_cancel_or_update_docs
from frappe.desk.form.linked_with import cancel_all_linked_docs
from frappe.desk.form.save import cancel as cancel_on_the_form
from frappe.utils import today

from verenigingen.tests.sepa.test_batch_with_a_file_4918 import BATCH, BUTTON, BatchWithAFileBase4918
from verenigingen.tests.support.attr_patching import patch_db_attr
from verenigingen.verenigingen_payments.api.sepa_batch_ui import get_open_batch_holders
from verenigingen.verenigingen_payments.doctype.direct_debit_batch import direct_debit_batch
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    process_batch,
    sepa_file_was_not_sent,
)
from verenigingen.verenigingen_payments.services.batch_processing_service import batch_processing_service
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import SEPAXMLAdapter
from verenigingen.verenigingen_payments.utils.sepa_conflict_detector import SEPAConflictDetector
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id
from verenigingen.verenigingen_payments.utils.sepa_race_condition_manager import (
    SEPABatchRaceConditionManager,
)

REFUSED = "the bank may collect it"
PROCESS_THE_RETURN = "process the return"


def confirm_4836(batch_name, **kwargs):
    return direct_debit_batch.cancel_batch_not_collected(batch_name, **{"confirmed": 1, **kwargs})


class CancelBase4836(BatchWithAFileBase4918):
    def _with_a_file_4836(self, name, to_the_bank=False):
        """(chain, submitted batch, what its file asks). Without ``to_the_bank``, nobody pressed the button."""
        (chain,), batch, asked = self._draft_and_file_4918(name)
        self._submit_4918(batch)
        if to_the_bank:
            process_batch(batch.name)
        return chain, self._stored_doc_4918(batch), asked

    def _state_4836(self, batch):
        return frappe.db.get_value(BATCH, batch.name, ["docstatus", "status"])

    def _second_file_4836(self, chain):
        """What the file of a new batch with the same invoice asks."""
        other = self._another_batch_4741(chain, 25, submit=False)
        return self._generate_4741(other.name)


class TestCancelIsRefused4836(CancelBase4836):
    def test_a_member_is_not_debited_twice(self):
        """The issue: A is at the bank and is cancelled, then B asks for the same invoice."""
        for to_the_bank in (True, False):
            with self.subTest(to_the_bank=to_the_bank):
                chain, first, asked = self._with_a_file_4836(f"Twice{to_the_bank}", to_the_bank)
                self.assertEqual(asked, ("25.00", {build_end_to_end_id(chain["invoice"].name): "25.00"}))
                message = self._refused_4918(first, self._stored_doc_4918(first).cancel, REFUSED)
                self.assertEqual(BUTTON in message, not to_the_bank)  # that button is gone after the submit
                with self.assertRaisesRegex(frappe.ValidationError, first.name):
                    self._another_batch_4741(chain, 25, submit=False)

    def test_every_route(self):
        chain, batch, _asked = self._with_a_file_4836("Routes", to_the_bank=True)

        def rest_save():
            doc = frappe.get_doc(BATCH, batch.name).as_dict()
            doc["docstatus"] = 2
            frappe.client.save(frappe.as_json(doc))

        def with_the_invoice():
            """Cancel on the invoice, and then "Cancel All"."""
            cancel_all_linked_docs(
                docs=[{"doctype": BATCH, "name": batch.name, "docstatus": 1}],
                root_doctype="Sales Invoice",
                root_name=chain["invoice"].name,
            )

        routes = {
            "form": lambda: cancel_on_the_form(BATCH, batch.name),
            "api": lambda: frappe.client.cancel(BATCH, batch.name),
            "rest": rest_save,
            "with the invoice": with_the_invoice,
        }
        for name, route in routes.items():
            with self.subTest(route=name):
                self._refused_4918(batch, route, REFUSED)

    def test_the_list_view(self):
        """It goes on with the next batch, and names the ones that it could not cancel."""
        self.expectErrorLog("Bulk action failed")
        _chain, with_file, _asked = self._with_a_file_4836("ListFile")
        _chains, draft = self._draft_4918("ListFree")
        free = self._submitted_without_a_file_4836(draft)
        # The refusal comes before anything is written, so there is nothing to roll back.
        with patch_db_attr("commit", lambda *a, **k: None), patch_db_attr("rollback", lambda *a, **k: None):
            failed = submit_cancel_or_update_docs(BATCH, [with_file.name, free.name], "cancel")
        self.assertEqual(failed, [with_file.name])
        self.assertEqual(self._state_4836(with_file)[0], 1)
        self.assertEqual(self._state_4836(free), (2, "Cancelled"))

    def _submitted_without_a_file_4836(self, batch):
        self._submit_4918(batch)
        if frappe.db.get_value(BATCH, batch.name, "sepa_file_generated"):  # the submit makes it
            sepa_file_was_not_sent(batch.name, confirmed=1)
        return self._stored_doc_4918(batch)

    def test_what_a_client_sends_is_not_a_confirmation(self):
        _chain, batch, _asked = self._with_a_file_4836("Forged")
        for forged in (
            {"confirmed": 1, "_confirmed": 1, "_not_collected": 1},
            {"flags": {"ignore_validate": 1}},
            {"flags": {"confirmed": 1, "status_flows": [f"direct_debit_not_collected:{batch.name}"]}},
        ):
            with self.subTest(forged=list(forged)):
                doc = frappe.get_doc(BATCH, batch.name).as_dict()
                doc.update(docstatus=2, **forged)
                self._refused_4918(batch, lambda doc=doc: frappe.client.save(frappe.as_json(doc)), REFUSED)

    def test_a_status_that_frees_the_invoices_cannot_be_typed(self):
        """``status`` may change after a submit, and a batch with status Cancelled holds no invoices."""
        _chain, submitted, _asked = self._with_a_file_4836("TypedSubmitted", to_the_bank=True)
        _chains, draft, _asked = self._draft_and_file_4918("TypedDraft")
        for batch in (submitted, draft):
            for status in ("Cancelled", "Rolled Back"):
                with self.subTest(batch=batch.docstatus, status=status):
                    self._refused_4918(
                        batch, lambda: frappe.client.set_value(BATCH, batch.name, "status", status), status
                    )

    def test_a_new_batch_cannot_start_with_such_a_status(self):
        """Such a batch gets a file and holds no invoices, so a second file could ask for them."""
        chain = self._chain_4741("NewStatus")
        draft = self._another_batch_4741(chain, 25, submit=False)
        payload = frappe.copy_doc(draft).as_dict()
        frappe.delete_doc(BATCH, draft.name)
        for status in ("Cancelled", "Rolled Back"):
            with self.subTest(status=status), self.as_role("Verenigingen Staff"):
                with self.assertRaisesRegex(frappe.ValidationError, f"cannot start with the status {status}"):
                    frappe.client.insert({**payload, "status": status})
        with self.as_role("Verenigingen Staff"):
            self.assertEqual(frappe.client.insert({**payload, "status": "Draft"}).status, "Draft")

    # MariaDB reads all of these as the real status, and Python reads none of them so.
    ALMOST = ("Cancelled ", "cancelled", " Cancelled", "ROLLED BACK", "Rolled Back  ", "C\u00e1ncelled")

    @contextmanager
    def _import_4836(self, importing):
        """Frappe skips its own check of the options during an import."""
        with patch.dict(frappe.flags, {"in_import": importing}):
            yield

    def test_a_status_that_is_almost_an_option(self):
        _chain, submitted, _asked = self._with_a_file_4836("AlmostSubmitted", to_the_bank=True)
        _chains, draft, _asked = self._draft_and_file_4918("AlmostDraft")
        for importing in (False, True):
            for batch in (submitted, draft):
                for status in self.ALMOST:
                    with self.subTest(status=status, docstatus=batch.docstatus, importing=importing):
                        with self._import_4836(importing):
                            self._refused_4918(
                                batch, lambda: frappe.client.set_value(BATCH, batch.name, "status", status)
                            )

    def _new_batch_4836(self, name):
        """(chain, what a client sends for a new batch with one row)."""
        chain = self._chain_4741(name)
        draft = self._another_batch_4741(chain, 25, submit=False)
        payload = frappe.copy_doc(draft).as_dict()
        frappe.delete_doc(BATCH, draft.name)
        return chain, payload

    def test_a_new_batch_with_a_status_that_is_almost_an_option(self):
        _chain, payload = self._new_batch_4836("AlmostNew")
        for importing in (False, True):
            for status in (*self.ALMOST, "Unknown"):
                with self.subTest(status=status, importing=importing), self._import_4836(importing):
                    self._refused_any_4918(
                        lambda: frappe.client.insert({**payload, "status": status}), "status"
                    )

    def test_a_row_does_not_start_with_an_answer_of_the_bank(self):
        """Such a row does not hold its invoice, and the file would still ask for it."""
        _chain, payload = self._new_batch_4836("RowAnswer")
        for status, code in (
            ("Failed", "RETURNED"),
            ("Failed", "returned"),
            ("failed", "RETURNED "),
            ("Failed", "NOT_IN_FILE"),
            ("Failed ", "not_in_file"),
            ("Unknown", None),
        ):
            for importing in (False, True):
                with self.subTest(status=status, code=code, importing=importing), self._import_4836(importing):
                    row = {**payload["invoices"][0], "status": status, "result_code": code}
                    self._refused_any_4918(
                        lambda: frappe.client.insert({**payload, "invoices": [row]}), "status"
                    )

    def test_a_row_of_a_draft_does_not_get_an_answer_by_a_save(self):
        _chains, draft = self._draft_4918("RowSaved")
        for values in ({"status": "Failed", "result_code": "RETURNED"}, {"status": "failed"}):
            with self.subTest(values=values):

                def save():
                    doc = frappe.get_doc(BATCH, draft.name)
                    doc.invoices[0].update(values)
                    doc.save()

                def save_the_row():
                    row = frappe.get_doc("Direct Debit Batch Invoice", draft.invoices[0].name)
                    row.update(values)
                    row.save()

                for route in (save, save_the_row):
                    self._refused_any_4918(route, "status")

    def test_a_status_cannot_be_emptied(self):
        """The database compares nothing with an empty status, so such a batch would hold no invoices."""
        _chain, submitted, _asked = self._with_a_file_4836("EmptySubmitted", to_the_bank=True)
        _chains, draft, _asked = self._draft_and_file_4918("EmptyDraft")
        # Other checks already refuse any change to the rows of the first two.
        _chains, without_file = self._draft_4918("EmptyRow")

        def save(batch, status):
            frappe.client.save(frappe.as_json({**frappe.get_doc(BATCH, batch.name).as_dict(), "status": status}))

        def save_the_rows(batch, status):
            doc = frappe.get_doc(BATCH, batch.name).as_dict()
            for row in doc["invoices"]:
                row["status"] = status
            frappe.client.save(frappe.as_json(doc))

        def save_one_row(batch, status):
            row = frappe.get_doc("Direct Debit Batch Invoice", batch.invoices[0].name)
            row.status = status
            row.save()

        for importing in (False, True):
            for batch, route in (
                (submitted, save),
                (draft, save),
                (without_file, save),
                (without_file, save_the_rows),
                (without_file, save_one_row),
            ):
                for status in (None, ""):
                    with self.subTest(
                        route=route.__name__, status=status, batch=batch.name, importing=importing
                    ):
                        with self._import_4836(importing):
                            self._refused_4918(batch, lambda: route(batch, status), "cannot be empty")

    def test_a_new_batch_without_a_status_gets_the_default(self):
        for importing in (False, True):
            for status in (None, ""):
                with self.subTest(status=status, importing=importing), self._import_4836(importing):
                    _chain, payload = self._new_batch_4836(f"NoStatus{importing}{status}")
                    row = {**payload["invoices"][0], "status": status}
                    new = frappe.client.insert({**payload, "status": status, "invoices": [row]})
                    stored = self._stored_doc_4918(new)
                    self.assertEqual((stored.status, stored.invoices[0].status), ("Draft", "Pending"))

    def test_a_batch_without_a_status_in_the_database_holds_its_invoices(self):
        """It cannot get so by a save any more; an old one, or one changed in the database, can be so."""
        chain, batch, _asked = self._with_a_file_4836("StoredEmpty", to_the_bank=True)
        invoice, row = chain["invoice"].name, batch.invoices[0].name
        states = [
            (batch_status, "Pending", None) for batch_status in (None, "")
        ] + [("Submitted", None, None), ("Submitted", "", None), ("Submitted", "Failed", None)]
        for batch_status, row_status, code in states:
            frappe.db.set_value(BATCH, batch.name, "status", batch_status)
            frappe.db.set_value(
                "Direct Debit Batch Invoice", row, {"status": row_status, "result_code": code}
            )
            with self.subTest(batch=batch_status, row=row_status):
                self.assertIn(batch.name, [h.parent for h in get_open_batch_holders([invoice])])
                self.assertEqual(
                    SEPAXMLAdapter._other_files_asking([invoice], "another batch"), {invoice: batch.name}
                )
                conflicts = SEPAConflictDetector()._detect_cross_batch_conflicts([{"invoice": invoice}])
                self.assertIn("cross_batch_conflict", [c.conflict_type for c in conflicts])
                found = SEPABatchRaceConditionManager()._detect_batch_conflicts([invoice], {})
                self.assertIn(invoice, " ".join(found["conflicts"]))
                with self.assertRaisesRegex(frappe.ValidationError, batch.name):
                    self._another_batch_4741(chain, 25, submit=False)

    def test_a_batch_without_a_file_cancels_as_before(self):
        chains, draft = self._draft_4918("NoFile")
        batch = self._submitted_without_a_file_4836(draft)
        batch.cancel()
        self.assertEqual(self._state_4836(batch), (2, "Cancelled"))
        self.assertEqual(self._second_file_4836(chains[0])[0], "25.00")

    def test_an_old_batch_that_was_sent_without_the_mark_of_a_file(self):
        _chains, draft = self._draft_4918("OldSent")
        batch = self._submitted_without_a_file_4836(draft)
        frappe.db.set_value(BATCH, batch.name, "submitted_on", today())
        self._refused_4918(batch, self._stored_doc_4918(batch).cancel, REFUSED)

    def test_a_rolled_back_batch_holds_nothing_any_more(self):
        chain, batch, _asked = self._with_a_file_4836("RolledBack", to_the_bank=True)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertIs(self._rollback_4741(batch.name)["success"], True)
        self._stored_doc_4918(batch).cancel()
        self.assertEqual(self._state_4836(batch), (2, "Cancelled"))


class TestConfirmed4836(CancelBase4836):
    def test_the_bank_will_not_collect_it(self):
        for to_the_bank in (True, False):
            with self.subTest(to_the_bank=to_the_bank):
                chain, batch, _asked = self._with_a_file_4836(f"Confirmed{to_the_bank}", to_the_bank)
                confirm_4836(batch.name)
                self.assertEqual(self._state_4836(batch), (2, "Cancelled"))
                log = frappe.db.get_value(BATCH, batch.name, "batch_log").splitlines()
                (line,) = [line for line in log if "will not collect" in line]
                self.assertRegex(line, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d: ")
                for fact in (frappe.session.user, batch.sepa_message_id):
                    self.assertIn(fact, line)
                self.assertIn("Batch cancelled", log[-1])
                self.assertEqual(self._second_file_4836(chain)[0], "25.00")

    def test_the_confirmation_is_for_one_batch_and_one_time(self):
        _chain, first, _asked = self._with_a_file_4836("OnceA")
        _chain, second, _asked = self._with_a_file_4836("OnceB")
        confirm_4836(first.name)
        self._refused_4918(second, self._stored_doc_4918(second).cancel, REFUSED)

    def test_it_asks_for_a_confirmation(self):
        _chain, batch, _asked = self._with_a_file_4836("Ask")
        for confirmed in (0, "0", ""):
            self._refused_4918(batch, lambda: confirm_4836(batch.name, confirmed=confirmed), "confirm")

    def test_who_may_confirm(self):
        _chain, batch, _asked = self._with_a_file_4836("Who")
        before = self._in_database_4918(batch)
        for role in ("Verenigingen Staff", "Verenigingen Member"):
            with self.subTest(role=role), self.as_role(role), self.assertRaises(frappe.PermissionError):
                confirm_4836(batch.name)
        self.assertEqual(self._in_database_4918(batch), before)

    def test_not_for_a_draft_or_a_cancelled_batch(self):
        _chains, draft, _asked = self._draft_and_file_4918("DraftConfirm")
        self._refused_4918(draft, lambda: confirm_4836(draft.name), "not submitted")
        _chain, batch, _asked = self._with_a_file_4836("CancelledConfirm")
        confirm_4836(batch.name)
        self._refused_4918(batch, lambda: confirm_4836(batch.name), "not submitted")


class TestTheBankUsedTheFile4836(CancelBase4836):
    def test_the_way_is_the_return_and_not_a_cancel(self):
        def paid(chain, batch):
            self.assertEqual(mark_invoices_as_paid(batch.name), 1)

        def returned(chain, batch):
            paid(chain, batch)
            self.assertEqual(self._return_4741(chain, 25.0)["status"], "processed")

        def booked_by_hand(chain, batch):
            self._booked_by_hand_4918(chain, batch)

        for what in (paid, returned, booked_by_hand):
            with self.subTest(what=what.__name__):
                chain, batch, _asked = self._with_a_file_4836(what.__name__.title(), to_the_bank=True)
                what(chain, batch)
                # Without its own links, as "Cancel All" does after it cancelled the payments.
                for action in (self._stored_doc_4918(batch).cancel, lambda: confirm_4836(batch.name)):
                    message = self._refused_4918(batch, action, PROCESS_THE_RETURN)
                    self.assertNotIn(REFUSED, message)

    def test_after_the_return_the_invoice_goes_in_a_new_batch(self):
        chain, batch, _asked = self._with_a_file_4836("ReturnedAgain", to_the_bank=True)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertEqual(self._return_4741(chain, 25.0)["status"], "processed")
        self.assertEqual(self._second_file_4836(chain)[0], "25.00")
        self.assertEqual(self._state_4836(batch)[0], 1)


class TestTheBookingFailed4836(CancelBase4836):
    """ "Mark as Processed" could not book the payment, so nothing says that the bank collected."""

    def _booking_fails_4836(self, batch, *failing):
        self.expectErrorLog("SEPA Direct Debit Payment Error")
        book = batch_processing_service._create_payment_entry_for_invoice

        def booking(invoice, **kwargs):
            if invoice.name in failing:
                frappe.throw("The period is closed")
            return book(invoice=invoice, **kwargs)

        with patch.object(batch_processing_service, "_create_payment_entry_for_invoice", booking):
            return mark_invoices_as_paid(batch.name)

    def _one_4836(self, name, to_the_bank=True):
        chain, batch, _asked = self._with_a_file_4836(name, to_the_bank)
        self.assertEqual(self._booking_fails_4836(batch, chain["invoice"].name), 0)
        self.assertEqual(self._state_4836(batch), (1, "Failed"))
        return chain, batch

    def test_the_message_says_what_happened(self):
        for to_the_bank in (True, False):
            with self.subTest(to_the_bank=to_the_bank):
                _chain, batch = self._one_4836(f"Message{to_the_bank}", to_the_bank)
                message = self._refused_4918(batch, self._stored_doc_4918(batch).cancel, REFUSED)
                self.assertIn("could not be booked", message)
                self.assertIn("Mark as Processed", message)
                self.assertNotIn(PROCESS_THE_RETURN, message)
                self.assertNotIn(BUTTON, message)  # refused after a booking, also one that failed

    def test_the_bank_did_collect_so_book_it_again(self):
        chain, batch = self._one_4836("BookAgain")
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertEqual(self._state_4836(batch), (1, "Processed"))
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))

    def test_the_bank_did_not_collect_so_confirm(self):
        chain, batch = self._one_4836("NotCollected")
        confirm_4836(batch.name)
        self.assertEqual(self._state_4836(batch), (2, "Cancelled"))
        self.assertEqual(self._second_file_4836(chain)[0], "25.00")

    def test_another_row_was_booked(self):
        chains, batch, _asked = self._draft_and_file_4918("FailedOne", "BookedOne")
        self._submit_4918(batch)
        process_batch(batch.name)
        self.assertEqual(self._booking_fails_4836(batch, chains[0]["invoice"].name), 1)
        for action in (self._stored_doc_4918(batch).cancel, lambda: confirm_4836(batch.name)):
            self._refused_4918(batch, action, PROCESS_THE_RETURN)

    def test_another_row_was_returned(self):
        """ "Mark as Processed" would book the returned row again (#4717), so the way is by hand."""
        chains, batch, _asked = self._draft_and_file_4918("FailedToo", "ReturnedToo")
        self._submit_4918(batch)
        process_batch(batch.name)
        self.assertEqual(self._booking_fails_4836(batch, chains[0]["invoice"].name), 1)
        self.assertEqual(self._return_4741(chains[1], 25.0)["status"], "processed")
        message = self._refused_4918(batch, self._stored_doc_4918(batch).cancel, "by hand", "'SEPA Batch'")
        self.assertNotIn("Mark as Processed", message)

        # The advice works, and only the returned invoice can go in a new batch.
        self._booked_by_hand_4918(chains[0], batch)
        self.assertEqual(self._invoice_state_4741(chains[0]), ("Paid", 0.0))
        self.assertEqual(self._second_file_4836(chains[1])[0], "25.00")


class TestNoFileForACancelledBatch4836(CancelBase4836):
    def test_with_and_without_an_earlier_file(self):
        _chain, with_file, _asked = self._with_a_file_4836("CancelledFile")
        confirm_4836(with_file.name)
        _chains, discarded = self._draft_4918("DiscardedFile")
        frappe.get_doc(BATCH, discarded.name).discard()
        for batch in (with_file, discarded):
            with self.subTest(batch=batch.name):
                self._refused_4918(batch, lambda: self._generate_4741(batch.name), "is cancelled")
