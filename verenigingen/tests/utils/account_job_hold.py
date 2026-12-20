"""Keep the account-creation jobs off the real RQ queue under test (#3404, #3809)."""

from unittest.mock import patch

import frappe

from verenigingen.verenigingen.doctype.account_creation_request.account_creation_request import (
    ACCOUNT_JOB,
    APPROVED_ACCOUNT_JOB,
)


def hold_account_creation_jobs(test):
    """Drop the RQ push of the account-creation jobs for the duration of one test (#3404).

    Creating a volunteer or approving an application queues an Account Creation Request, and
    `frappe.enqueue` pushes its job to Redis even under test. CI runs no worker, so the job never
    executes; a bench worker does run here, picks it up at an arbitrary moment (inside a later
    Error Log count window or `assertNoErrorLog` window) and logs "Approved Account Creation
    Refused". These tests check their own behaviour, not the job, so only the push is stubbed; the
    ACR row is still written and every other job is forwarded.
    """
    real_enqueue = frappe.enqueue

    # Mock justified: Infrastructure - the RQ push; a worker only exists on local benches (CI has none).
    def enqueue_unless_account_job(method=None, *args, **kwargs):
        if method in (ACCOUNT_JOB, APPROVED_ACCOUNT_JOB):
            return None
        return real_enqueue(method, *args, **kwargs)

    patcher = patch("frappe.enqueue", side_effect=enqueue_unless_account_job)
    patcher.start()
    test.addCleanup(patcher.stop)
