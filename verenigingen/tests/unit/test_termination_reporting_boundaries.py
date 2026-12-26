"""A non-resumable DB error stays recognisable at the termination reporting boundaries (#475).

#470 fixed *whether* a termination abandons its unit of work on a 1205/1213: forty-four
handlers under ``services/termination/`` now re-raise. This module is about *how* that
failure is then reported. Five frames above the fix converted the error back into something
a caller cannot distinguish from an ordinary failure, which puts the guarantee back where it
started one frame higher up.

The five, and what each did before this change::

    TerminationExecutionService.execute      frappe.throw()  -> ValidationError, class lost
    MijnRoodTerminationSyncService           except Exception -> {"success": False}
    api/termination_api                      except Exception -> {"success": False}, HTTP 200
    utils/safe_child_table_update            except Exception -> HistoryOperationResult(False)
    api/suspension_api (two frames)          except Exception -> per-member dict, loop continues

``QueryDeadlockError`` and ``QueryTimeoutError`` derive directly from ``Exception`` and are
**not** subclasses of ``ValidationError`` (measured, not read) -- which is why boundary 1's
``frappe.throw`` genuinely destroys the class rather than merely renaming it, and why the
guards below can sit above the existing ``frappe.ValidationError`` handlers without changing
which of those ever fires.

**Boundaries 1 and 2 are coupled, and the order matters.** Fixing MijnRood alone is a no-op:
the execution service masks the class one frame below it, so an
``except NON_RESUMABLE_DB_ERRORS`` clause there could never match. That is why they land
together, and why ``test_the_class_survives_the_service_so_mijnrood_can_see_it`` asserts the
composition rather than each half separately.

**What these tests inject is the exception CLASS, not contention** -- the same caveat as the
#470 module. No real 1213 is produced, so nothing here shows InnoDB picking this transaction
as the victim. What is demonstrated is which frame catches, what it hands its caller, and
what runs afterwards. Every non-resumable test has an ordinary-``Exception`` twin, because
without one each assertion is equally consistent with "this frame now propagates everything",
which is a different and wrong change: the structured failure dicts are load-bearing for
ordinary errors and every control below pins one.
"""

from unittest.mock import patch

import frappe
from frappe.utils import today

from verenigingen.tests.support.non_resumable_errors import (
    deadlock as _deadlock,
    lock_wait_timeout as _timeout,
    statement_timeout as _statement_timeout,
)
from verenigingen.tests.support.termination_request import create_termination_request
from verenigingen.tests.utils.base import VereningingenTestCase


