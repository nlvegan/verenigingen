"""Each line of a return file is all or nothing (#4887)."""

from contextlib import contextmanager
from unittest.mock import patch

import frappe
import MySQLdb
from frappe.utils import add_days, flt, today

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.verenigingen_payments.api import sepa_reconciliation as recon
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
)
from verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage import (
    create_mandate_usage_record,
)

FAILED_4887 = "SEPA Return Processing Failed"


class TestReturnLineAllOrNothing4887(SecondDebitBase4741):
    def _debit_4887(self, first_name):
        """A member with one collected direct debit of 15.00, with everything a return changes."""
        chain = self._chain_4741(first_name, paid=10)
        batch = self._another_batch_4741(chain, 15)
        create_mandate_usage_record(chain["mandate"].name, "Sales Invoice", chain["invoice"].name, 15, "FRST")
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        (entry,) = frappe.get_all("Payment Entry", {"reference_no": batch.name, "docstatus": 1}, pluck="name")
        chain.update(
            batch=batch.name,
            entry=entry,
            number=frappe.db.get_value("Member", chain["member"].name, "member_id"),
        )
        return chain

    @contextmanager
    def _frozen_4887(self, chain):
        """The company froze its accounts up to yesterday, and this one debit was booked yesterday."""
        yesterday = add_days(today(), -1)
        # Shortcut: the date is moved in the ledger, so that only this debit is in the frozen period.
        frappe.db.set_value("Payment Entry", chain["entry"], "posting_date", yesterday)
        frappe.db.set_value("GL Entry", {"voucher_no": chain["entry"]}, "posting_date", yesterday)
        company = frappe.db.get_value("Payment Entry", chain["entry"], "company")
        frappe.db.set_value("Company", company, "accounts_frozen_till_date", yesterday)
        try:
            yield
        finally:
            frappe.db.set_value("Company", company, "accounts_frozen_till_date", None)

    def _upload_4887(self, *chains):
        lines = ["Member_ID,Amount,Return_Reason,Return_Code"]
        lines += [f"{chain['number']},15,Insufficient funds,AM04" for chain in chains]
        return recon.process_sepa_return_file("\n".join(lines) + "\n", "csv")

    def _state_4887(self, chain):
        invoice, member, entry = chain["invoice"].name, chain["member"].name, chain["entry"]
        ledger = "is_cancelled = 0 AND voucher_no"
        return {
            "payment": self._docstatus_4741(entry),
            "invoice": self._invoice_state_4741(chain),
            "ledger": flt(
                frappe.db.sql(f"SELECT SUM(debit) FROM `tabGL Entry` WHERE {ledger} = %s", entry)[0][0], 2
            ),
            "payment ledger": frappe.db.count("Payment Ledger Entry", {"voucher_no": entry, "delinked": 0}),
            "row": self._row_4741(chain["batch"], chain).status,
            "batch": frappe.db.get_value("Direct Debit Batch", chain["batch"], "status"),
            "mandate usage": frappe.get_all(
                "SEPA Mandate Usage", {"reference_name": invoice}, pluck="status", order_by="name asc"
            ),
            "failures": sorted(
                frappe.get_all(
                    "Membership Dues Schedule", {"member": member}, pluck="consecutive_failures"
                )
            ),
            "comments": frappe.db.count("Comment", {"reference_name": ["in", [member, entry, invoice]]}),
            "follow-ups": frappe.db.count(
                "Comment", {"reference_name": member, "content": ["like", "%SEPA Payment Failed%"]}
            ),
            "tasks": frappe.db.count("ToDo", {"reference_name": member}),
        }

    def _assert_reversed_once_4887(self, chain, before):
        after = self._state_4887(chain)
        self.assertEqual(
            {k: after[k] for k in ("payment", "invoice", "ledger", "row", "mandate usage")},
            {
                "payment": 2,
                "invoice": ("Partly Paid", 15.0),
                "ledger": 0.0,
                "row": "Failed",
                "mandate usage": ["Returned"],
            },
        )
        self.assertEqual(after["tasks"], before["tasks"] + 1)
        self.assertEqual(after["follow-ups"], before["follow-ups"] + 1)
        self.assertEqual(sum(after["failures"]), sum(before["failures"]) + 1)

    def test_a_frozen_payment_stays_as_it_was_and_the_same_file_finishes_it_later(self):
        self.expectErrorLog(FAILED_4887)
        self.expectErrorLog("SEPA Return Not Matched")
        first, frozen, last = (self._debit_4887(f"Line{name}") for name in ("First", "Frozen", "Last"))
        before = {chain["number"]: self._state_4887(chain) for chain in (first, frozen, last)}
        self.assertEqual(before[frozen["number"]]["mandate usage"], ["Collected"])

        with self._frozen_4887(frozen):
            frappe.msgprint("earlier-4887")
            shown = len(frappe.local.message_log)
            answer = self._upload_4887(first, frozen, last)
        self.assertIn("earlier-4887", str(frappe.local.message_log[:shown]))
        # The report has the reason, so ERPNext's own message does not pop up without a line number.
        self.assertFalse([m for m in frappe.local.message_log[shown:] if "not authorized" in str(m)])
        self.assertEqual(self._state_4887(frozen), before[frozen["number"]])
        self.assertEqual(answer["status_counts"], {"processed": 2, "error": 1})
        self.assertFalse(answer["success"])
        for chain in (first, last):
            self._assert_reversed_once_4887(chain, before[chain["number"]])
        for text in (
            f"line 3 ({frozen['number']})",
            "Nothing of these lines was stored",
            "You are not authorized to add or update entries before",
            "upload only these lines again",
        ):
            self.assertIn(text, answer["message"])
        for wrong in ("check the ledger", "by hand", "while the payment was being cancelled"):
            self.assertNotIn(wrong, answer["message"])

        # The accounts are opened, and staff upload the whole file again in spite of the text.
        done = [self._state_4887(chain) for chain in (first, last)]
        again = self._upload_4887(first, frozen, last)
        self.assertEqual(again["status_counts"], {"not_found": 2, "processed": 1})
        self._assert_reversed_once_4887(frozen, before[frozen["number"]])
        self.assertEqual([self._state_4887(chain) for chain in (first, last)], done)

    def test_an_error_after_the_cancellation_undoes_it_and_the_line_can_be_uploaded_again(self):
        self.expectErrorLog(FAILED_4887)
        chain = self._debit_4887("LineAfter")
        before = self._state_4887(chain)
        # Mock justified: the last step of the line fails; no real input makes it raise.
        with patch.object(recon, "notify_member_of_failed_payment", side_effect=frappe.ValidationError("boom")):
            message = self._upload_4887(chain)["message"]
        self.assertEqual(self._state_4887(chain), before)
        self.assertIn("Nothing of these lines was stored", message)
        self.assertTrue(self._upload_4887(chain)["success"])
        self._assert_reversed_once_4887(chain, before)

    def test_the_log_says_that_everything_was_undone(self):
        chain = self._debit_4887("LineLog")
        since = frappe.utils.now()
        with self._frozen_4887(chain), self.assertErrorLog(FAILED_4887):
            self._upload_4887(chain)
        (logged,) = frappe.get_all(
            "Error Log", {"method": FAILED_4887, "creation": [">=", since]}, pluck="error"
        )
        self.assertIn("was NOT reversed; everything that was done for it was undone", logged)
        self.assertIn("Traceback", logged)

    def test_the_reason_is_plain_text_and_is_named_once(self):
        self.expectErrorLog(FAILED_4887)
        chains = [self._debit_4887(f"LineReason{n}") for n in range(2)]
        # Mock justified: the text of an error of ERPNext can contain HTML.
        error = frappe.ValidationError("Account <b>1300</b> is <a href='x'>frozen</a>")
        with patch.object(recon, "reverse_failed_sepa_payment", side_effect=error):
            message = self._upload_4887(*chains)["message"]
        self.assertEqual(message.count("Account 1300 is frozen"), 1, message)
        self.assertIn(f"line 2 ({chains[0]['number']}), line 3 ({chains[1]['number']})", message)
        self.assertNotIn("<", message)

    def test_a_commit_inside_the_line_is_reported_as_not_undone(self):
        self.expectErrorLog(FAILED_4887)
        self.expectErrorLog("Savepoint rollback skipped")
        chain = self._debit_4887("LineCommit")
        real = recon.reverse_failed_sepa_payment

        def cancel_commit_fail_4887(*args):
            real(*args)
            self._create_stored_rows_4887()
            raise RuntimeError("boom-4887")

        # Mock justified: no step commits today. Frappe ignores a commit in a hook of the payment; a change
        # of a table's structure does commit, also there.
        with patch.object(recon, "reverse_failed_sepa_payment", side_effect=cancel_commit_fail_4887):
            message = self._upload_4887(chain)["message"]
        self.assertEqual(self._docstatus_4741(chain["entry"]), 2)
        self.assertNotIn("Nothing of these lines was stored", message)
        self.assertIn("while the payment was being cancelled", message)

    def test_a_commit_inside_a_line_that_succeeds_changes_nothing(self):
        chain = self._debit_4887("LineCommitOk")
        real = recon.reverse_failed_sepa_payment

        def cancel_and_commit_4887(*args):
            name = real(*args)
            self._create_stored_rows_4887()
            return name

        with patch.object(recon, "reverse_failed_sepa_payment", side_effect=cancel_and_commit_4887):
            self.assertTrue(self._upload_4887(chain)["success"])

    def test_a_deadlock_while_cancelling_stops_the_upload(self):
        first, second = self._debit_4887("LineLock1"), self._debit_4887("LineLock2")
        with driver_fault(
            1213, match="GL Entry", write_only=True, rollback_sql="ROLLBACK"
        ) as fired, self.assertRaises(frappe.QueryDeadlockError):
            self._upload_4887(first, second)
        self.assertTrue(fired)

    def test_a_deadlock_that_a_step_hides_stops_the_upload_too(self):
        """The database undid the lines before it as well, so the answer may not call them reversed."""

        def hidden_4887(raises):
            def step(*args):
                frappe.db.sql("ROLLBACK")  # what the server does on a deadlock
                if raises:
                    raise RuntimeError("boom-4887")

            return step

        for raises in (True, False):
            with self.subTest(raises=raises):
                self.expectErrorLog("Savepoint rollback skipped")
                chain = self._debit_4887(f"LineHidden{raises}")
                # Mock justified: stands for a hook that catches a deadlock and goes on, or raises another error.
                # The last step of the line, so that nothing after it can notice.
                with patch.object(recon, "notify_member_of_failed_payment", side_effect=hidden_4887(raises)):
                    with self.assertRaises(recon.ReturnUploadUndone):
                        self._upload_4887(chain)

    def test_a_lost_connection_stops_the_upload(self):
        chain = self._debit_4887("LineLost")
        with driver_fault(
            2006,
            predicate=lambda text, args: "rollback to savepoint" in text.lower(),
            error_class=MySQLdb.OperationalError,
        ) as fired:
            with patch.object(recon, "create_failed_payment_record", side_effect=RuntimeError("gone")):
                with self.assertRaises(recon.ReturnUploadUndone):
                    self._upload_4887(chain)
        self.assertTrue(fired)

    def _upload_as_4887(self, role_profile, chain):
        """Upload as a user who has only what this shipped role profile gives."""
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": f"return4887-{frappe.generate_hash(length=8)}@example.com",
                "first_name": "Return4887",
                "send_welcome_email": 0,
                "role_profiles": [{"role_profile": role_profile}],
            }
        ).insert(ignore_permissions=True)
        frappe.set_user(user.name)
        try:
            return self._upload_4887(chain)
        finally:
            frappe.set_user("Administrator")

    def test_the_treasurer_and_the_administrator_can_reverse_a_return(self):
        for role_profile in ("Verenigingen Treasurer", "Verenigingen Administrator"):
            with self.subTest(role_profile):
                chain = self._debit_4887("Right" + role_profile[-4:])
                before = self._state_4887(chain)
                answer = self._upload_as_4887(role_profile, chain)
                self.assertTrue(answer["success"], answer)
                self._assert_reversed_once_4887(chain, before)

    def test_a_user_who_may_not_cancel_a_payment_reads_which_right_is_missing(self):
        for role_profile in ("Verenigingen System Administrator", "Verenigingen National Board Member"):
            with self.subTest(role_profile):
                chain = self._debit_4887("NoRight" + role_profile[-4:])
                before = self._state_4887(chain)
                since = frappe.utils.now()
                with self.assertErrorLog(FAILED_4887):
                    message = self._upload_as_4887(role_profile, chain)["message"]
                self.assertEqual(self._state_4887(chain), before)
                missing = f"You do not have the permission to cancel Payment Entry {chain['entry']}"
                self.assertIn(missing, message)
                self.assertIn("If you do not have the permission, ask the treasurer to upload these lines", message)
                (logged,) = frappe.get_all(
                    "Error Log", {"method": FAILED_4887, "creation": [">=", since]}, pluck="error"
                )
                self.assertIn(missing, logged)

    def test_the_reason_is_never_empty_and_never_of_another_check(self):
        self.expectErrorLog(FAILED_4887)
        chain = self._debit_4887("NoText")
        for error in (RuntimeError(), frappe.PermissionError()):
            frappe.flags.error_message = "of-another-check-4887"
            since = frappe.utils.now()
            # Mock justified: errors without a text, at a moment that no real input makes fail.
            with patch.object(recon, "reverse_failed_sepa_payment", side_effect=error):
                message = self._upload_4887(chain)["message"]
            self.assertIn(f'"{type(error).__name__}"', message)
            self.assertNotIn("of-another-check-4887", message)
            (logged,) = frappe.get_all(
                "Error Log", {"method": FAILED_4887, "creation": [">=", since]}, pluck="error"
            )
            self.assertIn(f"was undone: {type(error).__name__}\n", logged)
        # Frappe puts the text of its own refusal in the flags only.
        guest_may_not = lambda *args: frappe.has_permission("Payment Entry", "cancel", user="Guest", throw=True)
        with patch.object(recon, "reverse_failed_sepa_payment", side_effect=guest_may_not):
            self.assertIn('"No permission for Payment Entry"', self._upload_4887(chain)["message"])

    def test_a_connection_that_is_really_killed_stops_the_upload_with_the_sentence(self):
        first, second = self._debit_4887("Kill1"), self._debit_4887("Kill2")
        self._create_stored_rows_4887()
        before = [self._state_4887(chain) for chain in (first, second)]

        def kill_4887():
            other = frappe.db.get_connection()
            other.cursor().execute(f"KILL {frappe.db.sql('SELECT CONNECTION_ID()')[0][0]}")
            other.close()

        for name in ("create_failed_payment_record", "process_individual_return"):  # inside a line, between two
            real, calls = getattr(recon, name), []

            def second_time_4887(*args, real=real, calls=calls):
                calls.append(1)
                if len(calls) == 2:
                    kill_4887()
                return real(*args)

            with self.subTest(name), patch.object(recon, name, side_effect=second_time_4887):
                try:
                    with self.assertRaises(recon.ReturnUploadUndone) as stopped:
                        self._upload_4887(first, second)
                    frappe.db.sql("SELECT 1")  # the request still has to write its audit log and roll back
                finally:
                    frappe.db.close()  # or every later test fails; the next query connects again
                self.assertIn("The database stopped the upload and undid it.", str(stopped.exception))
                self.assertEqual([self._state_4887(chain) for chain in (first, second)], before)
