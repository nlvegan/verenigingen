"""What happened to the file of a batch, its status and its log are written by the app itself."""

import json
from unittest.mock import patch

import frappe
from frappe.core.doctype.data_import.importer import Importer
from frappe.desk.doctype.bulk_update.bulk_update import submit_cancel_or_update_docs
from frappe.desk.form.save import savedocs

from verenigingen.tests.sepa.test_batch_with_a_file_4918 import BATCH, ROW, BatchWithAFileBase4918
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.utils.status_transition_guard import AUTOMATED_BATCH_PROCESSING, server_context
from verenigingen.utils.validation.iban_validator import normalize_iban
from verenigingen.verenigingen_payments.api.dd_batch_api import apply_conflict_resolutions
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    process_batch,
    sepa_file_was_not_sent,
)
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE

ENDED = ("Cancelled", "Rolled Back")


class TestTheStatusThatEndsABatch(BatchWithAFileBase4918):
    def _status(self, batch):
        return frappe.db.get_value(BATCH, batch.name, "status")

    def test_not_by_a_save(self):
        _chains, draft = self._draft_4918("StatusDraft")
        _chains, with_file, _asked = self._draft_and_file_4918("StatusFile")
        _chains, submitted, _asked = self._draft_and_file_4918("StatusSubmitted")
        self._submit_4918(submitted)
        for batch in (draft, with_file, submitted):
            for status in ENDED:
                for submit in (False, True) if batch is draft else (False,):
                    with self.subTest(batch=batch.name, status=status, submit=submit):
                        doc = self._stored_doc_4918(batch)
                        doc.status = status
                        self._refused_4918(batch, doc.submit if submit else doc.save, status)

    def test_not_by_the_api_for_one_field(self):
        _chains, batch, _asked = self._draft_and_file_4918("StatusApi")
        for status in ENDED:
            self._refused_4918(batch, lambda s=status: frappe.client.set_value(BATCH, batch.name, "status", s))

    def test_not_for_a_new_batch(self):
        (chain,), batch = self._draft_4918("StatusNew")
        frappe.delete_doc(BATCH, batch.name)
        for status in ENDED:
            doc = frappe.new_doc(BATCH).update(
                {"batch_date": batch.batch_date, "batch_description": "new", "status": status}
            )
            doc.append("invoices", self._row_for_4918(chain))
            self._refused_any_4918(doc.insert, status)

    def test_the_actions_themselves(self):
        _chains, batch, _asked = self._draft_and_file_4918("StatusCancel")
        self._submit_4918(batch)
        frappe.get_doc(BATCH, batch.name).cancel()
        self.assertEqual(self._status(batch), "Cancelled")

        _chains, batch, _asked = self._draft_and_file_4918("StatusRollback")
        self._submit_4918(batch)
        self.assertIs(self._rollback_4741(batch.name)["success"], True)
        self.assertEqual(self._status(batch), "Rolled Back")
        frappe.get_doc(BATCH, batch.name).save()  # it already has this status