class TestTerminationExecutionServiceReportsTheClass(VereningingenTestCase):
    """Boundary 1. ``_handle_error`` ends in ``frappe.throw``, which raises ValidationError."""

    def setUp(self):
        super().setUp()
        self.member = self.create_test_member()
        self.request = create_termination_request(self, self.member.name, "reporting boundary (#475)")
        self.request.db_set("status", "Approved")
        frappe.db.commit()
        self.addCleanup(frappe.db.commit)

    def _service_over(self, error):
        """Patch the operation list's execution, leaving execute()'s own handler real."""
        from verenigingen.services.termination.termination_execution_service import (
            TerminationExecutionService,
        )

        return TerminationExecutionService(), patch.object(
            TerminationExecutionService, "execute_system_updates", side_effect=error
        )

    def test_a_deadlock_leaves_the_service_as_itself(self):
        service, exploding = self._service_over(_deadlock())
        with exploding:
            with self.assertRaises(frappe.QueryDeadlockError):
                service.execute(self.request)

    def test_a_lock_wait_timeout_leaves_the_service_as_itself(self):
        """1205 is the other member of the class, and the one #475 notes is reachable today."""
        service, exploding = self._service_over(_timeout())
        with exploding:
            with self.assertRaises(frappe.QueryTimeoutError):
                service.execute(self.request)

    def test_an_ordinary_failure_still_leaves_the_service_as_a_validation_error(self):
        """CONTROL. Admins get one uniform, translated ValidationError for ordinary failures
        and that must survive -- without this the tests above are equally consistent with
        "the service stopped calling _handle_error at all"."""
        service, exploding = self._service_over(Exception("ordinary failure"))
        with exploding:
            with self.assertRaises(frappe.ValidationError):
                service.execute(self.request)

    def test_the_status_is_still_reverted_for_retry_after_a_deadlock(self):
        """The recovery ``_handle_error`` exists to do must not be lost by re-raising earlier.

        Reverting to Approved is what enables the operator's retry; a guard that returned
        before the recovery would trade one defect for another.

        **This test was vacuous on its first version and the mutation that caught it is worth
        recording.** It let ``_rollback_savepoint`` run for real, and that call *itself* undoes
        the ``status = "Executed"`` save -- so the assertion was already satisfied before
        ``_record_failure_for_retry`` was reached, and deleting that call left the test green.
        It asserted an outcome the code under test did not produce.

        So the savepoint rollback is stubbed out here, which is not a convenience: it is the
        post-1213 reality this recovery exists for. ``transaction_errors`` records that a 1213
        discards the savepoints too, so ``rollback(save_point=...)`` raises 1305 and undoes
        nothing -- leaving the status written and the revert the only thing that can clear it.
        """
        from verenigingen.services.termination.termination_execution_service import (
            TerminationExecutionService,
        )

        status_at_failure = []

        def explode_after_the_save(service, name):
            # The step right after the save. Exploding before it would leave the status
            # unwritten, and then there is nothing for the recovery to revert.
            status_at_failure.append(
                frappe.db.get_value("Membership Termination Request", self.request.name, "status")
            )
            raise _deadlock()

        service = TerminationExecutionService()
        with patch.object(
            TerminationExecutionService,
            "execute_system_updates",
            return_value={"actions_taken": [], "errors": []},
        ), patch.object(
            TerminationExecutionService, "_rollback_savepoint", lambda self, name: None
        ), patch.object(
            TerminationExecutionService, "_release_savepoint_safe", explode_after_the_save
        ):
            with self.assertRaises(frappe.QueryDeadlockError):
                service.execute(self.request)

        self.assertEqual(status_at_failure, ["Executed"], "precondition: the status was written")

        self.assertEqual(
            frappe.db.get_value("Membership Termination Request", self.request.name, "status"),
            "Approved",
            "the status revert that enables retry was lost when the guard re-raised",
        )
        # The audit row rides the SAME save() as the revert -- add_entry only appends -- so
        # this is the other half of the one recovery, not a second one. An operator who sees a
        # request bounced back to Approved with no entry has no way to learn why.
        self.assertTrue(
            frappe.db.exists(
                "Termination Audit Entry",
                {"parent": self.request.name, "action": "Execution Failed"},
            ),
            "the failure was never audited, so the reverted request carries no reason",
        )
        # The success entry was stored by the save that the lost savepoint could not undo (#4781).
        self.assertFalse(
            frappe.db.exists(
                "Termination Audit Entry",
                {"parent": self.request.name, "action": "Termination Executed"},
            ),
            "the audit trail says the failed termination was executed",
        )



