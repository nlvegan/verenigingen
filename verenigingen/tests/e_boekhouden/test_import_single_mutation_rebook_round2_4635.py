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

    def test_the_dialog_escapes_what_it_shows(self):
        import os

        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration

        js_path = os.path.join(os.path.dirname(e_boekhouden_migration.__file__), "e_boekhouden_migration.js")
        with open(js_path) as handle:
            source = handle.read()
        start = source.index("rebook_notes.forEach")
        self.assertIn("frappe.utils.escape_html", source[start : start + 200])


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

        real_enqueue = frappe.enqueue

        def enqueue(method, *args, **kwargs):
            if method == "frappe.model.delete_doc.delete_dynamic_links":
                frappe.db.after_commit.add(
                    lambda: delete_dynamic_links(kwargs["doctype"], kwargs["name"])
                )
                return None
            return real_enqueue(method, *args, **kwargs)

        patcher = patch.object(frappe, "enqueue", side_effect=enqueue)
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
