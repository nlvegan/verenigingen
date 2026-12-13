"""Fault injection at the Sales Invoice ``emit_invoice_*`` hook's own read (#4114, #4121).

``get_member_for_customer`` is patched to raise ONLY when its caller is
``_emit_invoice_event`` (the hook's own read, which runs AFTER the controller's GL posting);
every other caller on the real submit/cancel path gets the real function. The transaction is
NOT actually killed (the test's fixtures would go with it); only the exception type is injected.
"""

import sys

from verenigingen.utils import financial_utils

HOOK_SEAM = "_emit_invoice_event"


def fault_at_invoice_hook_seam(testcase, exc_factory, times=None):
    """Raise ``exc_factory()`` from the hook's read (first ``times`` calls, or always).

    Returns the list of hits so a test can prove the fault fired. Restored via
    ``testcase.addCleanup``.
    """
    real = financial_utils.get_member_for_customer
    hits = []

    def _fake(*args, **kwargs):
        if sys._getframe(1).f_code.co_name == HOOK_SEAM and (times is None or len(hits) < times):
            hits.append(1)
            raise exc_factory()
        return real(*args, **kwargs)

    testcase.addCleanup(setattr, financial_utils, "get_member_for_customer", real)
    financial_utils.get_member_for_customer = _fake
    return hits


def fault_after_invoice_hook_registered_its_jobs(testcase, exc_factory, event="invoice_submitted"):
    """Run the hook's real ``_emit_invoice_event`` (its jobs get registered), THEN raise (#4149).

    Models a hook that fails AFTER ``emit_invoice_submitted``: the dues-submit savepoint
    rolls the rows back but the ``after_commit`` job callbacks stay registered. The raise
    is injected; the registration is the real one. Restored via ``testcase.addCleanup``.
    """
    from verenigingen.events import invoice_events

    real = invoice_events._emit_invoice_event
    hits = []

    def _emit_then_fail(event_name, event_data):
        real(event_name, event_data)
        if event_name == event:
            hits.append(1)
            raise exc_factory()

    testcase.addCleanup(setattr, invoice_events, "_emit_invoice_event", real)
    invoice_events._emit_invoice_event = _emit_then_fail
    return hits
