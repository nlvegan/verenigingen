"""
#4100: the Health Monitoring step of validate_production_readiness().

The monitor only knows services that have already recorded an operation, and
nothing records one at startup. "No service has reported yet" is therefore the
normal state of a quiet process, not a fault, and must not turn the whole
validation red. A service that HAS reported and is unhealthy must still fail it.

The step reads the process-global collector/monitor, so each test swaps in a
fresh pair by assigning the module globals and restores them afterwards.
"""

import frappe

from verenigingen.services.infrastructure import service_metrics
from verenigingen.services.infrastructure.production_readiness import (
    ProductionReadinessValidator,
    validate_production_readiness,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

_UNHEALTHY_SERVICE = "readiness_4100_failing_service"


class ProductionReadinessHealthStep4100Tests(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._saved_collector = service_metrics._global_metrics_collector
        self._saved_monitor = service_metrics._global_health_monitor
        service_metrics._global_metrics_collector = None
        service_metrics._global_health_monitor = None

    def tearDown(self):
        service_metrics._global_metrics_collector = self._saved_collector
        service_metrics._global_health_monitor = self._saved_monitor
        super().tearDown()

    def test_quiet_system_health_step_passes(self):
        """No service has reported: the step passes and says why."""
        step = ProductionReadinessValidator()._validate_health_monitoring()

        self.assertTrue(step["success"], step)
        self.assertEqual(step["data"]["monitored_services"], 0)

    def test_quiet_system_validation_succeeds(self):
        """The whole validation is green when every step is healthy."""
        result = validate_production_readiness()

        failed = {k: v for k, v in result["results"].items() if not v.get("success")}
        self.assertEqual(failed, {})
        self.assertTrue(result["success"])

    def test_reported_unhealthy_service_still_fails_the_step_and_the_validation(self):
        """CONTROL: a service that really reported failures keeps the step red."""
        collector = service_metrics.get_metrics_collector()
        for _ in range(10):
            collector.record_service_operation(_UNHEALTHY_SERVICE, "op", 0.001, success=False)

        step = ProductionReadinessValidator()._validate_health_monitoring()
        self.assertFalse(step["success"], step)

        result = validate_production_readiness()
        self.assertFalse(result["success"])
        self.assertFalse(result["results"]["Health Monitoring"]["success"])
