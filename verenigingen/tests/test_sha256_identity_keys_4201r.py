"""#4201 remainder: the two keys built from user identifiers are sha256, not sha1.

Each test calls the real function and compares with a digest derived here from hashlib, cut the way
the site cuts it. Continuity: both keys are transient (a 24h Redis claim, a queued-job id), so the
algorithm change at most repeats one alert / one idempotent refresh once after deploy.
"""

import hashlib

import frappe

from verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator import (
    move_failed_alert_claim_key,
)
from verenigingen.services.volunteer import native_expense_helpers
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


def _hex_4201r(algo, text):
    return getattr(hashlib, algo)(text.encode()).hexdigest()


class TestSha256IdentityKeys4201r(EnhancedTestCase):
    def test_move_failed_claim_key_uses_sha256_of_reason_and_separates_reasons(self):
        reason = "Lock wait timeout on Member MEM-0001"
        key = move_failed_alert_claim_key("MEM-0001", "Amsterdam", reason)
        prefix = frappe.cache.make_key("mijnrood_chapter_move_failed:MEM-0001:Amsterdam:")
        suffix = key[len(prefix) :] if isinstance(key, str) else key.decode()[len(prefix.decode()) :]
        self.assertEqual(suffix, _hex_4201r("sha256", reason)[:10])
        # control: different reasons, and an empty reason, each get their own claim
        other = move_failed_alert_claim_key("MEM-0001", "Amsterdam", reason + "!")
        empty = move_failed_alert_claim_key("MEM-0001", "Amsterdam", "")
        self.assertEqual(len({key, other, empty}), 3)
        self.assertEqual(key, move_failed_alert_claim_key("MEM-0001", "Amsterdam", reason))

    def test_expense_approver_digest_is_sha256_10_and_separates_user_sets(self):
        users = ["a@example.org", "b@example.org"]
        self.assertEqual(
            native_expense_helpers._digest(users), _hex_4201r("sha256", "a@example.org|b@example.org")[:10]
        )
        self.assertNotEqual(
            native_expense_helpers._digest(users), native_expense_helpers._digest(users[:1])
        )
        self.assertEqual(native_expense_helpers._digest(users), native_expense_helpers._digest(list(users)))
