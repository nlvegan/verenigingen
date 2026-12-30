# -*- coding: utf-8 -*-
# Copyright (c) 2026, Verenigingen Contributors
# See license.txt

"""Keep the failure counter of DuesScheduleCreationService from outliving the test that filled it.

The counter lives in Redis for 300 seconds, so a rollback does not undo it. Submitting a membership whose
schedule cannot be made adds to it, and at ten the service refuses to make a schedule for anyone. In a CI
shard the next test then fails with "Circuit breaker is open due to repeated failures".

The ``setUp`` call in both shared bases protects a test from whatever ran before it. The ``addCleanup``
call protects a plain ``FrappeTestCase``, and a ``setUpClass``, that comes after it.
"""

import frappe

from verenigingen.services.billing.dues_schedule_creation_service import DuesScheduleCreationService


def reset_dues_schedule_breaker() -> None:
    frappe.cache().delete_value(DuesScheduleCreationService.CIRCUIT_BREAKER_CACHE_KEY)
