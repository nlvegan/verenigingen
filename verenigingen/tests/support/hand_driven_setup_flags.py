"""Undo what a hand-driven harness ``setUp()`` leaves in ``frappe.local.flags`` (#3961).

Frappe's ``IntegrationTestCase.setUpClass`` snapshots ``frappe.local.flags`` and restores it in a
class cleanup, so a harness class run NORMALLY leaves the flags as it found them. A plain
``unittest.TestCase`` that builds an ``EnhancedTestCase`` and calls ``probe.setUp()`` itself runs
outside any class lifecycle: nothing snapshots, so ``skip_volunteer_account_creation`` (and the
session-once markers ``_orphan_dynamic_link_cleanup_done`` / ``_test_fiscal_year_ensured``) stay set
for every later module in the shard. That made ``test_volunteer_user_leak_3427`` fail in about 3 of 5
merge groups on 2026-12-05 (symptom pinned by #3916).

Use ``restoring_local_flags`` around the hand-driven ``setUp()`` .. ``tearDown()`` window, or
``restore_local_flags_on_cleanup(self)`` from a ``TestCase`` that builds probes in helper methods.
"""

import copy
from contextlib import contextmanager

import frappe


def _flags_snapshot_3961():
    return copy.deepcopy(frappe.local.flags)


def _flags_restore_3961(snapshot):
    # Same operation as frappe's own class cleanup (_restore_ctx_locals): rebind, do not update in
    # place, so a key the window ADDED is removed too.
    frappe.local.flags = snapshot


@contextmanager
def restoring_local_flags():
    snapshot = _flags_snapshot_3961()
    try:
        yield
    finally:
        _flags_restore_3961(snapshot)


def restore_local_flags_on_cleanup(test_case):
    """Snapshot now; restore when ``test_case``'s cleanups run (cleanups run LIFO, so a probe's own
    ``addCleanup(probe.tearDown)`` registered later still runs first)."""
    test_case.addCleanup(_flags_restore_3961, _flags_snapshot_3961())