class TestWhatHappenedToTheFile(BatchWithAFileBase4918):
    """The app records what happened to the file and to each row. A save keeps that."""

    # The fields that the app writes, each with another value.
    OTHER = {
        "status": "Generated",
        "submitted_on": None,
        "sepa_file_generated": 0,
        "sepa_file": None,
        "sepa_message_id": None,
        "sepa_payment_info_id": None,
        "sepa_generation_date": None,
    }

    def _sent(self, *names):
        chains, batch, _asked = self._draft_and_file_4918(*names)
        self._submit_4918(batch)
        process_batch(batch.name)
        return chains, batch

    def _form(self, batch, action, values):
        savedocs(json.dumps({**json.loads(frappe.get_doc(BATCH, batch.name).as_json()), **values}), action)

    def _list(self, batch, values):
        # Mock justified: the list commits, or rolls back everything, for each batch.
        with patch.object(frappe.db, "commit"), patch.object(frappe.db, "rollback"):
            submit_cancel_or_update_docs(BATCH, json.dumps([batch.name]), "update", json.dumps(values))

    def _import(self, batch, values):
        importer = Importer.__new__(Importer)  # without a file: only the step that writes one row of it
        importer.doctype = BATCH
        importer.data_import = frappe._dict(doctype="Data Import", name="test", submit_after_import=0)
        importer._uses_tree_aliases = False
        importer.update_record(frappe._dict(name=batch.name, **values))

    def _routes(self, submitted=True):
        return {
            "set_value": lambda batch, values: frappe.client.set_value(BATCH, batch.name, values),
            "form": lambda batch, values: self._form(batch, "Update" if submitted else "Save", values),
            "list": self._list,
            "import": self._import,
        }

    def _unchanged_after(self, batch, route, values):
        """The list only collects the refusals, so look at what is stored."""
        before = self._in_database_4918(batch)
        frappe.db.savepoint("route")
        try:
            with self.as_role("Verenigingen Staff"):
                route(batch, values)
        except frappe.ValidationError:
            pass
        after = self._in_database_4918(batch)
        frappe.db.rollback(save_point="route")
        self.assertEqual(after, before)

    def test_a_save_keeps_it(self):
        _chains, batch = self._sent("History")
        for name, route in self._routes().items():
            for field, value in self.OTHER.items():
                with self.subTest(route=name, field=field):
                    self._unchanged_after(batch, route, {field: value})
            with self.subTest(route=name, field="all"):
                self._unchanged_after(batch, route, self.OTHER)

    def test_a_save_of_a_draft_keeps_it(self):
        _chains, draft = self._draft_4918("HistoryDraft")
        _chains, with_file, _asked = self._draft_and_file_4918("HistoryFile")
        values = {"status": "Processed", "submitted_on": frappe.utils.now()}
        for batch in (draft, with_file):
            for name, route in self._routes(submitted=False).items():
                for field, value in values.items():
                    with self.subTest(batch=batch.name, route=name, field=field):
                        self._unchanged_after(batch, route, {field: value})

    def test_a_batch_at_the_bank_was_sent(self):
        """It keeps its date, and the button "not sent" is refused."""
        _chains, batch = self._sent("SentStays")
        for name, route in self._routes().items():
            with self.subTest(route=name):
                self._unchanged_after(batch, route, {"submitted_on": None, "status": "Generated"})
        self._refused_4918(batch, lambda: sepa_file_was_not_sent(batch.name, confirmed=1), "submitted to the bank")

    def test_with_a_submit_or_a_cancel(self):
        _chains, draft, _asked = self._draft_and_file_4918("HistorySubmit")
        self._refused_4918(draft, lambda: self._form(draft, "Submit", {"submitted_on": frappe.utils.now()}))
        _chains, batch = self._sent("HistoryCancel")
        doc = frappe.get_doc(BATCH, batch.name)
        doc.submitted_on = None
        self._refused_4918(batch, doc.cancel)

    def test_a_row(self):
        """The app writes the status and the result of a row."""
        left_out = {"status": "Failed", "result_code": ROW_NOT_IN_FILE_CODE}
        (chain,), sent = self._sent("HistoryRow")
        _chains, draft = self._draft_4918("HistoryRowDraft")
        for batch in (sent, draft):
            row = self._row_4741(batch.name, chain if batch is sent else _chains[0]).name
            for values in (left_out, {"status": "Successful"}, {"result_message": "something else"}):

                def with_the_batch(values=values, batch=batch):
                    doc = frappe.get_doc(BATCH, batch.name)
                    doc.invoices[0].update(values)
                    doc.save()

                def on_its_own(values=values, row=row):
                    frappe.get_doc(ROW, row).update(values).save()

                routes = {
                    "batch": with_the_batch,
                    "row": on_its_own,
                    "set_value": lambda values=values, row=row: frappe.client.set_value(ROW, row, values),
                }
                for name, route in routes.items():
                    with self.subTest(batch=batch.name, route=name, values=values):
                        self._unchanged_after(batch, lambda _batch, _values, route=route: route(), values)

    def _conflict_action(self, batch, action, row, chain):
        resolution = {"action": action, "entry_id": row.name, "invoice": chain["invoice"].name}
        answer = apply_conflict_resolutions(batch_id=batch.name, resolutions=[resolution])
        return answer["resolution_results"][0]

    def test_the_list_of_conflicts_changes_only_a_draft_without_a_file(self):
        (chain, _other), with_file, _asked = self._draft_and_file_4918("ConflictFileA", "ConflictFileB")
        (sent_chain, _other), sent = self._sent("ConflictSentA", "ConflictSentB")
        (late_chain, _other), no_file = self._draft_4918("ConflictLateA", "ConflictLateB")
        with patch(XML_GENERATION_4741):
            self._submit_4918(no_file)
        rejected = {"status": "Failed", "result_code": "RJCT", "result_message": "RJCT"}
        for batch, first, answers in (
            (with_file, chain, ({"status": "Pending"},)),
            (sent, sent_chain, (rejected, {"status": "Successful"}, {"status": "Pending"})),
            (no_file, late_chain, (rejected, {"status": "Successful"}, {"status": "Pending"})),
        ):
            row = self._row_4741(batch.name, first)
            # The row already has the details of the mandate, written the same way.
            mandate = frappe.get_doc("SEPA Mandate", first["mandate"].name)
            details = {
                "iban": normalize_iban(mandate.iban),
                "bic": mandate.bic,
                "mandate_sign_date": mandate.sign_date,
            }
            frappe.db.set_value(ROW, row.name, details)
            for answer in answers:
                for action in ("update_mandate", "update_iban", "exclude_entry", "consolidate_entries"):
                    with self.subTest(batch=batch.name, answer=answer, action=action):
                        frappe.db.savepoint("conflict")
                        # Shortcut: what the bank answered, and an older batch with two rows for one invoice.
                        frappe.db.set_value(ROW, row.name, dict(answer))
                        if action == "consolidate_entries":
                            same = ("invoice", "amount", "iban", "mandate_reference")
                            values = frappe.db.get_value(ROW, row.name, same, as_dict=True)
                            frappe.db.set_value(ROW, {"parent": batch.name, "name": ["!=", row.name]}, values)
                        before = self._in_database_4918(batch)
                        result = self._conflict_action(batch, action, row, first)
                        after = self._in_database_4918(batch)
                        frappe.db.rollback(save_point="conflict")
                        self.assertIs(result["success"], False, result)
                        self.assertIn(batch.name, result["message"])
                        self.assertEqual(after, before)

    def test_a_new_batch(self):
        (chain,), batch = self._draft_4918("HistoryNew")
        frappe.delete_doc(BATCH, batch.name)

        def new(row=None, **values):
            doc = frappe.new_doc(BATCH).update(
                {"batch_date": batch.batch_date, "batch_description": "new", **values}
            )
            doc.append("invoices", {**self._row_for_4918(chain), **(row or {})})
            return doc

        for values in (
            {"status": "Submitted"},
            {"status": "Partially Collected"},
            {"submitted_on": frappe.utils.now()},
            {"row": {"status": "Successful"}},
            {"row": {"status": "Failed", "result_code": ROW_NOT_IN_FILE_CODE}},
        ):
            with self.subTest(values=values):
                self._refused_any_4918(new(**values).insert, "by the app|has no SEPA file")
        # The monthly run saves what it could not add to the batch, and only that.
        with server_context(AUTOMATED_BATCH_PROCESSING):
            self._refused_any_4918(new(status="Submitted").insert, "by the app")
            self.assertEqual(new(status="Partially Collected").insert().status, "Partially Collected")

    def test_a_save_that_does_not_change_it(self):
        """The form sends dates as text."""
        _chains, batch = self._sent("HistorySame")
        before = self._in_database_4918(batch)
        self._form(batch, "Update", {"approval_notes": "checked"})
        after = self._in_database_4918(batch)
        self.assertEqual(after[0].pop("approval_notes"), "checked")
        before[0].pop("approval_notes")
        self.assertEqual(after, before)

    def test_a_form_that_was_opened_before_it_was_sent(self):
        """The save asks to reload the page, and the batch goes on."""
        _chains, batch, _asked = self._draft_and_file_4918("HistoryOldForm")
        self._submit_4918(batch)
        form = frappe.get_doc(BATCH, batch.name)
        process_batch(batch.name)
        self._refused_4918(batch, form.save, "Reload the page")
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)