class TestMijnRoodSyncReportsTheClass(VereningingenTestCase):
    """Boundary 2, and the one #475 calls the most important.

    ``dispatcher.apply_event`` was deliberately given an ``except NON_RESUMABLE_DB_ERRORS``
    clause that rolls back, records and re-raises, with a comment saying every such clause
    below it re-raises so this frame must too. That clause could never fire for the
    termination path, because this service converted the exception into a return value one
    frame below it -- and the dispatcher then took its **success-path** branch:
    ``event.save()`` followed by ``frappe.db.commit()``, making the half-applied termination
    durable. Not the generic ``except`` branch, which at least rolls back.
    """

    def setUp(self):
        super().setUp()
        self.service = self._sync_service()

    @staticmethod
    def _sync_service():
        from verenigingen.mijnrood_sync.services.event_application.termination_sync_service import (
            MijnRoodTerminationSyncService,
        )

        return MijnRoodTerminationSyncService()

    def _handle_over(self, error):
        """Drive ``_check_and_handle_termination`` to the execute() call and explode there."""
        from verenigingen.services.termination.termination_execution_service import (
            TerminationExecutionService,
        )

        member = self.create_test_member()
        event = frappe.get_doc(
            {
                "doctype": "MijnRood Sync Event",
                "event_type": "Changed",
                "status": "Approved",
                "mijnrood_table": "admin_member",
                "mijnrood_row_id": 1,
                "linked_member": member.name,
            }
        )
        event.insert()
        self.track_doc("MijnRood Sync Event", event.name)

        changed = [{"field": "current_membership_status_id", "old": self._active_id(), "new": self._terminated_id()}]
        return (
            event,
            changed,
            patch.object(TerminationExecutionService, "execute", side_effect=error),
        )

    @staticmethod
    def _active_id():
        from verenigingen.mijnrood_sync.field_mapping import get_active_status_ids

        return sorted(get_active_status_ids())[0]

    @staticmethod
    def _terminated_id():
        from verenigingen.mijnrood_sync.field_mapping import get_terminated_status_ids

        return sorted(get_terminated_status_ids())[0]

    def test_a_deadlock_propagates_so_the_dispatchers_clause_can_fire(self):
        event, changed, exploding = self._handle_over(_deadlock())
        with exploding:
            with self.assertRaises(frappe.QueryDeadlockError):
                self.service._check_and_handle_termination(event, {}, {"id": 1}, changed)

    def test_the_class_survives_the_service_so_mijnrood_can_see_it(self):
        """The composition, through BOTH real frames -- the point of landing them together.

        The two tests above patch ``TerminationExecutionService.execute`` itself, so they
        pin this frame's handler while saying nothing about whether a real 1213 ever
        arrives here as itself. It does not, unless boundary 1 is also fixed: the service's
        ``_handle_error`` ends in ``frappe.throw``. So this drives the genuine service --
        exploding inside ``execute_system_updates``, below its handler -- and asserts the
        class is still a deadlock two frames later. Revert either fix alone and this reddens.
        """
        from verenigingen.services.termination.termination_execution_service import (
            TerminationExecutionService,
        )

        event, changed, _unused = self._handle_over(_deadlock())
        with patch.object(
            TerminationExecutionService, "execute_system_updates", side_effect=_deadlock()
        ):
            with self.assertRaises(frappe.QueryDeadlockError):
                self.service._check_and_handle_termination(event, {}, {"id": 1}, changed)

    def test_an_ordinary_execution_failure_is_still_reported_as_a_result_dict(self):
        """CONTROL. A failed execution that is not a DB error must still leave the created
        request recorded and let the dispatcher mark the event -- that is the whole reason
        this handler exists."""
        event, changed, exploding = self._handle_over(Exception("ordinary failure"))
        with exploding:
            result = self.service._check_and_handle_termination(event, {}, {"id": 1}, changed)

        self.assertIsNotNone(result, "the ordinary failure stopped being reported at all")
        self.assertFalse(result["success"])
        self.assertIn("execution failed", result["message"])


