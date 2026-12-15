"""
#1067 standing census of the guest-dispatchable endpoints of the verenigingen package.

Question answered: which functions can an UNAUTHENTICATED caller reach through
``/api/method``? Dispatchability is the fact that matters, so this reads the runtime
registry ``frappe.guest_methods`` (what ``frappe.handler`` consults), never decorator
text: a ``@public_api`` without ``allow_guest=True`` is not guest-reachable, and an
``allow_guest=True`` under a wrapper that does not re-register is not either
(CLAUDE.md: "whitelisting gates DISPATCH").

``frappe.guest_methods`` only fills as modules are imported, so the census imports every
non-test module first. The module list comes from
``scripts/validation/check_all_imports.discover_module_names`` (#2877), which walks the
filesystem: ``pkgutil.walk_packages`` never descends into a directory without
``__init__.py`` and so skipped ``verenigingen_payments/templates/pages/mollie_checkout.py``
(75 methods found instead of 76).

A guest endpoint missing from ``INTENDED_GUEST_ENDPOINTS`` is red (a new unauthenticated
surface needs a conscious entry and a reason); an entry that is no longer guest-dispatchable
is red (stale: remove it, so the list stays an exact inventory).

Related, not covered here: #1074 (the security adapter syncing guest_methods for PUBLIC
endpoints). Per-endpoint behaviour as a guest stays in
``tests/integration/test_public_api_guest_access.py`` and
``tests/payment/test_provider_webhook_urls_guest_reachable.py``.
"""

import importlib
import importlib.util
import pkgutil
import shutil
import sys
import tempfile
import textwrap
import unittest
import uuid
from pathlib import Path

import frappe

_APP_ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "_check_all_imports_census_1067", _APP_ROOT / "scripts" / "validation" / "check_all_imports.py"
)
_check_all_imports = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_check_all_imports)

