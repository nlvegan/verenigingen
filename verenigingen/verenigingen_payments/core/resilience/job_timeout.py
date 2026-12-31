"""A job timeout must never be retried (#1919).

RQ enforces a job's timeout by raising ``JobTimeoutException`` once, from a SIGALRM
handler, inside whatever the job is running. It is an ``Exception`` subclass, so a retry
loop with ``except Exception`` treats it as a transient failure, sleeps and calls again:
the one signal is spent and the job runs past its timeout.

Every retry wrapper calls ``reraise_if_job_timeout`` first in its handler.
"""

import signal
import time

from rq.timeouts import BaseTimeoutException, JobTimeoutException

from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    SAVEPOINT_DOES_NOT_EXIST,
    mysql_error_code,
)


def exception_chain(exc):
    """``exc`` and everything on its ``__cause__``/``__context__`` chain."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        yield exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__


def is_job_timeout(exc) -> bool:
    """True when ``exc`` is an RQ timeout, or has one on its ``__cause__``/``__context__`` chain.

    The chain is walked because a client wrapper catches the timeout and raises a fresh
    exception inside its ``except`` (the Ponto clients do, without ``from``, #1924), so
    the timeout survives only as ``__context__``.

    Consequence: a retry-wrapped call made from inside an ``except JobTimeoutException:``
    block fails fast, because ``__context__`` holds the timeout. That fails closed.
    """
    return any(isinstance(e, BaseTimeoutException) for e in exception_chain(exc))


def reraise_if_job_timeout(exc):
    """Re-raise ``exc`` unchanged when it is a job timeout. Call inside ``except``."""
    if is_job_timeout(exc):
        raise exc


def reraise_lock_error_or_job_timeout(exc: Exception) -> None:
    """MollieClient turns every error into a MolliePaymentError, so these are only in its context (#4824)."""
    for cause in exception_chain(exc):
        if isinstance(cause, (*NON_RESUMABLE_DB_ERRORS, BaseTimeoutException)):
            raise cause


def reraise_if_run_must_stop(exc):
    """Re-raise ``exc`` unchanged when it is, or wraps, a job timeout or a lock error (#4816).

    For a handler that would record the failure and go on. After a timeout the job has no time left,
    and after a lock error the transaction is no longer whole. A savepoint that has disappeared is the
    trace of a deadlock that a hook caught: the server discarded it with the rest of the transaction.
    Call inside ``except``.
    """
    for error in exception_chain(exc):
        if (
            isinstance(error, (BaseTimeoutException, *NON_RESUMABLE_DB_ERRORS))
            or mysql_error_code(error) == SAVEPOINT_DOES_NOT_EXIST
        ):
            raise exc


def job_deadline():
    """When the time limit of the running job ends (``time.monotonic``), or None without a limit.

    Reads the alarm RQ sets for the job. Call it before that alarm goes off.
    """
    now = time.monotonic()
    remaining = signal.getitimer(signal.ITIMER_REAL)[0]
    return now + remaining if remaining else None


def raise_if_past(deadline):
    """Raise the job timeout (again) once ``deadline`` has passed; None never passes (#4816)."""
    if deadline is not None and time.monotonic() >= deadline:
        raise JobTimeoutException("The time limit of this job has passed")
