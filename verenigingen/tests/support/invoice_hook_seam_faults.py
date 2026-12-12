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
