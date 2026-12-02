"""#1244: a `_secure` SEPA endpoint must not sit at a lower security level than its plain twin.

`load_unpaid_invoices` is CRITICAL (POST-only, IP-restricted); its `_secure` twin was HIGH, so the
"more secure" copy accepted GET and skipped the IP restriction. Ruling (2026-12-02): raise it to
CRITICAL. `get_sepa_validation_constraints_secure` stays below its twin on purpose (read-only
constants lookup), pinned here so a later change is a decision rather than drift.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.utils.security.api_security_framework import SecurityLevel, get_security_framework
from verenigingen.verenigingen_payments.api import sepa_batch_ui as plain
from verenigingen.verenigingen_payments.api import sepa_batch_ui_secure as secure

_RANK = {
    SecurityLevel.LOW: 0,
    SecurityLevel.MEDIUM: 1,
    SecurityLevel.HIGH: 2,
    SecurityLevel.CRITICAL: 3,
}
# secure endpoint -> why it may sit below its twin
DELIBERATELY_LOWER = {"get_sepa_validation_constraints_secure": SecurityLevel.MEDIUM}


def _secure_twin_pairs():
    return [
        (name, name[: -len("_secure")])
        for name in sorted(vars(secure))
        if name.endswith("_secure") and hasattr(plain, name[: -len("_secure")])
    ]


class TestSecureTwinSecurityLevels1244(FrappeTestCase):
    def test_pairs_are_discovered(self):
        # control: the sweep must actually see the 8 twins, or the loop below proves nothing
        self.assertEqual(len(_secure_twin_pairs()), 8)

    def test_no_secure_endpoint_is_below_its_twin_unless_declared(self):
        below = []
        for secure_name, plain_name in _secure_twin_pairs():
            s_level = getattr(secure, secure_name)._security_level
            p_level = getattr(plain, plain_name)._security_level
            if _RANK[s_level] < _RANK[p_level] and secure_name not in DELIBERATELY_LOWER:
                below.append((secure_name, s_level, p_level))
        self.assertEqual(below, [])

    def test_load_unpaid_invoices_secure_is_critical_post_only(self):
        fn = secure.load_unpaid_invoices_secure
        self.assertEqual(fn._security_level, SecurityLevel.CRITICAL)
        profile = get_security_framework().get_security_profile(fn._security_level)
        self.assertEqual(list(profile.allowed_methods), ["POST"])
        self.assertTrue(profile.ip_restrictions)

    def test_constraints_secure_stays_deliberately_lower(self):
        self.assertEqual(
            secure.get_sepa_validation_constraints_secure._security_level, SecurityLevel.MEDIUM
        )

    def test_whitelist_registration_survives(self):
        for name in ("load_unpaid_invoices_secure", "get_sepa_validation_constraints_secure"):
            # is_whitelisted returns None when allowed and raises PermissionError when not
            frappe.is_whitelisted(getattr(secure, name))
            self.assertIn(getattr(secure, name), frappe.whitelisted, name)
