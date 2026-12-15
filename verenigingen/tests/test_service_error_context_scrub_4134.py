"""The service error handler must not write call arguments' secrets to the Error Log (#4134).

``BaseService.execute_operation`` and ``execute_with_transaction`` hand
``{"args": args, "kwargs": kwargs}`` to ``handle_service_error``, which f-stringed it into the
Error Log message. ``utils.migration.migration_error_recovery.with_retry`` did the same with
``str(args)`` / ``str(kwargs)``.

Fault injection (stated): a real ``StatelessService`` / ``StatefulService`` subclass runs an
operation that raises ``RuntimeError`` through the REAL ``execute_operation`` /
``execute_with_transaction``; the Error Log row is read back from the database, every field.

Controls: a non-secret keyword value (and a nested one) must still be logged, so a fix that
drops the whole context cannot pass.
"""

import frappe

from verenigingen.services.infrastructure.base_service import StatefulService, StatelessService
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.migration.migration_error_recovery import RetryStrategy, with_retry
from verenigingen.utils.service_error_handler import ServiceError, handle_service_error

ERROR_LOG_FIELDS = ("method", "error", "reference_doctype", "reference_name", "metadata")


class _Stateless4134Service(StatelessService):
    def validate_configuration(self) -> bool:
        return True


class _Stateful4134Service(StatefulService):
    def validate_configuration(self) -> bool:
        return True


class TestServiceErrorContextScrub4134(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        suffix = frappe.generate_hash(length=8)
        self.boom = f"service-exploded-4134-{suffix}"
        self.secret = f"SECRET-VALUE-4134-{suffix}"
        self.visible = f"visible-value-4134-{suffix}"
        # Error Log is MyISAM: a test-body rollback does not remove what it wrote.
        self.addCleanup(lambda: frappe.db.delete("Error Log", {"error": ["like", f"%{self.boom}%"]}))

    def _failing_operation(self, **_kwargs):
        raise RuntimeError(self.boom)

    def _logged_text(self):
        rows = frappe.get_all(
            "Error Log", filters={"error": ["like", f"%{self.boom}%"]}, fields=list(ERROR_LOG_FIELDS)
        )
        self.assertTrue(rows, "the forced failure wrote no Error Log row, so the test proves nothing")
        return "\n".join(str(v) for r in rows for v in r.values())

    def _assert_scrubbed_but_useful(self):
        logged = self._logged_text()
        self.assertNotIn(self.secret, logged)
        self.assertIn(self.visible, logged, "the non-secret argument must stay in the log")

    def _call_kwargs(self):
        return {"token": self.secret, "member": self.visible, "nested": {"api_key": self.secret}}

    def test_execute_operation_does_not_log_a_secret_keyword(self):
        service = _Stateless4134Service("svc4134")
        with self.assertRaises(ServiceError):
            service.execute_operation(self._failing_operation, **self._call_kwargs())
        self._assert_scrubbed_but_useful()

    def test_execute_with_transaction_does_not_log_a_secret_keyword(self):
        service = _Stateful4134Service("svc4134tx")
        with self.assertRaises(ServiceError):
            service.execute_with_transaction(self._failing_operation, **self._call_kwargs())
        self._assert_scrubbed_but_useful()

    def test_a_secret_in_args_is_scrubbed_when_the_caller_names_it_in_a_dict(self):
        """args is a tuple; a dict positional argument is still scrubbed by its keys."""
        with self.assertRaises(ServiceError):
            _Stateless4134Service("svc4134a").execute_operation(
                lambda payload: self._failing_operation(), {"password": self.secret, "m": self.visible}
            )
        self._assert_scrubbed_but_useful()

    def test_a_non_string_key_does_not_make_the_error_handler_raise(self):
        """scrub_metadata calls key.lower(); inside the except handler that must not turn the
        ServiceError into an AttributeError, and no value may be logged unscrubbed."""
        with self.assertRaises(ServiceError):
            _Stateless4134Service("svc4134k").execute_operation(
                lambda data: self._failing_operation(), {1: self.secret}
            )
        self.assertNotIn(self.secret, self._logged_text())

    def test_handle_service_error_with_a_non_string_key_and_raise_error_false(self):
        result = handle_service_error(
            RuntimeError(self.boom), "svc4134", "op", {"kwargs": {1: self.secret}}, raise_error=False
        )
        self.assertFalse(result["success"])
        self.assertNotIn(self.secret, self._logged_text())

    def test_with_retry_does_not_put_a_secret_in_the_error_context(self):
        seen = []

        @with_retry(RetryStrategy(max_retries=1), error_handler=seen.append)
        def migrate_one(**_kwargs):
            raise RuntimeError(self.boom)

        with self.assertRaises(RuntimeError):
            migrate_one(token=self.secret, member=self.visible)
        context = str(seen[0].context)
        self.assertNotIn(self.secret, context)
        self.assertIn(self.visible, context)

    def test_with_retry_survives_a_non_string_key(self):
        seen = []

        @with_retry(RetryStrategy(max_retries=1), error_handler=seen.append)
        def migrate_two(**_kwargs):
            raise RuntimeError(self.boom)

        with self.assertRaises(RuntimeError):  # the original error, not an AttributeError
            migrate_two(data={1: self.secret})
        self.assertNotIn(self.secret, str(seen[0].context))