# Dotted ``module.function`` name -> why a guest may call it.
INTENDED_GUEST_ENDPOINTS = {
    "verenigingen.api.donation_api.process_campaign_donation": "public campaign donation form",
    "verenigingen.api.get_user_chapters.get_user_chapter_data": "public chapter listing; returns a guest-safe payload for Guest",
    "verenigingen.api.membership_application.check_application_eligibility": "application form: eligibility pre-check",
    "verenigingen.api.membership_application.check_application_eligibility_endpoint": "application form: eligibility pre-check (endpoint wrapper)",
    "verenigingen.api.membership_application.check_application_status": "applicant checks own application status",
    "verenigingen.api.membership_application.check_application_status_endpoint": "applicant status check (endpoint wrapper)",
    "verenigingen.api.membership_application.get_application_form_data": "application form bootstrap data (REQUIRED_GUEST_ENDPOINTS)",
    "verenigingen.api.membership_application.get_income_contribution_suggestion": "application form: suggested contribution for an income (rate-limited, #2129)",
    "verenigingen.api.membership_application.get_member_field_info_endpoint": "application form: field metadata",
    "verenigingen.api.membership_application.get_membership_fee_info": "application form: fee display",
    "verenigingen.api.membership_application.get_membership_fee_info_endpoint": "application form: fee display (endpoint wrapper)",
    "verenigingen.api.membership_application.get_membership_type_details": "application form: membership type details",
    "verenigingen.api.membership_application.get_membership_type_details_endpoint": "application form: membership type details (endpoint wrapper)",
    "verenigingen.api.membership_application.get_payment_methods": "application form: payment method choices",
    "verenigingen.api.membership_application.get_payment_methods_endpoint": "application form: payment method choices (endpoint wrapper)",
    "verenigingen.api.membership_application.submit_application": "membership application submission",
    "verenigingen.api.membership_application.submit_application_with_tracking": "membership application submission with tracking (rate-limited, #2926)",
    "verenigingen.api.membership_application.suggest_chapters_for_postal_code": "application form: chapter suggestion (REQUIRED_GUEST_ENDPOINTS)",
    "verenigingen.api.membership_application.suggest_membership_amounts": "application form: amount suggestions",
    "verenigingen.api.membership_application.suggest_membership_amounts_endpoint": "application form: amount suggestions (endpoint wrapper)",
    "verenigingen.api.membership_application.validate_address_endpoint": "application form: address validation",
    "verenigingen.api.membership_application.validate_birth_date": "application form: birth date validation",
    "verenigingen.api.membership_application.validate_custom_amount": "application form: custom amount validation",
    "verenigingen.api.membership_application.validate_custom_amount_endpoint": "application form: custom amount validation (endpoint wrapper)",
    "verenigingen.api.membership_application.validate_email": "application form: email validation (REQUIRED_GUEST_ENDPOINTS)",
    "verenigingen.api.membership_application.validate_membership_amount_selection_endpoint": "application form: amount selection validation",
    "verenigingen.api.membership_application.validate_name": "application form: name validation",
    "verenigingen.api.membership_application.validate_phone_number": "application form: phone validation",
    "verenigingen.api.membership_application.validate_postal_code": "application form: postal code validation (REQUIRED_GUEST_ENDPOINTS)",
    "verenigingen.api.short_application.confirm_short_application": "short application: email confirmation link",
    "verenigingen.api.short_application.submit_short_application": "short application submission",
    "verenigingen.api.suspension_api.get_suspension_status_safe": "self-service status lookup; PUBLIC tier by design",
    "verenigingen.api.volunteer_application.confirm_volunteer_reapplication": "dormant volunteer follows the emailed re-application link (token-checked, rate-limited, #3067)",
    "verenigingen.api.volunteer_application.submit_volunteer_application": "volunteer application submission",
    "verenigingen.monitoring.zabbix_integration.get_metrics_for_zabbix": "Zabbix poller; token-checked inside (_require_zabbix_auth)",
    "verenigingen.monitoring.zabbix_integration.health_check": "monitoring health probe; token-checked inside",
    "verenigingen.monitoring.zabbix_integration.zabbix_webhook_receiver": "Zabbix webhook; HMAC-checked inside, fails closed",
    "verenigingen.services.payment.validation_service.validate_bank_details_api": "public form: bank details validation",
    "verenigingen.services.payment.validation_service.validate_iban_api": "public form: IBAN validation",
    "verenigingen.services.payment.validation_service.validate_payment_amount_api": "public form: payment amount validation",
    "verenigingen.services.payment.validation_service.validate_payment_method_api": "public form: payment method validation",
    "verenigingen.templates.pages.brand_css.serve_brand_css": "public brand stylesheet",
    "verenigingen.templates.pages.donate.retry_payment": "public donation page: retry a failed payment",
    "verenigingen.templates.pages.donate.submit_donation": "public donation page submission",
    "verenigingen.templates.pages.membership_application.get_dues_schedules_for_membership_type": "application page: dues schedule choices",
    "verenigingen.templates.pages.payment_success.refresh_payment_status": "payment return page: status refresh",
    "verenigingen.utils.dutch_name_utils.is_dutch_installation": "forms ask whether to offer the tussenvoegsel field",
    "verenigingen.utils.jinja_methods.get_brand_css_variables": "public brand CSS variables",
    "verenigingen.verenigingen.doctype.brand_settings.brand_settings.get_active_brand_settings": "public brand settings read",
    "verenigingen.verenigingen.doctype.member.member_utils.find_chapter_by_postal_code": "application form: chapter lookup",
    "verenigingen.verenigingen_payments.doctype.ing_checkout_settings.ing_checkout_settings.is_ing_checkout_enabled": "checkout page: is ING offered",
    "verenigingen.verenigingen_payments.hooks.api.get_payment_methods": "payment gateway hook API: payment methods",
    "verenigingen.verenigingen_payments.hooks.api.get_payment_status": "payment gateway hook API: payment status",
    "verenigingen.verenigingen_payments.ing_checkout.api.webhook.handle_direct_debit": "ING provider webhook",
    "verenigingen.verenigingen_payments.ing_checkout.api.webhook.handle_mandate": "ING provider webhook",
    "verenigingen.verenigingen_payments.ing_checkout.api.webhook.handle_payment": "ING provider webhook",
    "verenigingen.verenigingen_payments.mollie.api.unified_payment_api.handle_payment_webhook": "Mollie provider webhook (unified)",
    "verenigingen.verenigingen_payments.mollie.api.webhooks.handle_mollie_payment_webhook": "Mollie provider webhook",
    "verenigingen.verenigingen_payments.mollie.api.webhooks.mollie_payment_webhook": "Mollie provider webhook",
    "verenigingen.verenigingen_payments.mollie.api.webhooks.mollie_subscription_webhook": "Mollie provider webhook",
    "verenigingen.verenigingen_payments.ponto.api.betaalverzoek_callback.payment_link_callback": "Ponto payment-link callback",
    "verenigingen.verenigingen_payments.ponto.api.oauth2_callback.handle_callback": "Ponto OAuth2 redirect callback",
    "verenigingen.verenigingen_payments.ponto.api.payment_callback.payment_callback": "Ponto payment callback",
    "verenigingen.verenigingen_payments.ponto.api.webhook.handle_ponto_webhook": "Ponto provider webhook",
    "verenigingen.verenigingen_payments.utils.payment_gateways.mollie_webhook": "Mollie provider webhook (legacy gateway util)",
    "verenigingen.verenigingen_payments.utils.sepa_zabbix_enhanced.get_enhanced_metrics_for_zabbix": "Zabbix poller (SEPA metrics)",
    "verenigingen.verenigingen_payments.utils.sepa_zabbix_enhanced.get_sepa_zabbix_discovery": "Zabbix poller (SEPA discovery)",
    "verenigingen.verenigingen_payments.utils.sepa_zabbix_enhanced.get_sepa_zabbix_metrics": "Zabbix poller (SEPA metrics)",
}
_PREFIX = "verenigingen."


