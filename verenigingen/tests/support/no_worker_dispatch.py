"""Keep this bench's live RQ workers out of the rows a test commits (TEST-LEAK race)."""

from unittest.mock import patch


class NoWorkerDispatch:
    """Mixin for test classes whose code under test commits.

    The SEPA writers commit, and the Payment Entry / Sales Invoice handlers enqueue (after commit)
    ``drain_member_payment_history``. A live worker then saves the Member under ``FOR UPDATE``
    while teardown's ``delete_doc`` probes the same row with ``FOR UPDATE NOWAIT``: "being
    modified by another user", reported as a TEST-LEAK (and "could not be deleted" by the drain).
    CI runs no worker, so a job enqueued there is never executed; dropping the Redis hand-off
    reproduces exactly that. Only the queue transport is replaced (no business method), so every
    row is still written by the real flow. List it BEFORE the harness base class.
    """

    def setUp(self):
        super().setUp()
        patcher = patch("rq.queue.Queue.enqueue_call")
        patcher.start()
        self.addCleanup(patcher.stop)