class TestTerminationApiReportsTheClass(VereningingenTestCase):
    """Boundary 3. ``@critical_api`` logs and re-raises (measured), so a raise here really
    does reach Frappe rather than being converted by the decorator stack."""

    def setUp(self):
        super().setUp()
        self.member = self.create_test_member()
        frappe.db.commit()
        self.addCleanup(frappe.db.commit)

    @staticmethod
    def _exploding_status_update(error):
        return patch(
            "verenigingen.utils.termination_integration.update_member_status_safe",
            side_effect=error,
        )

    def _terminate(self):
        from verenigingen.api.termination_api import execute_safe_termination

        return execute_safe_termination(self.member.name, "Voluntary", today())

    def test_a_deadlock_is_not_answered_with_a_200(self):
        with self._exploding_status_update(_deadlock()):
            with self.assertRaises(frappe.QueryDeadlockError):
                self._terminate()

    def test_an_ordinary_failure_is_still_answered_with_a_structured_result(self):
        """CONTROL. The structured failure dict is this endpoint's contract for ordinary
        errors and is what the desk UI renders."""
        with self._exploding_status_update(Exception("ordinary failure")):
            result = self._terminate()

        self.assertFalse(result["success"])
        self.assertIn("error", result)


class TestSafeChildTableUpdateReportsTheClass(VereningingenTestCase):
    """Boundary 4. ``BaseHistoryManager._with_doc`` was given an
    ``except NON_RESUMABLE_DB_ERRORS: raise`` by #460 precisely so callers would see these --
    but the swallow sits *outside* that guard, in the helper ``_with_doc`` delegates the
    write to, so it never fired for that call.
    """

    def setUp(self):
        super().setUp()
        self.member = self.create_test_member()

    def _update_over(self, error):
        from verenigingen.utils.history_manager_utils import safe_child_table_update

        doc = frappe.get_doc("Member", self.member.name)
        return doc, safe_child_table_update, patch.object(
            type(doc), "update_child_table", side_effect=error
        )

    def test_a_deadlock_writing_the_child_table_propagates(self):
        doc, update, exploding = self._update_over(_deadlock())
        with exploding:
            with self.assertRaises(frappe.QueryDeadlockError):
                update(doc, "payment_history", "deadlock (#475)", "Member:write")

    def test_a_statement_timeout_writing_the_child_table_propagates(self):
        """#1352. Same boundary as the deadlock test above, for the ONE non-resumable
        condition that is not isinstance-matchable (see non_resumable_errors.statement_timeout):
        NON_RESUMABLE_DB_ERRORS cannot catch it by type, so the guard checks the error
        code instead."""
        doc, update, exploding = self._update_over(_statement_timeout())
        with exploding:
            with self.assertRaises(Exception) as ctx:
                update(doc, "payment_history", "statement timeout (#1352)", "Member:write")
        self.assertEqual(ctx.exception.args[0], 1969)

    def test_the_class_survives_the_helper_so_with_doc_can_see_it(self):
        """The composition, and the reason #460's guard existed at all.

        The direct test above says nothing about the call the fix was written for.
        ``BaseHistoryManager._with_doc`` has had ``except NON_RESUMABLE_DB_ERRORS: raise``
        since #460, but it wraps the callback -- the actual write happens in
        ``safe_child_table_update``, INSIDE that try and behind its own catch-all. So the
        guard was dead for exactly the write it names. Revert the helper's guard and this
        reddens while the direct test still passes.
        """
        from verenigingen.utils.chapter_membership_history_manager import (
            ChapterMembershipHistoryManager,
        )

        with patch.object(
            frappe.model.document.Document, "update_child_table", side_effect=_deadlock()
        ):
            with self.assertRaises(frappe.QueryDeadlockError):
                ChapterMembershipHistoryManager._with_doc(
                    self.member.name, "deadlock composition (#475)", lambda doc: None
                )

    def test_a_statement_timeout_composition_survives_to_with_doc(self):
        """Same composition as above, for #1352's 1969. ``_with_doc``'s own
        ``except Exception`` (below its ``NON_RESUMABLE_DB_ERRORS`` clause) is the frame
        that must recognise this one by code, since it never reaches the typed clause."""
        from verenigingen.utils.chapter_membership_history_manager import (
            ChapterMembershipHistoryManager,
        )

        with patch.object(
            frappe.model.document.Document, "update_child_table", side_effect=_statement_timeout()
        ):
            with self.assertRaises(Exception) as ctx:
                ChapterMembershipHistoryManager._with_doc(
                    self.member.name, "statement timeout composition (#1352)", lambda doc: None
                )
        self.assertEqual(ctx.exception.args[0], 1969)

    def test_an_ordinary_write_failure_is_still_a_failed_result(self):
        """CONTROL. Returning ``HistoryOperationResult(success=False)`` for ordinary errors is
        what every history caller is written against."""
        doc, update, exploding = self._update_over(Exception("ordinary failure"))
        with exploding:
            result = update(doc, "payment_history", "control", "Member:write")

        self.assertFalse(result.success)


