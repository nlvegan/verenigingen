"""#4492: Step 2 (Import Transactions) cannot be started twice, and a stuck In Progress has an
admin reset.

Real flow: ``start_transaction_import`` and ``reset_transaction_import`` are called as a user would;
the migration row is a real E-Boekhouden Migration. Stubbed: ``frappe.enqueue`` (captured, to count
calls and to run the job in-process as the worker would), the settings session-token call, and the
e-Boekhouden REST iterator (the only HTTP seam).

Fault injections, stated: test_a_job_that_raises_a_non_lock_error... patches
``start_full_rest_import`` (the orchestrator the job wraps) to raise; the lock-error test patches the
same seam to raise ``QueryDeadlockError``; the enqueue-failure test makes ``frappe.enqueue`` raise.
Probe shortcut: a row that must already be Partial/In Progress is put there with ``db_set``
(reaching Partial through the importer needs failed mutations; In Progress is what the claim writes).
"""

import threading
import time
from unittest.mock import patch

import frappe

from verenigingen.tests.e_boekhouden.test_rest_orchestration_start import (
    ITERATOR_TARGET,
    _FakeIterator,
    _StartImportBase,
)

_SESSION_TOKEN_TARGET_4492 = (
    "verenigingen.e_boekhouden.doctype.e_boekhouden_settings.e_boekhouden_settings."
    "EBoekhoudenSettings._get_session_token"
)
_MIG_4492 = "E-Boekhouden Migration"


def _module_4492():
    from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration

    return e_boekhouden_migration


def _session_4492(site, body, out, key):
    """Run body() on its own DB session (a thread has its own frappe.local). Raw COMMIT/ROLLBACK on
    purpose: the sessions must see each other's rows."""
    try:
        frappe.init(site=site)
        frappe.connect()
        frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 20")
        frappe.db.sql("COMMIT")
        out[key] = body()
    except Exception as exc:  # reported to the asserting thread
        out[key] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            frappe.db.sql("ROLLBACK")
        finally:
            frappe.destroy()


