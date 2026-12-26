"""Round 2 of the cancel-and-re-book review (#4635): what the first module left unpinned.

* the flag that stops atomic operations committing inside an overwrite is unset again after every exit;
* the re-booked payment follows the provider's AMOUNT and PARTY, not only its date;
* staff are TOLD when the re-booked payment differs from the old one or the invoice ends up with an
  outstanding amount it did not have;
* an over-payment is refused with a message that says so;
* the hand-made-payment refusal, the setting-off run of the cancel step, and a provider that goes
  down half way through the plan.

Same stubs and fault injection as ``test_import_single_mutation_rebook_payments_4635``.

Run with:
    cd /home/frappeuser/frappe-bench && PYTHONPATH=<worktree> bench --site test_site_2 run-tests \
        --app verenigingen --module verenigingen.tests.e_boekhouden.test_import_single_mutation_rebook_round2_4635
"""

import threading
import unittest

import MySQLdb
import frappe
from frappe.utils import add_days, flt, nowdate

from verenigingen.e_boekhouden.utils.security_helper import DEFER_COMMIT_FLAG
from verenigingen.tests.e_boekhouden.test_import_single_mutation_rebook_payments_4635 import (
    _EXPECTED_ERROR_LOGS_4635,
    OTHER_SALES_RELATION,
    _books_state_4635,
    _RebookBase,
)
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.singleton_backup import committing_singleton_backup


class TestTheDeferCommitFlagIsRestored(_RebookBase):
    """If the flag stayed set, every later import in the same worker would silently stop committing."""

    def _assert_a_later_import_commits_4635(self):
        from unittest.mock import patch

        self.assertIsNone(frappe.flags.get(DEFER_COMMIT_FLAG), "the flag must be gone after the overwrite")
        from verenigingen.e_boekhouden.utils.overwrite_rebook import _hold_state

        self.assertIsNone(_hold_state(), "no link-cleanup hold may outlive the overwrite")
        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation)["success"])
        payment_mutation = self._customer_payment_mutation(invoice_mutation["invoiceNumber"])
        # Spy only (wraps the real commit): one commit inside the payment booking, one at the end.
        with patch.object(frappe.db, "commit", wraps=frappe.db.commit) as commit_spy:
            self.assertTrue(self._import(payment_mutation)["success"])
        self.assertEqual(commit_spy.call_count, 2, "a normal payment import commits twice")

    def test_after_a_failed_overwrite(self):
        invoice_mutation, _payments, _doctype, _invoice = self._book_invoice_with_payments_4635(
            amounts=(40.0, 60.0)
        )
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)
        with driver_fault(
            1064,
            match="INSERT INTO `tabPayment Entry`",
            write_only=True,
            skip=1,
            persistent=True,
            error_class=MySQLdb.ProgrammingError,
        ) as fired:
            result = self._import(invoice_mutation, overwrite_existing=True)
        self.assertTrue(fired)
        self.assertFalse(result["success"], result)

        self._assert_a_later_import_commits_4635()

    def test_after_a_lock_wait_timeout(self):
        invoice_mutation, _payments, _doctype, _invoice = self._book_invoice_with_payments_4635(
            amounts=(40.0, 60.0)
        )
        with driver_fault(1205, match="INSERT INTO `tabPayment Entry`", write_only=True, skip=1) as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                self._import(invoice_mutation, overwrite_existing=True)
        self.assertTrue(fired)
        frappe.db.rollback()  # what the request layer does with the propagated error

        self._assert_a_later_import_commits_4635()

    def test_after_a_deadlock(self):
        invoice_mutation, _payments, _doctype, _invoice = self._book_invoice_with_payments_4635(
            amounts=(40.0, 60.0)
        )
        with driver_fault(
            1213,
            match="INSERT INTO `tabPayment Entry`",
            write_only=True,
            skip=1,
            rollback_sql="ROLLBACK",
        ) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                self._import(invoice_mutation, overwrite_existing=True)
        self.assertTrue(fired)
        frappe.db.rollback()

        self._assert_a_later_import_commits_4635()


