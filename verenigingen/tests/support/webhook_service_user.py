"""Shared fixture: an enabled webhook service user, named in Verenigingen Payments Settings.

Mollie, ING Checkout and Ponto webhooks all end in ``require_service_user(webhook_user)`` and
refuse without one (#1876). Several modules deliberately unset it and a fresh CI site has none
until migrate runs ``ensure_webhook_user``, so a test that authenticates a webhook must bring
its own instead of leaning on shard order (#4076).

It is SHARED master data: built under ``@shared_fixture`` so the captured-insert drain does not
delete the User / Has Role rows at the first caller's teardown and leave the setting naming a
user that no longer exists (#4077).
"""

from verenigingen.tests.fixtures.enhanced_test_factory import shared_fixture
from verenigingen.utils.service_user import get_service_user

_SETTINGS = "Verenigingen Payments Settings"


@shared_fixture
def ensure_webhook_service_user():
    """Return the usable webhook user, running the production setup when there is none."""
    existing = get_service_user(_SETTINGS, "webhook_user", "Test Webhook")
    if existing:
        return existing
    from verenigingen.setup.webhook_user_setup import setup_webhook_user

    result = setup_webhook_user()
    if not result.get("success") or result.get("skipped"):
        raise AssertionError(f"could not configure the webhook service user: {result}")
    user = get_service_user(_SETTINGS, "webhook_user", "Test Webhook")
    if not user:
        raise AssertionError(f"setup_webhook_user reported success but no usable user exists: {result}")
    return user
