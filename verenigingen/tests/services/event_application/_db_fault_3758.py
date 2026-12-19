"""Compatibility re-export; the injector now lives in ``verenigingen.tests.fixtures.driver_lock_fault`` (#4445).

Kept ONLY because open PRs import ``db_fault_below`` from this path (#4545, #4557, #4561). Delete this file
once they have merged and re-pointed their import."""
from verenigingen.tests.fixtures.driver_lock_fault import db_fault_below  # noqa: F401