class TestSingleSuspensionEndpointsReportTheClass(VereningingenTestCase):
    """The siblings of boundary 3, in the file boundary 5 edits.

    Found by the skeptical review applying the repo's own rule -- a finding is a class, not
    an instance. ``suspend_member`` and ``unsuspend_member`` sit two and one functions above
    ``bulk_suspend_members``, call the same ``*_safe`` helpers #470 made re-raise, and each
    ended in a bare ``except Exception`` returning ``INTERNAL_ERROR`` over HTTP 200.

    These carry ``@critical_api`` but NOT ``@handle_api_error``, so unlike the bulk endpoint
    nothing converts the re-raise further up -- which is exactly why the rollback matters
    here: without it Frappe commits the half-applied suspension at request end.
    """

    def setUp(self):
        super().setUp()
        self.member = self.create_test_member()
        frappe.db.commit()
        self.addCleanup(frappe.db.commit)

    @staticmethod
    def _exploding(helper, error):
        return patch(f"verenigingen.utils.termination_integration.{helper}", side_effect=error)

    def test_a_deadlock_suspending_one_member_is_not_answered_with_a_200(self):
        from verenigingen.api.suspension_api import suspend_member

        with self._exploding("suspend_member_safe", _deadlock()):
            with self.assertRaises(frappe.QueryDeadlockError):
                suspend_member(self.member.name, "reporting boundary (#475)")

    def test_an_ordinary_suspension_failure_is_still_a_structured_result(self):
        """CONTROL."""
        from verenigingen.api.suspension_api import suspend_member

        self.expectErrorLog("Suspension API Exception")
        with self._exploding("suspend_member_safe", Exception("ordinary failure")):
            result = suspend_member(self.member.name, "control")

        # @critical_api serialises the OperationResult via to_dict(), so what a caller of the
        # decorated name receives is a NESTED dict, not the object -- the shape #118 was about.
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "INTERNAL_ERROR")

    def test_a_deadlock_unsuspending_one_member_is_not_answered_with_a_200(self):
        from verenigingen.api.suspension_api import unsuspend_member

        with self._exploding("unsuspend_member_safe", _deadlock()):
            with self.assertRaises(frappe.QueryDeadlockError):
                unsuspend_member(self.member.name, "reporting boundary (#475)")

    def test_an_ordinary_unsuspension_failure_is_still_a_structured_result(self):
        """CONTROL."""
        from verenigingen.api.suspension_api import unsuspend_member

        self.expectErrorLog("Suspension API Exception")
        with self._exploding("unsuspend_member_safe", Exception("ordinary failure")):
            result = unsuspend_member(self.member.name, "control")

        # @critical_api serialises the OperationResult via to_dict(), so what a caller of the
        # decorated name receives is a NESTED dict, not the object -- the shape #118 was about.
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "INTERNAL_ERROR")


