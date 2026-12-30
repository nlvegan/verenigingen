# -*- coding: utf-8 -*-
# Copyright (c) 2026, Verenigingen Contributors
# See license.txt

"""Both shared test bases clear the failure counter of DuesScheduleCreationService. See dues_schedule_breaker_guard."""

from verenigingen.services.billing.dues_schedule_creation_service import DuesScheduleCreationService
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.base import VereningingenTestCase


class _DuesScheduleBreakerIsolation:
    """The failure counter of DuesScheduleCreationService must not reach the next test.

    It lives in Redis for 300 seconds, and submitting any membership can add to it. At ten, the service
    refuses to make a schedule for whatever test comes next.
    """

    @staticmethod
    def _open_the_breaker():
        service = DuesScheduleCreationService()
        for _ in range(service.CIRCUIT_BREAKER_THRESHOLD):
            service._record_failure()
        return service._should_circuit_break()

    def setUp(self):
        self._open_before_setup = self._open_the_breaker()
        super().setUp()

    def test_a_counter_filled_before_setup_is_gone_when_the_test_starts(self):
        self.assertTrue(self._open_before_setup, "control: the earlier test really opened the breaker")
        self.assertFalse(DuesScheduleCreationService()._should_circuit_break())

    def test_a_cleanup_drops_the_failures_of_this_test(self):
        self.assertTrue(self._open_the_breaker(), "control: this test opened the breaker")
        self.doCleanups()
        self.assertFalse(DuesScheduleCreationService()._should_circuit_break())


class TestEnhancedTestCaseBreakerIsolation(_DuesScheduleBreakerIsolation, EnhancedTestCase):
    pass


class TestVereningingenTestCaseBreakerIsolation(_DuesScheduleBreakerIsolation, VereningingenTestCase):
    pass
