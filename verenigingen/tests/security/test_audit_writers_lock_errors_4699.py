# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt

"""#4699: an audit writer must not swallow a 1213/1205 raised by its own INSERT.

After a 1213 the server has discarded the whole transaction; a writer that logs it and returns lets its
caller carry on and report success for work that is gone. Every writer here re-raises the two lock errors
and still logs and swallows anything else. The caller tests cover the broad handlers that sat between a
writer and the transaction owner and would have swallowed the error a second time.

The fault is a real driver error on the audit row's INSERT (``driver_fault``), below every layer of the
writer. Stand-ins are named in the test that uses them.
"""

import inspect
from types import SimpleNamespace
from unittest import mock

import frappe
import MySQLdb

from verenigingen.setup import security_setup
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault, is_write_statement
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.core.security import mollie_security_manager
from verenigingen.verenigingen_payments.core.security.mollie_security_manager import MollieSecurityManager
from verenigingen.verenigingen_payments.doctype.mollie_audit_log.mollie_audit_log import MollieAuditLog
from verenigingen.verenigingen_payments.doctype.sepa_audit_log.sepa_audit_log import SEPAAuditLog
from verenigingen.verenigingen_payments.mollie.services import recurring_donation_charge
from verenigingen.verenigingen_payments.mollie.services import webhook_wrapper_service_unified as webhook_mod
from verenigingen.verenigingen_payments.mollie.utils import webhook_security
from verenigingen.verenigingen_payments.mollie.utils.audit import MollieAuditLogger
from verenigingen.verenigingen_payments.services.batch_processing_service import batch_processing_service
from verenigingen.verenigingen_payments.utils.sepa_utilities import BatchLoggingUtilities

MOLLIE = "`tabMollie Audit Log`"
SEPA = "`tabSEPA Audit Log`"
SEPA_OPERATION = "`tabSEPA Operation Audit Log`"
COMMENT = "`tabComment`"
LOCK_ERRORS = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))


def _audit_insert_fault(table, code):
    """Fail every INSERT into ``table``. A non-lock code is raised as the driver raises it."""
    return driver_fault(
        code,
        predicate=lambda text, args: is_write_statement(text) and table in text,
        persistent=True,
        error_class=None if code in (1213, 1205) else MySQLdb.ProgrammingError,
    )


def _bare_security_manager():
    """Without ``__init__``, which derives (and may store) an encryption key."""
    return MollieSecurityManager.__new__(MollieSecurityManager)


class AuditWriterLockCase(EnhancedTestCase):
    def _assert_lock_errors_propagate(self, call, table):
        for code, error in LOCK_ERRORS:
            with self.subTest(code=code), mock.patch.object(frappe, "log_error"):
                with _audit_insert_fault(table, code) as fired:
                    with self.assertRaises(error):
                        call()
                self.assertEqual(len(fired), 1, f"the audit INSERT must fail once and not be retried: {fired}")

    def _undone(self, call):
        """``call``, then undo its writes: the uncommitted half of a refused save would trip the next one."""

        def run():
            frappe.db.savepoint("probe_4699")
            try:
                call()
            finally:
                frappe.db.rollback(save_point="probe_4699")

        return run

    def _assert_ordinary_error_swallowed(self, call, table):
        """Returns ``(result of call, the text of everything it logged)``."""
        with mock.patch.object(frappe, "log_error") as log_error:
            with mock.patch.object(security_setup.security_logger, "error") as security_error:
                with _audit_insert_fault(table, 1064) as fired:
                    result = call()
        self.assertTrue(fired, "the audit INSERT was never reached")
        return result, f"{log_error.call_args_list}{security_error.call_args_list}"