def _is_test_module(modname):
    # basename test_*: importing a test module (e.g. doctype/<x>/test_<x>.py) pulls in fixtures
    # and registers nothing a guest can reach; the review of the first version flagged it.
    return (
        ".tests." in modname
        or ".node_modules." in modname
        or modname.rsplit(".", 1)[-1].startswith("test_")
    )


def _guest_census_1067(package_path, prefix, discover=None):
    """(sorted dotted names of guest methods defined under ``prefix``, import errors).

    ``discover`` defaults to the filesystem walk; tests pass ``pkgutil.walk_packages`` to
    prove that technique's blind spot.
    """
    discover = discover or _check_all_imports.discover_module_names
    errors = []
    for modname in discover(package_path, prefix):
        if _is_test_module(modname):
            continue
        try:
            importlib.import_module(modname)
        except Exception as exc:  # noqa: BLE001 - an unimportable module hides its endpoints
            errors.append(f"{modname}: {type(exc).__name__}: {str(exc)[:150]}")
    found = {
        f"{fn.__module__}.{fn.__name__}"
        for fn in list(frappe.guest_methods)
        if fn.__module__.startswith(prefix) and not _is_test_module(fn.__module__)
    }
    return sorted(found), errors


def _walk_packages_names_1067(package_path, prefix):
    return [info.name for info in pkgutil.walk_packages(package_path, prefix=prefix)]


