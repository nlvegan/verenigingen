"""#4101: MemberFinancialHistoryManager must not swallow a 1213/1205 raised at its own work.

``add_or_update_entry`` takes ``SELECT ... FOR UPDATE`` on the owning row -- the most realistic
deadlock site of the dues-invoice history path -- and its ``except Exception`` logged the error
and returned False. ``bulk_update_payment_history`` then set ``wrote_for_member`` and committed.
A 1213 has already rolled the whole transaction back, so that commit sealed a discarded unit
of work; ``_save_with_retry`` made it worse by RETRYING a 1213 in place (savepoints are gone).

Fault injection is BELOW every swallowing layer: at the driver, on the ``FOR UPDATE`` reload (the
lock), at ``Document.update_child_table`` (the write) and in the entry builder -- never at
``add_or_update_entry`` itself, which is the layer under test.
"""

import traceback
from unittest.mock import MagicMock, patch

import frappe
import MySQLdb

from verenigingen.services.billing.bulk_invoice_generation_service import (
    get_bulk_invoice_generation_service,
)
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.member_financial_history_manager import MemberFinancialHistoryManager

LOCK_ERRORS_4101 = (frappe.QueryDeadlockError, frappe.QueryTimeoutError)
MANAGER_FILE_4101 = "member_financial_history_manager.py"


