"""#3984: the incremental_update_history_tables step handlers must not swallow 1213/1205.

Siblings of #2969/#3606. Each of the four step handlers ended in ``except Exception`` -> log + flag,
so a deadlock (server already rolled the whole transaction back) or lock wait timeout (unit of work
half-applied) was logged and the orchestration carried on into the next step. Both must propagate.

Injection points are the DB-touching call each step makes itself (a real deadlock needs a second
connection). Not covered: the layers BELOW those calls (``_cleanup_history``,
``DonationHistoryManager._with_doc``, ``PaymentHistoryService.load_payment_history_batched``) have
their own ``except Exception`` and are filed separately.
"""

import traceback
from unittest.mock import patch

import frappe
from frappe.utils import today

from verenigingen.services.member.history.member_history_update_service import (
    get_member_history_update_service,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

LOCK_ERRORS = (frappe.QueryDeadlockError, frappe.QueryTimeoutError)
SERVICE_FILE = "member_history_update_service.py"


class TestHistoryStepsLockErrors3984(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.service = get_member_history_update_service()
        self.member = self.create_test_member(first_name="HistLock", last_name="Steps")
        self.link_member_to_customer(self.member)
        self.member.reload()
        invoice = self.create_test_sales_invoice(
            self.member.name,
            naming_series=f"HL3984-{frappe.generate_hash(length=8).upper()}-.#####",
            status="Draft",
        )
        invoice.submit()
        self.track_doc("Sales Invoice", invoice.name)

    # -- injection helpers (each raises at the call the step itself makes) ------------------

    @staticmethod
    def _raiser(error):
        def boom(*args, **kwargs):
            raise error("injected in the step")

        return boom

    def _inject(self, step, error):
        boom = self._raiser(error)
        if step == "HIST_008":
            self.member.employee = "EMP-3984"  # in memory only: makes the step reach the manager
            return patch(
                "verenigingen.utils.member_history_integrity.HistoryIntegrityManager."
                "cleanup_volunteer_expense_history",
                boom,
            )
        if step == "HIST_001":
            return patch(
                "verenigingen.services.member.donor.donor_member_reconciliation.get_donor_for_member",
                boom,
            )
        if step == "HIST_004":
            return patch(
                "verenigingen.services.member.payment.payment_history_service."
                "PaymentHistoryService.load_payment_history_batched",
                boom,
            )
        # HIST_007: Member.save runs validate; inject there, below the step's own save() call
        return patch.object(type(self.member), "validate", boom)

    def _assert_propagates(self, error, call):
        try:
            call()
        except error as exc:
            frames = [f.filename for f in traceback.extract_tb(exc.__traceback__)]
            self.assertTrue(any(n.endswith(SERVICE_FILE) for n in frames), f"{SERVICE_FILE} not on traceback")
        else:
            self.fail(f"{error.__name__} was swallowed instead of propagating")

    # -- the fix --------------------------------------------------------------------------

    def test_every_step_propagates_lock_errors(self):
        for step in ("HIST_008", "HIST_001", "HIST_004", "HIST_007"):
            for error in LOCK_ERRORS:
                with self.subTest(step=step, error=error.__name__):
                    self.member.reload()
                    with self._inject(step, error):
                        self._assert_propagates(
                            error, lambda: self.service.incremental_update_history_tables(self.member)
                        )

    # -- controls: an ordinary error keeps the log-and-continue contract ------------------------

    def test_ordinary_error_in_each_step_still_returns_a_failed_result_with_its_code(self):
        for step in ("HIST_008", "HIST_001", "HIST_004", "HIST_007"):
            with self.subTest(step=step):
                self.member.reload()
                with self._inject(step, frappe.ValidationError):
                    result = self.service.incremental_update_history_tables(self.member)
                self.assertFalse(result.success)
                self.assertEqual(result.error_code, step)