class TestGuestMethodsCensus1067(unittest.TestCase):
    def test_guest_endpoints_are_exactly_the_intended_list(self):
        import verenigingen

        found, errors = _guest_census_1067(verenigingen.__path__, _PREFIX)
        self.assertEqual(errors, [], "modules that failed to import hide their guest endpoints")
        found = set(found)
        intended = set(INTENDED_GUEST_ENDPOINTS)
        new = sorted(found - intended)
        stale = sorted(intended - found)
        self.assertEqual(
            new,
            [],
            "guest-dispatchable (frappe.guest_methods) but not in INTENDED_GUEST_ENDPOINTS: "
            "a new unauthenticated surface. Add it WITH a reason, or drop allow_guest.",
        )
        self.assertEqual(
            stale,
            [],
            "listed in INTENDED_GUEST_ENDPOINTS but no longer guest-dispatchable: remove the entry.",
        )

    def test_test_modules_are_skipped_by_basename_and_real_modules_are_not(self):
        self.assertTrue(_is_test_module("verenigingen.verenigingen.doctype.member.test_member"))
        self.assertTrue(_is_test_module("verenigingen.tests.security.anything"))
        self.assertFalse(_is_test_module("verenigingen.api.membership_application"))
        self.assertFalse(_is_test_module("verenigingen.utils.contest_utils"))

    def test_every_intended_entry_has_a_reason(self):
        blank = [name for name, why in INTENDED_GUEST_ENDPOINTS.items() if not why.strip()]
        self.assertEqual(blank, [])

    def test_census_sees_endpoints_in_namespace_dirs_and_walk_packages_does_not(self):
        """A scratch package with one guest endpoint in a normal subpackage and one in a
        directory with no ``__init__.py``. The filesystem census finds both; the old
        ``pkgutil.walk_packages`` census finds only the first (the #1067 control)."""
        tmp = Path(tempfile.mkdtemp(prefix="census_1067_"))
        pkg = f"census_probe_{uuid.uuid4().hex[:8]}"
        root = tmp / pkg
        (root / "normal").mkdir(parents=True)
        (root / "namespace_dir").mkdir()
        (root / "__init__.py").write_text("")
        (root / "normal" / "__init__.py").write_text("")
        body = textwrap.dedent(
            """
            import frappe


            @frappe.whitelist(allow_guest=True)
            def probe_endpoint():
                return 1
            """
        )
        (root / "normal" / "api.py").write_text(body)
        (root / "namespace_dir" / "api.py").write_text(body)
        sys.path.insert(0, str(tmp))
        try:
            importlib.invalidate_caches()
            package = importlib.import_module(pkg)
            normal = f"{pkg}.normal.api.probe_endpoint"
            namespaced = f"{pkg}.namespace_dir.api.probe_endpoint"

            # Old technique first: imports are cached, so running the filesystem census
            # first would register the namespace endpoint and mask the blind spot.
            old, _ = _guest_census_1067(package.__path__, f"{pkg}.", discover=_walk_packages_names_1067)
            self.assertIn(normal, old)
            self.assertNotIn(namespaced, old, "control: walk_packages must still show the blind spot")

            found, errors = _guest_census_1067(package.__path__, f"{pkg}.")
            self.assertEqual(errors, [])
            self.assertEqual(found, sorted([normal, namespaced]))
        finally:
            sys.path.remove(str(tmp))
            for fn in list(frappe.guest_methods):
                if fn.__module__.startswith(f"{pkg}."):
                    frappe.guest_methods.discard(fn)
                    frappe.whitelisted.discard(fn)
            for name in [m for m in sys.modules if m == pkg or m.startswith(f"{pkg}.")]:
                del sys.modules[name]
            shutil.rmtree(tmp, ignore_errors=True)

    def test_scratch_guest_endpoint_not_on_the_list_is_reported_as_new(self):
        """The comparison itself: a guest function absent from the list shows up as new."""
        import verenigingen

        def scratch_unlisted_guest_endpoint_1067():
            return 1

        scratch_unlisted_guest_endpoint_1067.__module__ = "verenigingen.api.scratch_census_probe_1067"
        frappe.whitelisted.add(scratch_unlisted_guest_endpoint_1067)
        frappe.guest_methods.add(scratch_unlisted_guest_endpoint_1067)
        try:
            found, _ = _guest_census_1067(verenigingen.__path__, _PREFIX)
            new = sorted(set(found) - set(INTENDED_GUEST_ENDPOINTS))
            self.assertEqual(new, ["verenigingen.api.scratch_census_probe_1067.scratch_unlisted_guest_endpoint_1067"])
        finally:
            frappe.guest_methods.discard(scratch_unlisted_guest_endpoint_1067)
            frappe.whitelisted.discard(scratch_unlisted_guest_endpoint_1067)
