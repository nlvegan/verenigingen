"""#2004 round 3: the HIGH_JOB_QUEUE check must be able to see MORE than 20 queued jobs.

``RQJob.get_list`` slices to ``page_length=20`` and ``get_all``'s ``limit_page_length=0`` becomes 20,
so ``len(get_all("RQ Job", ...)) > 20`` could never be true. The real ``RQJob.get_list`` slicing runs
here; only the Redis boundary is faked: the job-id fetch (``fetch_job_ids``) and ``Job.fetch_many``.
No job is enqueued and no shared queue is touched. The mailer is stubbed so nothing is queued to
a real recipient; the System Alert row is real.
"""

from datetime import datetime, timezone
from unittest.mock import patch

import frappe
from frappe.utils.background_jobs import generate_qname, get_redis_conn
from rq.job import Job
from rq.queue import Queue

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.alert_manager import AlertManager

ALERT_TYPE = "HIGH_JOB_QUEUE"
RQ_JOB_MODULE = "frappe.core.doctype.rq_job.rq_job"


class _FakeJob:
    """The attributes serialize_job reads, nothing else."""

    kwargs = {}
    timeout = 300
    description = "fake"
    last_heartbeat = None
    started_at = None
    ended_at = None

    def __init__(self, job_id):
        self.id = job_id
        self.origin = "rq:queue:default"
        self.created_at = datetime(2026, 1, 1, tzinfo=timezone.utc).replace(tzinfo=None)

    def latest_result(self):
        return None

    def get_status(self, refresh=False):
        return "queued"


class TestJobQueueThreshold2004(EnhancedTestCase):
    def _queued(self, n):
        return [f"{frappe.local.site}||fake-job-{i}" for i in range(n)]

    def _alert_rows(self):
        return frappe.db.count("System Alert", {"alert_type": ALERT_TYPE})

    def _run_check(self, queued_ids):
        """Run check_performance_alerts with `queued_ids` as the Redis-side queued job ids.

        Returns the subjects handed to the (stubbed) mailer. Mock justified: Redis boundary
        (job ids, Job.fetch_many) and the outgoing mail; RQJob.get_list and get_all are real.
        """
        mails = []

        def fetch_job_ids(queue, status):
            return list(queued_ids) if status == "queued" and queue.name.endswith("default") else []

        def fetch_many(job_ids, connection=None, **kw):
            return [_FakeJob(j) for j in job_ids]

        def mail(self_, group, subject, body, bypass_cooldown=False):
            mails.append((group, subject, bypass_cooldown))

        # RQJob.get_matching_job_ids walks get_queues() = Queue.all(), which lists only queues
        # registered in Redis. A fresh CI Redis has none, so no job id was ever fetched and the
        # alert never fired; a dev bench with workers has them. Pin the one queue we fake.
        queues = [Queue(generate_qname("default"), connection=get_redis_conn())]

        with patch(f"{RQ_JOB_MODULE}.get_queues", lambda connection=None: queues), patch(
            f"{RQ_JOB_MODULE}.fetch_job_ids", fetch_job_ids
        ), patch.object(Job, "fetch_many", staticmethod(fetch_many)), patch.object(
            AlertManager, "_email_alert_recipients", mail
        ):
            AlertManager().check_performance_alerts()
        return mails

    def test_more_than_twenty_queued_jobs_raise_the_alert(self):
        before = self._alert_rows()

        mails = self._run_check(self._queued(30))

        self.assertEqual(self._alert_rows(), before + 1, "a System Alert row for HIGH_JOB_QUEUE")
        job_mails = [m for m in mails if ALERT_TYPE in m[1]]
        self.assertEqual(len(job_mails), 1)
        self.assertIn("30 jobs pending", job_mails[0][1], "the real count, not the page size")

    def test_twenty_or_fewer_queued_jobs_do_not(self):
        # control: with a real queue of exactly 20 (the threshold) nothing fires
        before = self._alert_rows()

        mails = self._run_check(self._queued(20))

        self.assertEqual(self._alert_rows(), before)
        self.assertEqual([m for m in mails if ALERT_TYPE in m[1]], [])