class TestTheProvidersPaymentIsFollowed(_RebookBase):
    def test_a_lowered_payment_amount_is_booked_and_leaves_the_invoice_partly_open(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        payment_mutations[0]["rows"][0]["amount"] = 90.0  # the provider corrected 100 to 90

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        name = self._payment_names_4635(payment_mutations)[str(payment_mutations[0]["id"])]
        self.assertEqual(flt(frappe.db.get_value("Payment Entry", name, "paid_amount")), 90.0)
        self.assertEqual(flt(self._doc(doctype, invoice_mutation).outstanding_amount), 10.0)

    def test_a_changed_party_on_the_payment_is_refused_and_everything_restored(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        before = _books_state_4635(self.company)
        self._second_customer_4635()
        payment_mutations[0]["relationId"] = OTHER_SALES_RELATION  # paid by someone else now
        payment_mutations[0]["rows"][0]["relationId"] = OTHER_SALES_RELATION
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertIn("unallocated", result["error"])
        self._assert_unrefused_state_unchanged_4635(before, "after a payment whose party changed")


class TestStaffAreToldWhatTheRebookChanged(_RebookBase):
    def test_a_lowered_amount_is_reported_with_old_and_new_and_the_open_balance(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        payment_mutations[0]["rows"][0]["amount"] = 90.0

        result = self._import(invoice_mutation, overwrite_existing=True)

        row = result["rebooked_payments"][0]
        self.assertEqual((row["old"]["paid_amount"], row["new"]["paid_amount"]), (100.0, 90.0))
        self.assertEqual(row["changed"], ["paid_amount"])
        self.assertEqual(result["invoice_outstanding"], {"before": 0.0, "after": 10.0})
        text = " ".join(result["rebook_notes"])
        self.assertIn("paid amount 100.0 -> 90.0", text)
        self.assertIn("outstanding", text)
        self.assertIn("paid amount 100.0 -> 90.0", result["message"])

    def test_a_changed_date_is_reported(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        old_date = frappe.db.get_value(
            "Payment Entry", self._payment_names_4635(payment_mutations)[str(payment_mutations[0]["id"])], "posting_date"
        )
        payment_mutations[0]["date"] = add_days(nowdate(), -1)

        result = self._import(invoice_mutation, overwrite_existing=True)

        row = result["rebooked_payments"][0]
        self.assertEqual(row["changed"], ["posting_date"])
        self.assertEqual((row["old"]["posting_date"], row["new"]["posting_date"]), (str(old_date), add_days(nowdate(), -1)))

    def test_nothing_is_said_about_differences_when_there_are_none(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertEqual(result["rebooked_payments"][0]["changed"], [])
        self.assertEqual(result["rebook_notes"], [])
        self.assertNotIn("differs", result["message"])
        self.assertEqual(result["invoice_outstanding"], {"before": 0.0, "after": 0.0})

    @staticmethod
    def _unescaped_interpolations_4635(block):
        """Every value the import dialog puts into HTML that does not go through ``escape_html``: each
        ``${...}`` of a template literal, each argument of ``__('...', [args])`` and each ``message: <expr>``
        that is not a translated literal. ``frappe.msgprint`` and ``show_alert`` render HTML."""
        import re

        found = []
        for expression in re.findall(r"\$\{(.*?)\}", block):
            if not expression.startswith("frappe.utils.escape_html("):
                found.append(expression)
        for arguments in re.findall(r"__\('[^']*',\s*\[(.*?)\]\)", block, re.DOTALL):
            for argument in arguments.split(","):
                if not argument.strip().startswith("frappe.utils.escape_html("):
                    found.append(argument.strip())
        for expression in re.findall(r"message:\s*([^\n]+?),?\n", block):
            if not expression.startswith(("__(", "frappe.utils.escape_html(")):
                found.append(expression)
        found.extend(TestStaffAreToldWhatTheRebookChanged._unescaped_other_shapes_4635(block))
        return found

    @staticmethod
    def _top_level_terms_4635(expression):
        """Split on a ``+`` outside quotes and brackets (string concatenation)."""
        terms, depth, quote, current = [], 0, None, ""
        for char in expression:
            if quote:
                current += char
                quote = None if char == quote else quote
            elif char in "'\"`":
                quote = char
                current += char
            elif char in "([{":
                depth += 1
                current += char
            elif char in ")]}":
                depth -= 1
                current += char
            elif char == "+" and depth == 0:
                terms.append(current.strip())
                current = ""
            else:
                current += char
        terms.append(current.strip())
        return terms

    @staticmethod
    def _unescaped_other_shapes_4635(block):
        """String concatenation (``'<br>' + result.x``), ``.html(result.x)`` and ``frappe.msgprint(result.x)``."""
        import re

        safe = ("'", '"', "`", "frappe.utils.escape_html(", "__(")
        found = []
        for statement in block.split(";"):
            rhs = statement.split("+=", 1)[1] if "+=" in statement else statement.rsplit("=", 1)[-1]
            terms = TestStaffAreToldWhatTheRebookChanged._top_level_terms_4635(rhs)
            if len(terms) > 1 or "+=" in statement:
                found.extend(t for t in terms if t and not t.startswith(safe) and "\n" not in t)
        for argument in re.findall(r"\.html\(\s*([^)]*)\)", block):
            if not argument.startswith(safe):
                found.append(argument)
        for argument in re.findall(r"frappe\.msgprint\(\s*([^)]*)\)", block):
            if not argument.startswith(safe + ("{",)) and "." in argument:
                found.append(argument)
        return found

    def _import_dialog_block_4635(self):
        import os

        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration

        js_path = os.path.join(os.path.dirname(e_boekhouden_migration.__file__), "e_boekhouden_migration.js")
        with open(js_path) as handle:
            source = handle.read()
        call = source.index("e_boekhouden_migration.import_single_mutation'")
        start = source.rindex("primary_action(values) {", 0, call)
        end = source.index("primary_action_label: __('Import Mutation')", start)
        return source[start:end]

    def test_the_dialog_escapes_every_value_it_shows(self):
        """Round 3, C. Hand-checked only (no Jest suite exists for this file): this reads the dialog's
        source. It fails when ANY interpolation of the dialog is not escaped, not just the one near
        ``rebook_notes``; the control below proves the scan can see an unescaped one."""
        block = self._import_dialog_block_4635()

        self.assertEqual(self._unescaped_interpolations_4635(block), [])

        # control: the three shapes the first version of the scan could not see
        for shape in (
            "message += '<br>' + result.document_name;",
            "message = result.document_name + '<br>';",
            "$('<div>').html(result.document_name);",
            "frappe.msgprint(result.document_name);",
        ):
            self.assertTrue(
                self._unescaped_interpolations_4635(block + "\n" + shape), f"the scan did not see: {shape}"
            )
        for fine in (
            "message += '<br>' + frappe.utils.escape_html(result.document_name);",
            "$('<div>').html(frappe.utils.escape_html(result.document_name));",
            "frappe.msgprint(msgData);",
        ):
            self.assertEqual(self._unescaped_interpolations_4635(block + "\n" + fine), [], fine)

        # control: the same block with one escape taken off must be reported
        for escaped, raw in (
            ("frappe.utils.escape_html(result.document_name || 'None')", "result.document_name || 'None'"),
            ("frappe.utils.escape_html(info)", "info"),
            ("frappe.utils.escape_html(note)", "note"),
            ("frappe.utils.escape_html(result.mutation_id)", "result.mutation_id"),
            ("[frappe.utils.escape_html(values.mutation_id)]", "[values.mutation_id]"),
            ("message: frappe.utils.escape_html(r.message.error)", "message: r.message.error"),
        ):
            self.assertIn(escaped, block)
            self.assertTrue(
                self._unescaped_interpolations_4635(block.replace(escaped, raw, 1)),
                f"the scan did not notice an unescaped {raw}",
            )

    def test_the_dialog_shows_the_rebook_notes_escaped(self):
        block = self._import_dialog_block_4635()
        self.assertIn("frappe.utils.escape_html(note)", block)


class TestAnOverPaymentSaysWhatItIs(_RebookBase):
    def test_an_invoice_one_cent_below_the_payment_is_refused_in_plain_words(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        before = _books_state_4635(self.company)
        invoice_mutation["rows"][0]["amount"] = 99.99
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertIn("is larger than", result["error"])
        self.assertIn("99.99", result["error"])
        self.assertIn(str(payment_mutations[0]["id"]), result["error"])
        self.assertNotIn("Unexpected error", result["error"])
        self.assertNotIn("returned None", result["error"])
        self._assert_unrefused_state_unchanged_4635(before, "after an over-payment")

    def test_the_wording_uses_what_the_importer_books_not_a_top_level_amount(self):
        """Round 3, B. The importer books the sum of the rows. A top-level ``amount`` of 500 next to rows of
        100 made an unrelated database fault read "its payment of 500.0 is larger than the 100.0 ..."."""
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        before = _books_state_4635(self.company)
        payment_mutations[0]["amount"] = 500.0
        row_total = sum(flt(row["amount"]) for row in payment_mutations[0]["rows"])
        self.assertLess(row_total, 500.0, "precondition: the top-level amount differs from the rows")
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635, "eBoekhouden Processing Error")

        with driver_fault(
            1064,
            match="INSERT INTO `tabPayment Entry`",
            write_only=True,
            persistent=True,
            error_class=MySQLdb.ProgrammingError,
        ) as fired:
            result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(fired)
        self.assertFalse(result["success"], result)
        self.assertNotIn("500", result["error"])
        self.assertNotIn("is larger than", result["error"])
        self.assertIn(str(payment_mutations[0]["id"]), result["error"])
        self._assert_unrefused_state_unchanged_4635(before, "after an unrelated fault with a top-level amount")


class TestTheGuardsTheFirstModuleCouldNotTell(_RebookBase):
    def test_a_payment_without_a_mutation_number_is_refused_by_its_own_branch(self):
        """Direct on the plan: the empty-number branch, not the 'provider no longer returns it' one that
        would also refuse it (the number is empty, so the provider is never asked)."""
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        from verenigingen.e_boekhouden.utils.eboekhouden_api import EBoekhoudenAPI
        from verenigingen.e_boekhouden.utils.overwrite_rebook import plan_payment_rebook

        invoice_mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(invoice_mutation)["success"])
        invoice = self._doc("Sales Invoice", invoice_mutation)
        payment = get_payment_entry("Sales Invoice", invoice.name, bank_account=self.bank)
        payment.reference_no = "EBOW-HAND-2"
        payment.reference_date = nowdate()
        payment.insert()
        payment.submit()
        self.addCleanup(self._safe_delete, "Payment Entry", payment.name)
        api = EBoekhoudenAPI(frappe.get_single("E-Boekhouden Settings"))

        plan, problems = plan_payment_rebook([("Sales Invoice", invoice.name)], invoice_mutation["id"], api)

        self.assertEqual(plan, [])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("made by hand", problems[0])
        self.assertNotIn("no longer returns", problems[0])

    def test_the_cancel_step_is_needed_when_ledger_unlinking_is_off(self):
        """Accounts Settings 'unlink_payment_on_cancellation_of_invoice' ships as 1, which lets a direct
        invoice cancel go through with a submitted payment. With 0 it raises LinkExistsError, so the unit
        only works because it cancels the payments first."""
        field = "unlink_payment_on_cancellation_of_invoice"
        before_value = frappe.db.get_single_value("Accounts Settings", field)
        with committing_singleton_backup("Accounts Settings"):
            settings = frappe.get_doc("Accounts Settings")
            settings.set(field, 0)
            settings.save()
            self.assertEqual(frappe.db.get_single_value("Accounts Settings", field), 0)
            invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()

            result = self._import(invoice_mutation, overwrite_existing=True)

            self.assertTrue(result["success"], result)
            self._assert_rebooked_cleanly_4635(invoice_mutation, payment_mutations, doctype, {})
        self.assertEqual(frappe.db.get_single_value("Accounts Settings", field), before_value, "restored")

    def test_a_provider_that_goes_down_half_way_through_the_plan_refuses_and_touches_nothing(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635(
            amounts=(40.0, 60.0)
        )
        before = _books_state_4635(self.company)
        self.http.timeouts.add(str(payment_mutations[1]["id"]))  # the second payment's fetch times out

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertFalse(result["success"], result)
        self.assertIn("was not overwritten", result["error"])
        self.assertIn(str(payment_mutations[1]["id"]), result["error"])
        self._assert_unrefused_state_unchanged_4635(before, "when the provider went down half way")


class TestAFailedOverwriteLeavesNoDeferredCleanupBehind(_RebookBase):
    """``frappe.delete_doc`` registers ``delete_dynamic_links`` to run AFTER the next commit (it removes the
    Comments, Versions, ToDos and shares of the deleted name). Rolling back to a savepoint does not clear
    that registration, so the restored document would lose them at the next commit anyone issues."""

    def _defer_like_production_4635(self):
        """In tests Frappe runs the job inline, inside the unit, where the savepoint undoes it. Register it
        the way production does (after commit) and nothing else: the same function, the same arguments."""
        from unittest.mock import patch

        from frappe.model.delete_doc import delete_dynamic_links
        from frappe.utils import background_jobs

        real_enqueue = background_jobs.enqueue

        def enqueue(method, *args, **kwargs):
            if method == "frappe.model.delete_doc.delete_dynamic_links":
                frappe.db.after_commit.add(
                    lambda: delete_dynamic_links(kwargs["doctype"], kwargs["name"])
                )
                return None
            return real_enqueue(method, *args, **kwargs)

        patcher = patch.object(background_jobs, "enqueue", side_effect=enqueue)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _comment_on_4635(self, doctype, name):
        comment = frappe.get_doc(doctype, name).add_comment(
            "Comment", "staff note that must survive a failed overwrite"
        )
        return comment.name

    def test_the_restored_documents_keep_their_comments_after_the_next_commit(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635(
            amounts=(40.0, 60.0)
        )
        payment_names = self._payment_names_4635(payment_mutations)
        comments = [self._comment_on_4635(doctype, invoice.name)] + [
            self._comment_on_4635("Payment Entry", name) for name in payment_names.values()
        ]
        self._create_commit_point_4635()
        self._defer_like_production_4635()
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635, "eBoekhouden Processing Error")

        with driver_fault(
            1064,
            match="INSERT INTO `tabPayment Entry`",
            write_only=True,
            skip=1,
            persistent=True,
            error_class=MySQLdb.ProgrammingError,
        ) as fired:
            result = self._import(invoice_mutation, overwrite_existing=True)
        self.assertTrue(fired)
        self.assertFalse(result["success"], result)

        self._create_commit_point_4635()  # the next commit anyone issues
        for comment in comments:
            self.assertTrue(frappe.db.exists("Comment", comment), "a restored document lost its comment")


class TestAFailedOverwriteLeavesTheRestOfTheRequestAlone(_RebookBase):
    """Round 3, A. Frappe registers callbacks that the REST of the request relies on (the realtime flush,
    the release of the payment-history drain claims) once per transaction. Dropping every after-commit
    callback registered since the overwrite's savepoint also dropped those, so a later
    ``publish_realtime(after_commit=True)`` was never sent and later vouchers of the same member skipped
    their drain."""

    def _fail_an_overwrite_4635(self):
        invoice_mutation, _payments, _doctype, _invoice = self._book_invoice_with_payments_4635(
            amounts=(40.0, 60.0)
        )
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635, "eBoekhouden Processing Error")
        with driver_fault(
            1064,
            match="INSERT INTO `tabPayment Entry`",
            write_only=True,
            skip=1,
            persistent=True,
            error_class=MySQLdb.ProgrammingError,
        ) as fired:
            result = self._import(invoice_mutation, overwrite_existing=True)
        self.assertTrue(fired)
        self.assertFalse(result["success"], result)

    def test_a_realtime_message_published_after_the_failure_is_sent_at_the_next_commit(self):
        from unittest.mock import patch

        self._fail_an_overwrite_4635()
        emitted = []
        with patch("frappe.realtime.emit_via_redis", side_effect=lambda *args: emitted.append(args[0])):
            frappe.publish_realtime("round3_probe_event_4635", {"x": 1}, after_commit=True)
            self._create_commit_point_4635()
        self.assertIn("round3_probe_event_4635", emitted)

    def test_the_payment_history_drain_claims_are_released_at_the_next_commit(self):
        self._fail_an_overwrite_4635()
        self.assertIsNotNone(
            frappe.local.flags.get("payment_history_drain_claims"),
            "precondition: the unit claimed a drain before it failed (else this test proves nothing)",
        )
        self._create_commit_point_4635()
        self.assertIsNone(
            frappe.local.flags.get("payment_history_drain_claims"),
            "the claims outlived the commit: a later voucher of the same member skips its drain",
        )


class TestTheLinkCleanupOfASuccessfulOverwriteSparesReusedNames(_RebookBase):
    """Round 3, D. ``delete_dynamic_links`` runs on a worker after the commit and deletes the Comments,
    Versions and ToDos of a NAME. Frappe hands the deleted invoice's number out again, so the job queued
    for the old invoice removed a note staff added to the NEW invoice between the commit and the worker."""

    def _queue_like_production_4635(self):
        """Production: the job is queued at delete time and a worker runs it some time after the commit.
        Record what reaches the queue; the test runs it later, as the worker would."""
        from unittest.mock import patch

        from frappe.utils import background_jobs

        queued = []
        real_enqueue = background_jobs.enqueue

        def enqueue(method, *args, **kwargs):
            if method == "frappe.model.delete_doc.delete_dynamic_links":
                queued.append({"doctype": kwargs["doctype"], "name": kwargs["name"]})
                return None
            return real_enqueue(method, *args, **kwargs)

        patcher = patch.object(background_jobs, "enqueue", side_effect=enqueue)
        patcher.start()
        self.addCleanup(patcher.stop)
        return queued

    def _note_on_4635(self, doctype, name, text):
        return frappe.get_doc(doctype, name).add_comment("Comment", text).name

    def _run_the_worker_4635(self, queued):
        from frappe.model.delete_doc import delete_dynamic_links

        for job in queued:
            delete_dynamic_links(**job)

    def test_a_note_added_to_the_new_invoice_survives_the_old_invoices_cleanup_job(self):
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635()
        old_name = invoice.name
        queued = self._queue_like_production_4635()

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        self.assertEqual(
            self._doc(doctype, invoice_mutation).name,
            old_name,
            "precondition: Frappe reused the number, else the reuse cannot be tested",
        )
        self._create_commit_point_4635()
        note = self._note_on_4635(doctype, old_name, "staff note on the NEW invoice")
        self._run_the_worker_4635(queued)  # a worker picks the job up after the note was added
        self.assertTrue(frappe.db.exists("Comment", note), "the cleanup of the old invoice ate the new one's note")

    def test_the_links_of_a_name_that_is_not_reused_are_still_cleaned_up(self):
        """With two payments Frappe reuses only the number of the LAST deleted document of a series, so one
        of the old payment names is gone for good: its links must still go."""
        invoice_mutation, payment_mutations, doctype, invoice = self._book_invoice_with_payments_4635(
            amounts=(40.0, 60.0)
        )
        old_names = list(self._payment_names_4635(payment_mutations).values())
        notes = {name: self._note_on_4635("Payment Entry", name, "note on an old payment") for name in old_names}
        self._create_commit_point_4635()
        queued = self._queue_like_production_4635()

        result = self._import(invoice_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        gone = [name for name in old_names if not frappe.db.exists("Payment Entry", name)]
        self.assertTrue(gone, "precondition: some old payment name is not reused, else this control has nothing to find")
        self._create_commit_point_4635()
        self._run_the_worker_4635(queued)
        for name in gone:
            self.assertFalse(frappe.db.exists("Comment", notes[name]), "the links of a really deleted name remain")


class TestTheLinkCleanupHoldBelongsToOneThread(unittest.TestCase):
    """Round 3 review condition: ``frappe.enqueue`` is a module attribute, so a hold that swaps it is shared by
    every thread of the process (``bench serve`` and gthread workers are threaded) while its state lives in the
    per-thread ``frappe.flags``. Two real threads, each with its own ``frappe.init``/``connect``; the recorder
    stands in for Frappe's own enqueue."""

    METHOD = "frappe.model.delete_doc.delete_dynamic_links"

    def setUp(self):
        from unittest.mock import patch

        from frappe.utils import background_jobs

        self.site = frappe.local.site
        self.sites_path = frappe.local.sites_path
        self.seen = []

        def recorder(method, *args, **kwargs):
            self.seen.append((threading.current_thread().name, method, kwargs.get("name"), args, kwargs))
            return "real-result"

        patcher = patch.object(background_jobs, "enqueue", side_effect=recorder)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.wrapper_before = frappe.enqueue
        self.steps = {name: threading.Event() for name in "abcdefg"}
        self.out = {}
        self.errors = []

    def _names_seen(self):
        return [row[2] for row in self.seen]

    def _in_thread(self, body):
        def run():
            try:
                frappe.init(self.site, sites_path=self.sites_path)
                frappe.connect()
                body()
            except BaseException as error:  # reported to the main thread, which asserts on it
                self.errors.append(repr(error))
            finally:
                frappe.destroy()

        thread = threading.Thread(target=run)
        thread.start()
        return thread

    def _wait(self, name):
        self.assertTrue(self.steps[name].wait(30), f"thread step {name} never came")

    def test_a_hold_in_one_thread_does_not_touch_the_jobs_or_the_restore_of_another(self):
        from verenigingen.e_boekhouden.utils import overwrite_rebook as ow

        def thread_a():
            ow.start_link_cleanup_hold("spA")
            frappe.enqueue(self.METHOD, doctype="ToDo", name="A-OLD", enqueue_after_commit=True)
            self.out["a_held"] = [job[2]["name"] for job in frappe.local.flags[ow._LINK_CLEANUP_STATE]["jobs"]]
            self.steps["a"].set()
            self._wait("b")
            ow.discard_link_cleanup_since("spA")  # A's unit rolled back
            self.out["a_after_discard"] = list(frappe.local.flags[ow._LINK_CLEANUP_STATE]["jobs"])
            frappe.enqueue(self.METHOD, doctype="ToDo", name="A-NEW", enqueue_after_commit=True)
            self.steps["c"].set()
            self._wait("d")
            ow.release_link_cleanup_for_gone_names()  # A's unit succeeded
            self.steps["e"].set()
            self._wait("f")
            ow.stop_link_cleanup_hold()
            self.steps["g"].set()

        def thread_b():
            self._wait("a")
            self.out["b_sees_a_hold"] = ow._hold_state() is not None
            self.out["b_result"] = frappe.enqueue(
                self.METHOD, "positional", doctype="ToDo", name="B-REQUEST", enqueue_after_commit=True
            )
            self.out["b_recorded"] = [row for row in self.seen if row[2] == "B-REQUEST"]
            self.steps["b"].set()
            self._wait("c")
            started = ow.start_link_cleanup_hold("spB")
            frappe.enqueue(self.METHOD, doctype="ToDo", name="B-HELD", enqueue_after_commit=True)
            self.out["b_held"] = [job[2]["name"] for job in frappe.local.flags[ow._LINK_CLEANUP_STATE]["jobs"]]
            self.out["b_started"] = started
            self.steps["d"].set()
            self._wait("e")
            self.out["after_a_release"] = list(self._names_seen())
            ow.stop_link_cleanup_hold()  # B's unit failed: its held job is dropped, never queued
            self.steps["f"].set()
            self._wait("g")

        threads = [self._in_thread(thread_a), self._in_thread(thread_b)]
        for thread in threads:
            thread.join(60)
        self.assertEqual(self.errors, [])

        self.assertEqual(self.out["a_held"], ["A-OLD"])
        self.assertFalse(self.out["b_sees_a_hold"], "flags are per thread")
        # B's job reached the real queue untouched while A held its own
        self.assertEqual(self.out["b_result"], "real-result")
        self.assertEqual(len(self.out["b_recorded"]), 1, self.out)
        _thread, _method, _name, args, kwargs = self.out["b_recorded"][0]
        self.assertEqual(args, ("positional",))
        self.assertEqual(kwargs, {"doctype": "ToDo", "name": "B-REQUEST", "enqueue_after_commit": True})
        # A's discard saw only A's own job (it did not remove B's, which was never in A's list)
        self.assertEqual(self.out["a_after_discard"], [])
        self.assertTrue(self.out["b_started"], "B's hold is its own, not nested in A's")
        self.assertEqual(self.out["b_held"], ["B-HELD"], "B's list holds only B's job")
        # A's release queued A's job only: not B's held one, and not the discarded A-OLD
        self.assertEqual(self.out["after_a_release"], ["B-REQUEST", "A-NEW"])
        # B's stop dropped B's held job: it never reached the queue
        self.assertEqual(self._names_seen(), ["B-REQUEST", "A-NEW"])

    def test_nothing_is_left_installed_for_the_next_call_after_both_finish_or_one_raises(self):
        from verenigingen.e_boekhouden.utils import overwrite_rebook as ow

        def thread_a():
            try:
                ow.start_link_cleanup_hold("spA")
                frappe.enqueue(self.METHOD, doctype="ToDo", name="A-HELD", enqueue_after_commit=True)
                raise ValueError("unit failed")
            finally:
                ow.stop_link_cleanup_hold()

        thread = self._in_thread(thread_a)
        thread.join(60)
        self.assertEqual(self.errors, ["ValueError('unit failed')"])
        self.assertEqual(self._names_seen(), [], "the held job of the failed unit is dropped")

        self.assertIs(frappe.enqueue, self.wrapper_before, "the wrapper is installed once and never swapped")
        later = frappe.enqueue(self.METHOD, doctype="ToDo", name="LATER", enqueue_after_commit=True)
        self.assertEqual(later, "real-result")
        self.assertEqual(self._names_seen(), ["LATER"], "a later request's cleanup job is not held for ever")

    def test_installing_again_does_not_stack_a_second_wrapper(self):
        from verenigingen.e_boekhouden.utils import overwrite_rebook as ow

        before = frappe.enqueue
        self.assertIs(ow.install_enqueue_hold_wrapper(), before)
        self.assertIs(frappe.enqueue, before)
        # someone wraps it on top (a patch with wraps=): still found through __wrapped__, nothing stacked
        def outer(*args, **kwargs):
            return before(*args, **kwargs)

        outer.__wrapped__ = before
        frappe.enqueue = outer
        try:
            self.assertIs(ow.install_enqueue_hold_wrapper(), before)
            self.assertIs(frappe.enqueue, outer)
        finally:
            frappe.enqueue = before
        self.assertEqual(before.__name__, "enqueue")
        self.assertTrue(callable(before.__wrapped__))
