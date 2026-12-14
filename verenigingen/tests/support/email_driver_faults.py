"""Driver-level faults for tests of EmailService callers (#3002 batches 2 and 3).

The fault is raised by ``frappe.db._cursor.execute`` on the first query the real ``EmailService`` issues,
so every swallow layer between the cursor and the caller stays live. ``state["hits"]`` proves the query ran.

``get_email_service()`` is a process-wide singleton that caches templates in memory. A template an
earlier test in the shard sent would skip the template SELECT entirely, and the injection would never
fire (merge-queue runs 47482955543 / 47486169200, hits == 0). Every injection therefore starts with an
empty template cache, restored on exit.
"""

from contextlib import contextmanager
from unittest import mock

import frappe

TEMPLATE_SELECT = "from `tabemail template`"  # first query of send_templated_email
QUEUE_INSERT = "into `tabemail queue`"  # send_simple_email


@contextmanager
def driver_error_on(fragment, code):
    from verenigingen.services.communication.email_service import BoundedLRUCache, get_email_service

    cursor = frappe.db._cursor
    real_execute = cursor.execute
    state = {"hits": 0}

    def execute(query, *args, **kwargs):
        if fragment in (str(query) + " " + str(args)).lower():
            state["hits"] += 1
            raise frappe.db.OperationalError(code, f"injected {code}")
        return real_execute(query, *args, **kwargs)

    with mock.patch.object(get_email_service(), "template_cache", BoundedLRUCache(max_size=50)):
        with mock.patch.object(cursor, "execute", execute):
            yield state


class EmailCallerLockErrorAssertions:
    """Assertions shared by the #3002 caller tests. The test class's ``setUp`` must set
    ``self.commit_mock`` (a patched ``frappe.db.commit``)."""

    def _assert_deadlock_propagates(self, call, fragment):
        with driver_error_on(fragment, 1213) as state:
            with self.assertRaises(frappe.QueryDeadlockError):
                call()
        self.assertGreaterEqual(state["hits"], 1, "the injected query never ran")
        self.commit_mock.assert_not_called()

    def _assert_lock_timeout_propagates(self, call, method):
        """EmailService returns a failure for 1205 (#2996), so a 1205 only reaches a caller's handler from
        the caller's own work inside its ``try``. Modelled by raising the mapped QueryTimeoutError at the
        EmailService boundary (stub, stated)."""
        from verenigingen.services.communication.email_service import EmailService

        with mock.patch.object(EmailService, method, side_effect=frappe.QueryTimeoutError("1205")):
            with self.assertRaises(frappe.QueryTimeoutError):
                call()
        self.commit_mock.assert_not_called()

    def _assert_ordinary_swallowed(self, call, fragment):
        with driver_error_on(fragment, 1064) as state:
            result = call()  # must not raise
        self.assertGreaterEqual(state["hits"], 1, "the injected query never ran")
        return result

    def _stub(self, target, **kwargs):
        patcher = mock.patch(target, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)