class TestBulkSuspensionStopsOnTheClass(VereningingenTestCase):
    """Boundary 5, and the #470 shape one frame up: a serial loop that keeps suspending the
    remaining members on a transaction the server has already discarded.

    Three frames catch here, not the one #475 names -- ``process_member_suspension``,
    ``bulk_suspend_members``, and the shared ``@handle_api_error`` decorator. The first two
    are fixed here; the decorator is app-wide (68 endpoints) and is tracked separately, which
    is why these tests assert on **which members were attempted** rather than on the returned
    envelope. The loop stopping is the behaviour that was asked for; what the decorator then
    renders is a different question.
    """

    def setUp(self):
        super().setUp()
        self.members = [self.create_test_member() for _ in range(3)]
        frappe.db.commit()
        self.addCleanup(frappe.db.commit)

    def _run_with_second_member_failing(self, error):
        """Return the member names the loop actually attempted."""
        from verenigingen.api import suspension_api

        attempted = []

        def spy(member_name, **_kwargs):
            attempted.append(member_name)
            if member_name == self.members[1].name:
                raise error
            return {"success": True, "actions_taken": []}

        names = [m.name for m in self.members]
        with patch(
            "verenigingen.utils.termination_integration.suspend_member_safe", side_effect=spy
        ):
            try:
                suspension_api.bulk_suspend_members(names, "reporting boundary (#475)")
            except frappe.QueryDeadlockError:
                pass
        return attempted

    def test_a_deadlock_stops_the_bulk_loop(self):
        attempted = self._run_with_second_member_failing(_deadlock())

        self.assertEqual(
            attempted,
            [self.members[0].name, self.members[1].name],
            "the loop kept suspending members after a non-resumable error",
        )

    def test_the_bulk_frame_rolls_back_before_it_logs(self):
        """Binds the OUTER frame, which the loop-stopping test above does not reach.

        Mutation found this gap: reverting the outer guard alone left ``attempted``
        unchanged -- the inner guard already stopped the loop -- so that test passes on it
        and the guard would have been held by nothing.

        What the outer frame actually owns is the rollback: without it the
        ``frappe.log_error`` below it is issued on the discarded transaction, and Frappe
        commits the partial suspensions at request end.

        **Rewritten by #481, which changed the frame above.** This test used to say
        "``@handle_api_error`` still converts the re-raise into an OperationResult one frame
        further up, so the exception is not observable from the public name" -- that WAS the
        sixth boundary, and it is now fixed, so the class does escape and is asserted here.

        The rewrite also had to keep the assertion discriminating, which a bare "some rollback
        happened" no longer is: ``@handle_api_error`` now rolls back too, so deleting this
        frame's rollback would still leave one and the test would pass on the mutation it
        exists to catch. What is asserted instead is the ORDER the test is named for -- a
        rollback before *this* frame's ``log_error``. The decorator's rollback runs after that
        log, so it cannot satisfy this. Verified by mutation both ways.
        """
        from verenigingen.api import suspension_api

        events = []
        real_rollback = frappe.db.rollback
        real_log_error = frappe.log_error

        def spy_rollback(*args, **kwargs):
            events.append("rollback")
            return real_rollback(*args, **kwargs)

        def spy_log_error(*args, **kwargs):
            events.append("log_error")
            return real_log_error(*args, **kwargs)

        def explode(member_name, **_kwargs):
            raise _deadlock()

        names = [m.name for m in self.members]
        with patch(
            "verenigingen.utils.termination_integration.suspend_member_safe", side_effect=explode
        ):
            with patch.object(frappe.db, "rollback", spy_rollback):
                with patch.object(frappe, "log_error", spy_log_error):
                    with self.assertRaises(frappe.QueryDeadlockError):
                        suspension_api.bulk_suspend_members(names, "reporting boundary (#475)")

        self.assertIn(
            "rollback",
            events,
            "the bulk frame logged and returned without ending the discarded transaction",
        )
        self.assertEqual(
            "rollback",
            events[0],
            f"this frame logged before it rolled back; event order was {events}",
        )

    def test_an_ordinary_failure_still_lets_the_bulk_loop_finish(self):
        """CONTROL. One member failing for an ordinary reason must not abort the other 49 --
        that per-member isolation is the point of the endpoint."""
        attempted = self._run_with_second_member_failing(Exception("ordinary failure"))

        self.assertEqual(
            attempted,
            [m.name for m in self.members],
            "per-member isolation was lost for an ordinary exception",
        )
