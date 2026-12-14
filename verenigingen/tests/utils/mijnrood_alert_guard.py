# -*- coding: utf-8 -*-
# Copyright (c) 2026, Verenigingen Contributors
# See license.txt

"""Keep the MijnRood orchestrator's pending staff alerts from outliving the test that queued them (#3478).

``get_related_records_orchestrator()`` is a process-wide singleton and its ``_pending_alerts`` list is
filled by ``alert_step_failed`` / ``alert_division_unmapped`` / ... from any code path that runs a sync
step. Production empties it twice per event (``apply_event`` calls ``reset_acr_dedup`` first, then
``flush_pending_alerts`` after the commit), but a test that drives a sync service directly never goes
through ``apply_event``, so its alerts stay pending for every later test in the process. A CI shard is
one process for ~116 modules, so a re-pack that puts a counting test after such a test fails with
``3 != 1 : one step-failure alert must be queued`` (merge-queue runs 46572670550 and 46580780175).

The fix is the ``setUp`` call in both shared bases: it protects a victim from ANY polluter, harness or
not. The ``addCleanup`` call is defensive insurance only (the last test of a class would otherwise hand
its alerts to a plain ``FrappeTestCase``); no such successor exists in the failing chain.
"""

import sys

_ORCHESTRATOR_MODULE = "verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator"


def discard_pending_mijnrood_alerts() -> None:
    """Reset the singleton's per-event state (pending alerts, both ACR dedup sets), if it was ever loaded.

    Looks the module up in ``sys.modules`` instead of importing it: a process that never imported the
    orchestrator has no singleton to clear, and the guard must not pull the MijnRood sync package into
    every test.
    """
    module = sys.modules.get(_ORCHESTRATOR_MODULE)
    instance = getattr(module, "_service_instance", None)
    if instance is not None:
        instance.reset_acr_dedup()