class TestHistoryManagerLockErrors4101(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="Hist4101", last_name="Probe")
        self.manager = MemberFinancialHistoryManager(self.member, "payment_history")
        self.entry_4101 = {"invoice": "INV-4101-NEW"}

    def _lock_raising_4101(self, error):
        """Raise ``error`` from the manager's locking read (the ``FOR UPDATE`` reload of #4597) only.

        Injected at the MariaDB driver by the shared fixture, below every layer under test; since
        #4597 the lock is the reload's own ``SELECT ... FOR UPDATE``, no longer a ``get_value``.
        Yields the ``Firings`` list."""
        code = {frappe.QueryDeadlockError: 1213, frappe.QueryTimeoutError: 1205}.get(error, 1064)
        return driver_fault(
            code,
            frames=("_lock_and_reload",),
            match="`tabMember`",
            predicate=lambda text, args: "FOR UPDATE" in text,
            error_class=None if code != 1064 else MySQLdb.ProgrammingError,
        )

    def _raised_through_manager_4101(self, error, call):
        """Run ``call`` expecting ``error``; return it with its traceback intact.

        assertRaises strips ``__traceback__``, so the frame check needs a manual try/except."""
        try:
            call()
        except error as exc:
            self._assert_manager_frame_4101(exc)
            return exc
        self.fail(f"{error.__name__} was swallowed")

    def _assert_manager_frame_4101(self, exc):
        frames = [f.filename for f in traceback.extract_tb(exc.__traceback__)]
        self.assertTrue(
            any(f.endswith(MANAGER_FILE_4101) for f in frames),
            f"the error did not travel through the manager: {frames}",
        )

    def test_lock_error_propagates_from_add_or_update_entry(self):
        for error in LOCK_ERRORS_4101:
            with self.subTest(error=error.__name__):
                with self._lock_raising_4101(error) as calls:
                    self._raised_through_manager_4101(
                        error,
                        lambda: self.manager.add_or_update_entry(
                            "INV-4101-NEW", lambda: self.entry_4101, "invoice"
                        ),
                    )
                self.assertEqual(len(calls), 1, "the lock was not attempted exactly once")

    def test_ordinary_error_at_the_lock_is_still_false(self):
        """CONTROL: the same injection with a non-DB error keeps the logged-and-False contract."""
        self.expectErrorLog("Financial History Update Error")
        with self._lock_raising_4101(frappe.ValidationError) as calls:
            self.assertIs(
                self.manager.add_or_update_entry("INV-4101-NEW", lambda: self.entry_4101, "invoice"), False
            )
        self.assertEqual(len(calls), 1, "the injection was never reached")

    def test_builder_lock_error_propagates(self):
        for error in LOCK_ERRORS_4101:
            with self.subTest(error=error.__name__):

                def builder(_error=error):
                    raise _error("injected in the entry builder (#4101)")

                with self.assertRaises(error):
                    self.manager.add_or_update_entry("INV-4101-NEW", builder, "invoice")

    def test_save_is_not_retried_and_propagates(self):
        """A 1213 at the write used to be retried in place, three times, then reported as False."""
        for error in LOCK_ERRORS_4101:
            with self.subTest(error=error.__name__):
                with patch.object(
                    self.member, "update_child_table", side_effect=error("injected at the write (#4101)")
                ) as write, patch("time.sleep"):
                    self._raised_through_manager_4101(
                        error,
                        lambda: self.manager.add_or_update_entry(
                            "INV-4101-NEW", lambda: self.entry_4101, "invoice"
                        ),
                    )
                self.assertEqual(write.call_count, 1, "a non-resumable error was retried in place")

    def test_ordinary_error_at_the_write_is_still_retried_then_false(self):
        """CONTROL: an ordinary write failure is still retried (3 tries x 5 outer attempts) and False."""
        self.expectErrorLog()
        with patch.object(
            self.member, "update_child_table", side_effect=frappe.ValidationError("ordinary")
        ) as write, patch("time.sleep"):
            self.assertIs(
                self.manager.add_or_update_entry("INV-4101-NEW", lambda: self.entry_4101, "invoice"), False
            )
        self.assertGreater(write.call_count, 1)

    def test_remove_and_update_field_propagate_a_write_error(self):
        for error in LOCK_ERRORS_4101:
            for name in ("remove_entry", "update_entry_field"):
                with self.subTest(error=error.__name__, method=name):
                    self.member.set("payment_history", [])
                    self.member.append("payment_history", {"invoice": "INV-4101-OLD"})
                    self.member.update_child_table("payment_history")  # the manager re-reads the row (#4597)
                    args = ("INV-4101-OLD",) + (({"invoice": "INV-4101-OLD"},) if name == "update_entry_field" else ())
                    with patch.object(
                        self.member, "update_child_table", side_effect=error("injected at the write (#4101)")
                    ), patch("time.sleep"):
                        with self.assertRaises(error):
                            getattr(self.manager, name)(*args)

    def test_ordinary_error_in_remove_and_update_field_is_still_false(self):
        """CONTROL for the two siblings."""
        for name in ("remove_entry", "update_entry_field"):
            with self.subTest(method=name):
                self.expectErrorLog()
                self.member.set("payment_history", [])
                self.member.append("payment_history", {"invoice": "INV-4101-OLD"})
                self.member.update_child_table("payment_history")  # the manager re-reads the row (#4597)
                args = ("INV-4101-OLD",) + (({"invoice": "INV-4101-OLD"},) if name == "update_entry_field" else ())
                with patch.object(
                    self.member, "update_child_table", side_effect=frappe.ValidationError("ordinary")
                ), patch("time.sleep"):
                    self.assertIs(getattr(self.manager, name)(*args), False)

    def test_bulk_update_payment_history_aborts_instead_of_committing(self):
        """The harm named in the issue, through the real service: nothing is marked written or committed."""
        service = get_bulk_invoice_generation_service()
        for error in LOCK_ERRORS_4101:
            with self.subTest(error=error.__name__):
                commit = MagicMock()
                with self._lock_raising_4101(error) as calls, patch.object(
                    frappe.db, "commit", commit
                ), self.assertRaises(error):
                    service.bulk_update_payment_history(
                        {self.member.name}, [{"member_id": self.member.name, "invoice": "INV-4101-NEW"}]
                    )
                self.assertEqual(len(calls), 1, "the lock was never reached through the service")
                commit.assert_not_called()
