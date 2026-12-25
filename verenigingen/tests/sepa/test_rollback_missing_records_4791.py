"""A batch rollback says which of its own records are missing (#4791).

The errors come from the database driver (``driver_fault``), below every handler of the real path. Only the
mail service and its recipients are replaced.
"""

import ast
import inspect
from contextlib import nullcontext
from unittest.mock import patch

import frappe
from MySQLdb import ProgrammingError

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.tests.support.non_resumable_ast import catches_bare_exception
from verenigingen.verenigingen_payments.utils import sepa_rollback_manager as srm

AUDIT = "INSERT INTO `tabSEPA_Rollback_Audit`"
COMPENSATION = "INSERT INTO `tabSEPA_Compensation_Transaction`"
COMPENSATION_STATUS = "UPDATE `tabSEPA_Compensation_Transaction`"
OPERATION_STATUS = "UPDATE `tabSEPA_Rollback_Operation`"
# 1213 undoes the open transaction, as MariaDB does.
LOCK_ERRORS = ({"code": 1213, "rollback_sql": "ROLLBACK"}, {"code": 1020}, {"code": 1205})


def _is_commit(text, args):
    return text.strip().lower().startswith("commit")


class TestRollbackMissingRecords4791(SecondDebitBase4741):
    def _rolled_back_4791(self, invoices=1, first=None, **fault):
        """Roll back a paid batch while ``fault`` is active; what the caller, the mail and the tables say.

        ``first``: another fault, on a statement that then does not reach ``fault``."""
        earlier, self._customers_4741 = self._customers_4741, []
        try:
            chains = [self._chain_4741(f"RollbackRecords{n}") for n in range(invoices)]
            batch = self._submitted_batch_4741(*chains)
            batch.mark_invoices_as_paid()
        finally:
            self._customers_4741 = earlier + self._customers_4741
        self.invoices_4791 = [chain["invoice"].name for chain in chains]
        mails, raised, result = [], None, None
        with (
            patch.object(srm, "get_email_service") as service,
            patch.object(
                srm.SEPARollbackManager, "_get_notification_recipients", return_value=["a4791@test.invalid"]
            ),
        ):
            service.return_value.send_simple_email.side_effect = lambda **mail: mails.append(mail)
            with (
                driver_fault(**fault) as fired,
                driver_fault(**first) if first else nullcontext([True]) as fired_first,
            ):
                try:
                    result = self._rollback_4741(batch.name)
                except Exception as e:
                    raised = e
        self.assertTrue(fired and fired_first, "the fault was never reached")
        frappe.db.rollback()  # only what was committed counts
        rows = {}
        for table, column in (
            ("Rollback_Operation", "status"),
            ("Rollback_Audit", "action"),
            ("Compensation_Transaction", "status"),
        ):
            rows[table] = sorted(
                r[0]
                for r in frappe.db.sql(
                    f"SELECT {column} FROM `tabSEPA_{table}` WHERE operation_id LIKE %s", f"%{batch.name}%"
                )
            )
        return frappe._dict(
            result=result,
            raised=raised,
            mails=mails,
            operation=rows["Rollback_Operation"],
            audit=rows["Rollback_Audit"],
            compensation=rows["Compensation_Transaction"],
            batch=frappe.db.get_value("Direct Debit Batch", batch.name, "status"),
        )

    def _assert_finished_4791(self, seen, *missing):
        """Success, and every missing record is named in the result, its message and the mail."""
        self.assertIsNone(seen.raised)
        self.assertIs(seen.result["success"], True)
        self.assertEqual(seen.batch, "Rolled Back")
        self.assertEqual(len(seen.result["missing_records"]), len(missing), seen.result["missing_records"])
        (mail,) = seen.mails
        self.assertEqual("records missing" in mail["subject"], bool(missing), mail["subject"])
        for name in missing:
            for text in ("; ".join(seen.result["missing_records"]), seen.result["message"], mail["message"]):
                self.assertIn(name, text)
        if not missing:
            self.assertNotIn("missing", seen.result["message"] + mail["message"])

    def test_a_missing_audit_row_is_named(self):
        for skip, action in ((0, "rollback_initiated"), (1, "rollback_steps_executed")):
            for error in (*LOCK_ERRORS, {"code": 1146, "error_class": ProgrammingError}):
                with self.subTest(action=action, code=error["code"]):
                    seen = self._rolled_back_4791(match=AUDIT, skip=skip, **error)
                    self._assert_finished_4791(seen, action)
                    self.assertNotIn(action, seen.audit)
                    self.assertEqual(seen.operation, ["completed"])

    def test_the_other_records_are_written_at_the_second_attempt(self):
        for statement in (OPERATION_STATUS, COMPENSATION, COMPENSATION_STATUS):
            for error in LOCK_ERRORS:
                with self.subTest(statement=statement, code=error["code"]):
                    seen = self._rolled_back_4791(match=statement, **error)
                    self._assert_finished_4791(seen)
                    self.assertEqual((seen.operation, seen.compensation), (["completed"], ["completed"]))

    def test_the_other_records_are_named_when_the_second_attempt_fails_too(self):
        for statement, name, operation, compensation in (
            (OPERATION_STATUS, "status of rollback operation", ["pending"], ["completed"]),
            (COMPENSATION, "compensation row of invoice", ["completed"], []),
            (COMPENSATION_STATUS, "status of the compensation row of invoice", ["completed"], ["pending"]),
        ):
            for error in LOCK_ERRORS[:1]:  # the test above has every code
                with self.subTest(statement=statement, code=error["code"]):
                    seen = self._rolled_back_4791(match=statement, persistent=True, **error)
                    self._assert_finished_4791(seen, name)
                    self.assertEqual((seen.operation, seen.compensation), (operation, compensation))

    def test_an_action_that_failed_is_named(self):
        seen = self._rolled_back_4791(match=COMPENSATION_STATUS, code=1146, error_class=ProgrammingError)
        self._assert_finished_4791(seen, "status of the compensation row of invoice")
        self.assertEqual(seen.compensation, ["failed"])

    def test_an_action_that_succeeds_at_the_second_attempt_is_not_named(self):
        """The first attempt fails, and so does storing that it failed."""
        failed = {"match": COMPENSATION_STATUS, "code": 1146, "error_class": ProgrammingError}
        for fault in (
            {"match": COMPENSATION_STATUS},
            {"frames": {"execute_action"}, "predicate": _is_commit},
        ):
            with self.subTest(fault=fault):
                seen = self._rolled_back_4791(first=failed, code=1205, **fault)
                self._assert_finished_4791(seen)
                self.assertEqual(seen.compensation, ["completed"])

    def test_an_error_on_the_commit(self):
        for frame, missing in (
            ("_create_audit_entry", ["rollback_initiated"]),
            ("_update_operation_status", []),
            ("store_row", []),
            ("execute_action", []),
        ):
            for error in LOCK_ERRORS[::2]:  # 1205 leaves the row in the open transaction
                with self.subTest(frame=frame, code=error["code"]):
                    seen = self._rolled_back_4791(frames={frame}, predicate=_is_commit, **error)
                    self._assert_finished_4791(seen, *missing)
                    self.assertEqual((seen.operation, seen.compensation), (["completed"], ["completed"]))
                    self.assertEqual("rollback_initiated" in seen.audit, not missing)

    def test_a_commit_that_did_store_the_row_gives_no_second_row(self):
        seen = self._rolled_back_4791(
            frames={"store_row"}, predicate=_is_commit, code=1213, rollback_sql="COMMIT"
        )
        self._assert_finished_4791(seen)
        self.assertEqual(seen.compensation, ["completed"])

    def test_a_lock_error_while_the_batch_is_read_is_not_batch_not_found(self):
        seen = self._rolled_back_4791(frames={"_get_batch_info"}, code=1205)
        self.assertIsInstance(seen.raised, frappe.QueryTimeoutError)

    def test_every_invoice_gets_its_own_row(self):
        seen = self._rolled_back_4791(invoices=2, match=COMPENSATION, **LOCK_ERRORS[0])
        self._assert_finished_4791(seen)
        self.assertEqual(seen.compensation, ["completed", "completed"])

    def test_every_invoice_without_a_row_is_named(self):
        seen = self._rolled_back_4791(invoices=2, match=COMPENSATION, persistent=True, **LOCK_ERRORS[0])
        self._assert_finished_4791(seen, *self.invoices_4791)
        self.assertEqual(seen.compensation, [])
        self.assertIs(seen.result["rollback_details"]["compensation_result"]["success"], False)

    def test_a_failed_rollback_names_its_missing_record_and_is_not_called_done(self):
        seen = self._rolled_back_4791(
            match=AUDIT, first={"frames": {"_rollback_batch_status"}, "code": 1205}, **LOCK_ERRORS[0]
        )
        self.assertEqual((seen.result["success"], seen.operation), (False, ["failed"]))
        (mail,) = seen.mails
        self.assertIn("Failed (records missing)", mail["subject"])
        for text in (seen.result["message"], mail["message"]):
            self.assertIn("rollback_initiated", text)
            self.assertNotIn("The rollback itself is done", text)

    def test_a_missing_status_is_named_with_what_it_should_be(self):
        failed = {"frames": {"_rollback_batch_status"}, "code": 1205}
        for first, status in ((None, "completed"), (failed, "failed")):
            with self.subTest(status=status):
                seen = self._rolled_back_4791(
                    match=OPERATION_STATUS, persistent=True, first=first, **LOCK_ERRORS[0]
                )
                self.assertEqual((seen.result["success"], seen.operation), (first is None, ["pending"]))
                (mail,) = seen.mails
                for text in (seen.result["message"], mail["message"]):
                    self.assertIn(f"(should be {status})", text)

    def test_no_broad_handler_hides_the_end_of_the_job(self):
        checked = 0
        for function in ast.walk(ast.parse(inspect.getsource(srm))):
            if not isinstance(function, ast.FunctionDef):
                continue
            for handler in ast.walk(function):
                if isinstance(handler, ast.ExceptHandler) and catches_bare_exception(handler):
                    checked += 1
                    source = ast.unparse(handler)
                    self.assertTrue(
                        "reraise_if_job_timeout(e)" in source or source.rstrip().endswith("raise"),
                        f"{function.name}, line {handler.lineno}",
                    )
        self.assertGreater(checked, 15)