class TestTransactionImportClaim4492(_StartImportBase):
    def _start_4492(self, doc, enqueue_side_effect=None):
        m = _module_4492()
        with patch.object(m.frappe, "enqueue", side_effect=enqueue_side_effect) as enqueue, patch(
            _SESSION_TOKEN_TARGET_4492, return_value="session-token"
        ):
            result = m.start_transaction_import(doc.name, mutation_types="[7]")
        return result, enqueue

    def _status_4492(self, doc):
        return frappe.db.get_value(_MIG_4492, doc.name, "transaction_import_status")

    def test_a_second_start_while_the_first_job_has_not_finished_is_refused(self):
        """Nothing runs the job between the two calls, as while a real job is running.

        Note: this second call is refused by the pre-existing early status gate, not by the claim.
        The claim's own refusal is pinned by test_the_row_lock_serialises_two_simultaneous_claims
        and test_a_status_that_changed_after_the_early_gate_is_refused_by_the_claim."""
        doc = self._make_migration()
        first, first_enqueue = self._start_4492(doc)
        self.assertTrue(first["success"], first)
        self.assertEqual(first_enqueue.call_count, 1)
        self.assertEqual(self._status_4492(doc), "In Progress")
        self.assertTrue(frappe.db.get_value(_MIG_4492, doc.name, "start_time"))

        second, second_enqueue = self._start_4492(doc)
        self.assertFalse(second["success"], second)
        self.assertIn("In Progress", second["error"])
        self.assertEqual(second_enqueue.call_count, 0, "a second job was enqueued")

    def test_a_refused_second_start_does_not_touch_the_running_migrations_scope(self):
        """The refusal must come before the config writes (dates, migrate_* flags)."""
        doc = self._make_migration(date_from="2024-01-01", date_to="2024-03-31")
        self._start_4492(doc)
        doc.db_set({"date_from": "2023-01-01", "migrate_customers": 0})
        self._start_4492(doc)
        row = frappe.db.get_value(_MIG_4492, doc.name, ["date_from", "migrate_customers"], as_dict=True)
        self.assertEqual(str(row.date_from), "2023-01-01")
        self.assertEqual(row.migrate_customers, 0)

    def test_a_partial_run_is_still_startable_and_the_job_counts_its_earlier_imports(self):
        """Control: In Progress must not block Partial/Failed re-runs (#3927 R2), and the job must
        still know the run started from Partial now that the DB says In Progress."""
        doc = self._make_migration()
        doc.db_set({"transaction_import_status": "Partial", "imported_records": 5})
        result, enqueue = self._start_4492(doc)
        self.assertTrue(result["success"], result)
        self.assertEqual(enqueue.call_args.kwargs["prior_status"], "Partial")
        m = _module_4492()
        with patch(ITERATOR_TARGET, new=_FakeIterator(per_type={7: []})):
            m.run_full_rest_import_job(
                doc.name, mutation_types=[7], prior_status=enqueue.call_args.kwargs["prior_status"]
            )
        doc.reload()
        self.assertEqual(doc.transaction_import_status, "Completed")
        self.assertEqual(doc.imported_records, 5)

    def test_a_failed_enqueue_does_not_leave_in_progress_behind(self):
        doc = self._make_migration()
        doc.db_set("transaction_import_status", "Failed")
        result, _ = self._start_4492(doc, enqueue_side_effect=RuntimeError("redis is down"))
        self.assertFalse(result["success"], result)
        self.assertIn("redis is down", result["error"])
        self.assertEqual(self._status_4492(doc), "Failed")
        self.expectErrorLog("Error starting transaction import")

    def test_a_failed_enqueue_restores_start_time_too(self):
        doc = self._make_migration()
        doc.db_set({"transaction_import_status": "Failed", "start_time": "2024-05-06 07:08:09"})
        self._start_4492(doc, enqueue_side_effect=RuntimeError("redis is down"))
        self.assertEqual(
            str(frappe.db.get_value(_MIG_4492, doc.name, "start_time")), "2024-05-06 07:08:09"
        )
        self.expectErrorLog("Error starting transaction import")

    def test_a_status_that_changed_after_the_early_gate_is_refused_by_the_claim(self):
        """N1: the early gate sees Failed (allowed); a concurrent run then finishes Completed before this
        request claims. The claim must re-apply the whole gate to the locked value and refuse (R2).
        Simulated by changing the row inside the session-token call (the HTTP seam, which the
        connection check between the two gates makes)."""
        doc = self._make_migration()
        doc.db_set("transaction_import_status", "Failed")

        def other_run_completes(*args, **kwargs):
            frappe.db.set_value(_MIG_4492, doc.name, "transaction_import_status", "Completed")
            return "session-token"

        m = _module_4492()
        with patch(_SESSION_TOKEN_TARGET_4492, side_effect=other_run_completes), patch.object(
            m.frappe, "enqueue"
        ) as enqueue:
            result = m.start_transaction_import(doc.name)
        self.assertFalse(result["success"], result)
        self.assertIn("Completed", result["error"])
        self.assertEqual(enqueue.call_count, 0)
        self.assertEqual(self._status_4492(doc), "Completed")

    def test_the_row_lock_serialises_two_simultaneous_claims(self):
        """A second session holds the row FOR UPDATE and writes In Progress while a claim is waiting
        on it. With the lock the claim waits, then sees In Progress and refuses. Without it the claim
        reads Draft from its own snapshot and goes on to overwrite the row."""
        m = _module_4492()
        doc = self._make_migration()
        frappe.db.sql("COMMIT")  # raw: the other session must see the row
        site = frappe.local.site
        holding, claimant_started = threading.Event(), threading.Event()
        out = {}

        def holder():
            frappe.db.sql(
                "SELECT name FROM `tabE-Boekhouden Migration` WHERE name = %s FOR UPDATE", (doc.name,)
            )
            holding.set()
            claimant_started.wait(20)
            time.sleep(1.5)  # the claimant is blocked on the lock (or, wrongly, past it) by now
            frappe.db.sql(
                "UPDATE `tabE-Boekhouden Migration` SET transaction_import_status = 'In Progress' "
                "WHERE name = %s",
                (doc.name,),
            )
            frappe.db.sql("COMMIT")
            return "held"

        def claimant():
            holding.wait(20)
            claimant_started.set()
            return m._claim_transaction_import(doc.name)

        threads = [
            threading.Thread(target=_session_4492, args=(site, holder, out, "holder")),
            threading.Thread(target=_session_4492, args=(site, claimant, out, "claimant")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)

        self.assertEqual(out.get("holder"), "held", out)
        previous, refusal = out.get("claimant")
        self.assertIsNone(previous, out)
        self.assertIn("In Progress", refusal)


class TestTheJobNeverLeavesInProgress4492(_StartImportBase):
    def _claimed_job_args_4492(self, doc):
        m = _module_4492()
        with patch.object(m.frappe, "enqueue") as enqueue, patch(
            _SESSION_TOKEN_TARGET_4492, return_value="session-token"
        ):
            self.assertTrue(m.start_transaction_import(doc.name, mutation_types="[7]")["success"])
        self.assertEqual(frappe.db.get_value(_MIG_4492, doc.name, "transaction_import_status"), "In Progress")
        return {k: v for k, v in enqueue.call_args.kwargs.items() if k in ("migration_name", "mutation_types", "prior_status")}

    def test_a_job_that_raises_a_non_lock_error_ends_failed(self):
        doc = self._make_migration()
        kwargs = self._claimed_job_args_4492(doc)
        m = _module_4492()
        self.expectErrorLog("E-Boekhouden Migration")
        with patch(
            "verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration.start_full_rest_import",
            side_effect=ValueError("injected: importer blew up"),
        ):
            m.run_full_rest_import_job(**kwargs)
        doc.reload()
        self.assertEqual(doc.transaction_import_status, "Failed")
        self.assertIn("injected: importer blew up", doc.error_log)

    def test_a_lock_error_escapes_and_leaves_in_progress_for_the_retry(self):
        """Deliberate (maintainer ruling 2026-12-22): Frappe's execute_job retry continues the run."""
        doc = self._make_migration()
        kwargs = self._claimed_job_args_4492(doc)
        m = _module_4492()
        with patch(
            "verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration.start_full_rest_import",
            side_effect=frappe.QueryDeadlockError("injected 1213"),
        ):
            with self.assertRaises(frappe.QueryDeadlockError):
                m.run_full_rest_import_job(**kwargs)
        self.assertEqual(frappe.db.get_value(_MIG_4492, doc.name, "transaction_import_status"), "In Progress")


class TestResetStuckTransactionImport4492(_StartImportBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        email = "staff-not-sysmgr-4492@example.com"
        if not frappe.db.exists("User", email):
            user = frappe.new_doc("User")
            user.email = email
            user.first_name = "NotSysMgr4492"
            user.send_welcome_email = 0
            user.insert(ignore_permissions=True)
        user = frappe.get_doc("User", email)
        # A role profile that clears the endpoint's CRITICAL security decorator (it admits only users with a
        # vetted profile), so the System Manager check in the endpoint is what refuses this caller.
        user.role_profile_name = "Verenigingen Treasurer"
        user.save(ignore_permissions=True)
        cls.plain_user_4492 = email

    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.set_user, "Administrator")

    def _stuck_4492(self, status="In Progress"):
        doc = self._make_migration()
        doc.db_set("transaction_import_status", status)
        return doc

    def _reset_4492(self, name):
        return _module_4492().reset_transaction_import(name)

    def _channels_4492(self, name):
        """Everything a refused caller can observe, for comparing two refusals."""
        before_log = len(getattr(frappe.local, "message_log", None) or [])
        errors_before = frappe.db.count("Error Log")
        try:
            self._reset_4492(name)
        except Exception as exc:
            outcome = (type(exc).__name__, str(exc))
        else:
            outcome = ("no exception", None)
        log = list(getattr(frappe.local, "message_log", None) or [])[before_log:]
        del frappe.local.message_log[before_log:]
        # message_log items carry a per-exception random id (__frappe_exc_id); drop it, compare the rest
        log = [{k: v for k, v in dict(item).items() if k != "__frappe_exc_id"} for item in log]
        return outcome, log, frappe.db.count("Error Log") - errors_before

    def test_a_system_manager_moves_in_progress_to_failed_and_it_can_start_again(self):
        doc = self._stuck_4492()
        result = self._reset_4492(doc.name)
        self.assertTrue(result["success"], result)
        doc.reload()
        self.assertEqual(doc.transaction_import_status, "Failed")
        comments = frappe.get_all(
            "Comment", filters={"reference_doctype": _MIG_4492, "reference_name": doc.name}, pluck="content"
        )
        self.assertTrue(any("reset to Failed by Administrator" in c for c in comments), comments)
        m = _module_4492()
        with patch.object(m.frappe, "enqueue") as enqueue, patch(
            _SESSION_TOKEN_TARGET_4492, return_value="session-token"
        ):
            self.assertTrue(m.start_transaction_import(doc.name)["success"])
        self.assertEqual(enqueue.call_count, 1)

    def test_a_caller_without_system_manager_is_refused_and_nothing_changes(self):
        doc = self._stuck_4492()
        frappe.set_user(self.plain_user_4492)
        self.assertNotIn("System Manager", frappe.get_roles())
        self.assertFalse(frappe.has_permission(_MIG_4492, "write"), "fixture user must lack blanket access")
        with self.assertRaises(frappe.PermissionError) as ctx:
            self._reset_4492(doc.name)
        self.assertIn("Only System Managers", str(ctx.exception))  # ours, not the decorator's
        self.assertEqual(frappe.db.get_value(_MIG_4492, doc.name, "transaction_import_status"), "In Progress")

    def _user_with_profile_4492(self, email, profile, system_manager):
        if not frappe.db.exists("User", email):
            user = frappe.new_doc("User")
            user.email = email
            user.first_name = "Tier4492"
            user.send_welcome_email = 0
            user.insert(ignore_permissions=True)
        user = frappe.get_doc("User", email)
        user.role_profile_name = profile
        user.save(ignore_permissions=True)
        if system_manager and "System Manager" not in frappe.get_roles(email):
            # Not user.add_roles(): it saves the User, and a save re-derives roles from the profile.
            frappe.get_doc(
                {
                    "doctype": "Has Role",
                    "parent": email,
                    "parenttype": "User",
                    "parentfield": "roles",
                    "role": "System Manager",
                }
            ).insert(ignore_permissions=True)
        frappe.clear_cache(user=email)  # get_roles is cached per user
        return email

    def test_the_endpoint_is_registered_and_gated_at_the_critical_tier_not_high(self):
        """#4492 / #2774: ``high_security_api(ADMIN)`` hardcodes HIGH, which admits Verenigingen Staff, so
        the ADMIN label was not a gate. A System Manager whose only profile is HIGH-tier (Staff) clears
        the body check, so only the decorator tier can refuse it: this is the discriminating case."""
        m = _module_4492()
        frappe.is_whitelisted(m.reset_transaction_import)  # raises PermissionError when not registered
        doc = self._stuck_4492()
        staff = self._user_with_profile_4492("staff-sysmgr-4492@example.com", "Verenigingen Staff", True)
        frappe.set_user(staff)
        self.assertIn("System Manager", frappe.get_roles())
        with self.assertRaises(frappe.PermissionError) as ctx:
            self._reset_4492(doc.name)
        self.assertNotIn("Only System Managers", str(ctx.exception))  # the decorator's refusal
        self.assertEqual(frappe.db.get_value(_MIG_4492, doc.name, "transaction_import_status"), "In Progress")

    def test_a_system_manager_with_a_critical_tier_profile_passes_the_decorator(self):
        """Control: the CRITICAL gate is not simply closed to everyone."""
        doc = self._stuck_4492()
        admin = self._user_with_profile_4492(
            "admin-sysmgr-4492@example.com", "Verenigingen Administrator", True
        )
        frappe.set_user(admin)
        self.assertTrue(self._reset_4492(doc.name)["success"])
        self.assertEqual(frappe.db.get_value(_MIG_4492, doc.name, "transaction_import_status"), "Failed")

    def test_the_refusal_is_the_same_for_an_existing_and_an_unknown_migration(self):
        doc = self._stuck_4492()
        frappe.set_user(self.plain_user_4492)
        existing = self._channels_4492(doc.name)
        unknown = self._channels_4492(f"no-such-migration-{frappe.generate_hash(length=6)}")
        self.assertEqual(existing[0][0], "PermissionError")
        self.assertEqual(existing, unknown)

    def test_a_status_other_than_in_progress_is_refused(self):
        for status in ("Draft", "Completed", "Partial", "Failed"):
            with self.subTest(status=status):
                doc = self._stuck_4492(status)
                with self.assertRaises(frappe.ValidationError) as ctx:
                    self._reset_4492(doc.name)
                self.assertIn("not In Progress", str(ctx.exception))
                self.assertEqual(frappe.db.get_value(_MIG_4492, doc.name, "transaction_import_status"), status)