class TestAuditWritersReraiseLockErrors4699(AuditWriterLockCase):
    def _writers(self):
        """name -> (call, audit table, text the writer logs for an ordinary error)."""
        return {
            "SEPAAuditLog.log_sepa_event": (
                lambda: SEPAAuditLog.log_sepa_event("Batch Generation", None, "probe_4699"),
                SEPA,
                "SEPA audit logging failed",
            ),
            "MollieAuditLogger._create_audit_log": (
                lambda: MollieAuditLogger()._create_audit_log("probe_4699", "security", "probe", {}),
                MOLLIE,
                "Failed to create Mollie audit log",
            ),
            "MollieAuditLog.create_audit_log": (
                lambda: MollieAuditLog.create_audit_log("PROBE_4699", "success"),
                MOLLIE,
                "Failed to create audit log",
            ),
            "MollieSecurityManager._create_audit_log": (
                lambda: _bare_security_manager()._create_audit_log("PROBE_4699", "success"),
                MOLLIE,
                "Failed to create Mollie audit log",
            ),
            "log_webhook_security_event": (
                lambda: webhook_security.log_webhook_security_event("probe_4699", {}),
                MOLLIE,
                "Failed to log webhook security event",
            ),
            "BatchLoggingUtilities.add_to_batch_log": (
                lambda: BatchLoggingUtilities.add_to_batch_log("BATCH-4699", "probe"),
                SEPA_OPERATION,
                "Failed to add batch log entry",
            ),
            "log_security_audit": (
                lambda: security_setup.log_security_audit("probe_4699", {}),
                COMMENT,
                "Failed to log security audit",
            ),
        }

    def test_every_writer_propagates_a_deadlock_and_a_lock_timeout(self):
        for name, (call, table, _logged) in self._writers().items():
            with self.subTest(writer=name):
                self._assert_lock_errors_propagate(call, table)

    def test_every_writer_still_logs_and_swallows_an_ordinary_error(self):
        for name, (call, table, logged) in self._writers().items():
            with self.subTest(writer=name):
                result, text = self._assert_ordinary_error_swallowed(call, table)
                self.assertIsNone(result)
                self.assertIn(logged, text)


