"""#3911 (slice s2_services-13): the ServiceFactory was a second, unused DI layer.

Its ``_register_core_services`` imported ``MemberIdService`` / ``MemberStatusService`` /
``MemberAgeService`` from modules that hold only functions (the class is ``MemberIDService``,
in ``identification/``), so the ``except ImportError`` registered nothing for them and the
factory only ever held ``customer_handling``. The only consumers were
``service_integration`` (two admin endpoints that tested the factory against itself) and a
"Service Factory" step in ``ProductionReadinessValidator`` that therefore reported
"operational" for a registry that could never hold a member service.

Real flow throughout: the real modules, the real validator, the real services. No fault is
injected.
"""

import importlib

from verenigingen.services.infrastructure.production_readiness import ProductionReadinessValidator
from verenigingen.tests.utils.base import VereningingenTestCase

REMOVED_MODULES_3911 = (
    "verenigingen.services.infrastructure.service_factory",
    "verenigingen.services.infrastructure.service_integration",
)


class TestServiceFactoryRemoved3911(VereningingenTestCase):
    def test_the_dead_factory_layer_is_gone(self):
        for dotted in REMOVED_MODULES_3911:
            with self.subTest(module=dotted):
                with self.assertRaises(ModuleNotFoundError):
                    importlib.import_module(dotted)

    def test_readiness_check_no_longer_reports_on_a_factory(self):
        results = ProductionReadinessValidator().validate_all_services()["results"]
        self.assertNotIn("Service Factory", results)

    def test_readiness_core_services_step_checks_the_live_customer_service(self):
        # Control: the step still exercises a real service (the one Member.after_insert
        # instantiates directly), so deleting the factory did not hollow the step out.
        step = ProductionReadinessValidator()._validate_core_services()
        self.assertTrue(step["success"], step)
        self.assertTrue(step["data"]["customer_handling"]["created"], step)

    def test_readiness_core_services_step_fails_when_the_service_is_unhealthy(self):
        # Control with a real failing row: a real service whose configuration is invalid
        # must fail the step, so the re-pointed check cannot be always-True.
        from verenigingen.services.customer_handling_service import CustomerHandlingService

        class _MisconfiguredCustomerService3911(CustomerHandlingService):
            def validate_configuration(self):
                return False

        step = ProductionReadinessValidator()._validate_core_services(
            {"customer_handling": _MisconfiguredCustomerService3911}
        )
        self.assertFalse(step["success"])
        self.assertTrue(step["data"]["customer_handling"]["created"])
        self.assertFalse(step["data"]["customer_handling"]["config_valid"])


class TestSurvivingServiceAccessors3911(VereningingenTestCase):
    """What every live caller really uses must still work."""

    def test_member_id_accessor_returns_the_class_based_service(self):
        from verenigingen.services.member.identification.member_id_service import (
            MemberIDService,
            get_member_id_service,
        )

        service = get_member_id_service()
        self.assertIsInstance(service, MemberIDService)
        self.assertTrue(callable(service.assign_missing_member_ids))

    def test_function_style_member_services_are_importable_and_have_no_factory_classes(self):
        from verenigingen.services.member.core import member_id_service, member_status_service
        from verenigingen.services.member.utils import member_age_service

        for module, function in (
            (member_id_service, "generate_member_id"),
            (member_status_service, "get_member_status_color"),
            (member_age_service, "calculate_member_age"),
        ):
            self.assertTrue(callable(getattr(module, function)), f"{module.__name__}.{function}")
        for module, phantom in (
            (member_id_service, "MemberIdService"),
            (member_status_service, "MemberStatusService"),
            (member_age_service, "MemberAgeService"),
        ):
            self.assertFalse(hasattr(module, phantom), f"{module.__name__} has no class {phantom}")

    def test_customer_handling_service_works_without_a_factory(self):
        from verenigingen.services.customer_handling_service import CustomerHandlingService

        service = CustomerHandlingService()
        self.assertTrue(service.validate_configuration())
        self.assertTrue(service.is_healthy())