class TestTheLog(BatchWithAFileBase4918):
    def _log(self, batch):
        return frappe.db.get_value(BATCH, batch.name, "batch_log") or ""

    def _with_a_log(self, name):
        chains, batch, _asked = self._draft_and_file_4918(name)
        sepa_file_was_not_sent(batch.name, confirmed=1)
        self.assertIn(batch.sepa_message_id, self._log(batch))
        return chains, batch, self._log(batch)

    def test_a_save_does_not_change_it(self):
        _chains, batch, log = self._with_a_log("LogSave")
        for value in (None, "", "something else", log + "one more line"):
            with self.subTest(value=value):
                doc = self._stored_doc_4918(batch)
                doc.batch_log = value
                doc.batch_description = f"saved with {str(value)[:20]}"
                doc.save()
                self.assertEqual(self._log(batch), log)
                frappe.client.set_value(BATCH, batch.name, "batch_log", value)
                self.assertEqual(self._log(batch), log)
        self.assertIn("saved with", frappe.db.get_value(BATCH, batch.name, "batch_description"))

    def test_a_new_batch_starts_without_one(self):
        (chain,), batch = self._draft_4918("LogNew")
        frappe.delete_doc(BATCH, batch.name)
        doc = frappe.new_doc(BATCH).update(
            {"batch_date": batch.batch_date, "batch_description": "new", "batch_log": "from outside"}
        )
        doc.append("invoices", self._row_for_4918(chain))
        doc.insert()
        self.assertEqual(self._log(doc), "")

    def test_the_app_adds_to_it(self):
        _chains, batch, log = self._with_a_log("LogApp")
        doc = self._stored_doc_4918(batch)
        doc.add_to_batch_log("first line")
        doc.add_to_batch_log("second line")
        doc.validate()  # checked, and saved after that
        doc.save()
        self.assertTrue(self._log(batch).startswith(log))
        doc.add_to_batch_log("third line")
        doc.db_set("batch_log", doc.batch_log)
        doc.add_to_batch_log("last line")
        doc.save()
        doc.save()
        for line in ("first line", "second line", "third line", "last line"):
            self.assertEqual(self._log(batch).count(line), 1, line)

    def test_a_cancel_does_not_change_it(self):
        """The form sends its own copy of the batch for this too."""
        _chains, batch, log = self._with_a_log("LogCancel")
        self._submit_4918(batch)
        doc = self._stored_doc_4918(batch)
        doc.batch_log = "something else"
        doc.cancel()
        self.assertTrue(self._log(batch).startswith(log), self._log(batch))
        self.assertIn("Batch cancelled", self._log(batch))
        self.assertNotIn("something else", self._log(batch))

    def test_the_app_adds_to_what_is_stored(self):
        _chains, batch, log = self._with_a_log("LogBoth")
        doc = self._stored_doc_4918(batch)
        doc.batch_log = "something else"
        doc.add_to_batch_log("from the app")
        doc.save()
        self.assertTrue(self._log(batch).startswith(log))
        self.assertIn("from the app", self._log(batch))
        self.assertNotIn("something else", self._log(batch))