class TestAuditWriterCallersDoNotSwallowAgain4699(AuditWriterLockCase):
    def test_mandate_creation(self):
        member = self.create_test_member()
        create = self._undone(lambda: self.create_test_sepa_mandate(member=member.name))
        self._assert_lock_errors_propagate(create, SEPA)

    def test_mandate_creation_survives_an_ordinary_audit_failure(self):
        """The writer itself is replaced by one that raises: the real one swallows an ordinary error first, so
        the hook's own handler would never see it."""
        member = self.create_test_member()
        with mock.patch.object(frappe, "log_error") as log_error, mock.patch.object(
            SEPAAuditLog, "log_mandate_creation", side_effect=ValueError("probe 4699")
        ) as writer:
            mandate = self.create_test_sepa_mandate(member=member.name)
        writer.assert_called_once()
        self.assertIn("probe 4699", str(log_error.call_args_list))
        self.assertTrue(frappe.db.exists("SEPA Mandate", mandate.name))

    def test_mandate_status_change_survives_an_ordinary_audit_failure(self):
        mandate = self.create_test_sepa_mandate(member=self.create_test_member().name)
        doc = frappe.get_doc("SEPA Mandate", mandate.name)
        doc.status = "Cancelled"
        with mock.patch.object(frappe, "log_error") as log_error, mock.patch.object(
            SEPAAuditLog, "log_sepa_event", side_effect=ValueError("probe 4699")
        ) as writer:
            doc.save()
        writer.assert_called_once()
        self.assertIn("probe 4699", str(log_error.call_args_list))
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Cancelled")

    def test_mandate_status_change(self):
        mandate = self.create_test_sepa_mandate(member=self.create_test_member().name)

        def cancel():
            doc = frappe.get_doc("SEPA Mandate", mandate.name)
            doc.status = "Cancelled"
            doc.save()

        self._assert_lock_errors_propagate(self._undone(cancel), SEPA)

    def _create_financial_entries(self):
        """The Mollie bank-account config is stubbed to an error: the first path that writes an audit row,
        before anything is fetched from Mollie."""
        creator = mock.Mock()
        creator.get_mollie_bank_account_config.return_value = {"error": "probe 4699"}
        with mock.patch.object(webhook_mod, "get_bank_transaction_creator", return_value=creator):
            return webhook_mod.UnifiedWebhookWrapperService()._create_donation_financial_entries(
                SimpleNamespace(name="DON-4699"), {"id": "tr_4699"}
            )

    def test_donation_financial_entries(self):
        self._assert_lock_errors_propagate(self._create_financial_entries, MOLLIE)

    def test_donation_financial_entries_still_report_failure_on_an_ordinary_error(self):
        """A plain error raised by the writer itself (the real one swallows it) stops at ``_log_webhook_event``.
        Raised by that method, it reaches the handler of ``_create_donation_financial_entries``, which reports
        it with a second audit row."""
        with mock.patch.object(
            MollieAuditLogger, "_create_audit_log", side_effect=ValueError("probe 4699")
        ) as writer:
            self.assertIsNone(self._create_financial_entries())
        writer.assert_called_once()

        with mock.patch.object(frappe, "log_error") as log_error, mock.patch.object(
            webhook_mod.UnifiedWebhookWrapperService,
            "_log_webhook_event",
            side_effect=[ValueError("probe 4699"), None],
        ) as log_event:
            self.assertIsNone(self._create_financial_entries())
        self.assertEqual(log_event.call_count, 2)
        self.assertIn("probe 4699", str(log_error.call_args_list))

    def test_recurring_charge_audit(self):
        self._assert_lock_errors_propagate(
            lambda: recurring_donation_charge._audit("tr_4699", "probe_4699", "probe", {}), MOLLIE
        )

    def test_encryption_key_is_not_reported_unstored(self):
        """The key is committed before the audit row is written, so a lock error on that row must not become
        the critical "could not persist" alert. The key write and its commit are stubbed: Mollie Settings is
        shared by the whole site."""
        manager = _bare_security_manager()
        manager.settings = mock.Mock()
        manager.settings.get_password.return_value = None
        with mock.patch.object(manager, "_create_security_alert") as alert, mock.patch.object(
            frappe.db, "set_value"
        ), mock.patch.object(frappe.db, "commit"):
            self._assert_lock_errors_propagate(manager._get_or_create_encryption_key, MOLLIE)
        alert.assert_not_called()

    def test_rotate_api_keys(self):
        """The writer is stubbed: its row is refused before the INSERT, because the doctype has no status
        "skipped", so an INSERT fault cannot be reached through this caller."""
        for _code, error in LOCK_ERRORS:
            manager = _bare_security_manager()
            with self.subTest(error=error.__name__), mock.patch.object(
                manager, "_create_audit_log", side_effect=error("probe 4699")
            ):
                with self.assertRaises(error):
                    manager.rotate_api_keys()

    def test_fallback_key_cleanup_job(self):
        """Mollie Settings and the manager's key derivation are stubbed (shared Single)."""
        settings = SimpleNamespace(fallback_key_expiry="2020-01-01 00:00:00", db_set=mock.Mock())
        with mock.patch.object(frappe, "get_single", return_value=settings), mock.patch.object(
            frappe.db, "set_value"
        ), mock.patch.object(MollieSecurityManager, "__init__", return_value=None):
            self._assert_lock_errors_propagate(mollie_security_manager.cleanup_fallback_key, MOLLIE)

    def test_batch_totals(self):
        batch = SimpleNamespace(name="BATCH-4699", invoices=[])
        self._assert_lock_errors_propagate(
            lambda: batch_processing_service.calculate_batch_totals_optimized(batch), SEPA_OPERATION
        )

    def test_security_endpoints(self):
        """The undecorated bodies, with ``update_site_config`` stubbed (it writes the site's config file).
        The caller sends a valid CSRF token, so the token check is the real one."""

        def with_valid_token(endpoint):
            def run():
                frappe.local.form_dict["csrf_token"] = "token-4699"
                return inspect.unwrap(endpoint)()

            return run

        self.addCleanup(frappe.local.form_dict.pop, "csrf_token", None)
        # Mock justified: update_site_config rewrites this site's site_config.json on disk.
        with mock.patch("frappe.installer.update_site_config"), mock.patch.dict(
            frappe.local.session.data, {"csrf_token": "token-4699"}
        ):
            for endpoint in (
                security_setup.enable_csrf_protection,
                security_setup.check_current_security_status,
                security_setup.apply_production_security,
            ):
                with self.subTest(endpoint=endpoint.__name__):
                    self._assert_lock_errors_propagate(with_valid_token(endpoint), COMMENT)
