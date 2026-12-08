# -*- coding: utf-8 -*-
"""#3921: raw ``customer.mandates.list()`` readers saw only the first page.

The SDK is faked at its boundary with linked pages (``get_next()``), the way the real
PaginationList behaves. Every reader must walk all pages via MollieClient.list_mandates.
"""

from types import SimpleNamespace

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.test_mandate_sync_utility import _pages_3917
from verenigingen.verenigingen_payments.mollie.core.client import MollieClient


def _mandate_3921(mandate_id, status):
    return SimpleNamespace(
        id=mandate_id,
        status=status,
        method="directdebit",
        created_at="2026-01-01",
        mandate_reference=None,
        signature_date=None,
    )


def _fake_sdk_3921(*pages):
    """SDK double whose customers.get() yields a customer listing the given mandate pages."""
    customer = SimpleNamespace(
        id="cst_3921",
        name="Page Tester",
        email="page@example.com",
        created_at="2026-01-01",
        mode="test",
        subscriptions=SimpleNamespace(list=lambda: []),
        mandates=SimpleNamespace(list=lambda: _pages_3917(*pages)),
    )
    return SimpleNamespace(
        customers=SimpleNamespace(get=lambda _customer_id: customer, delete=lambda _customer_id: None)
    )


def _client_3921(*pages):
    client = MollieClient(api_key="test_dummy_key_for_tests")
    client._mollie_client = _fake_sdk_3921(*pages)
    return client


class TestMandatesListPagination3921(VereningingenTestCase):
    def test_valid_mandate_on_page_two_is_found_by_the_portal_check(self):
        from verenigingen.api.mollie_payment import _check_mandate_validity

        service = SimpleNamespace(
            client=_client_3921(
                [_mandate_3921("mdt_old", "revoked")],
                [_mandate_3921("mdt_mid", "invalid")],
                [_mandate_3921("mdt_new", "valid")],
            )
        )
        self.assertEqual(_check_mandate_validity(service, "cst_3921"), (True, "valid"))

    def test_portal_check_single_page_unchanged(self):
        from verenigingen.api.mollie_payment import _check_mandate_validity

        valid = SimpleNamespace(client=_client_3921([_mandate_3921("mdt_1", "valid")]))
        self.assertEqual(_check_mandate_validity(valid, "cst_3921"), (True, "valid"))
        # Control: every mandate on every page is non-valid -> not valid, first status kept.
        none_valid = SimpleNamespace(
            client=_client_3921([_mandate_3921("mdt_a", "revoked")], [_mandate_3921("mdt_b", "invalid")])
        )
        self.assertEqual(_check_mandate_validity(none_valid, "cst_3921"), (False, "revoked"))

    def test_debug_customer_lists_mandates_from_every_page(self):
        from verenigingen.services.mollie_debug_service import MollieDebugService

        service = MollieDebugService()
        service.mollie_client = _client_3921([_mandate_3921("mdt_p1", "revoked")],
            [_mandate_3921("mdt_p2", "invalid")],
            [_mandate_3921("mdt_p3", "valid")],
        )
        result = service.debug_customer("cst_3921")
        self.assertIsNone(result["error"])
        self.assertEqual([m["id"] for m in result["mandates"]], ["mdt_p1", "mdt_p2", "mdt_p3"])

    def test_debug_customer_single_page_unchanged(self):
        from verenigingen.services.mollie_debug_service import MollieDebugService

        service = MollieDebugService()
        service.mollie_client = _client_3921([_mandate_3921("mdt_only", "valid")])
        result = service.debug_customer("cst_3921")
        self.assertEqual([m["id"] for m in result["mandates"]], ["mdt_only"])

    def test_admin_delete_customer_counts_mandates_on_every_page(self):
        from verenigingen.services.mollie_debug_service import MollieDebugService

        service = MollieDebugService()
        service.audit_trail = SimpleNamespace(log_event=lambda *args, **kwargs: None)
        service.mollie_client = _client_3921(
            [_mandate_3921("mdt_1", "valid"), _mandate_3921("mdt_2", "revoked")], [_mandate_3921("mdt_3", "valid")],
            [_mandate_3921("mdt_4", "valid")],
        )
        response = service.admin_delete_customer(
            "cst_3921", reason="test", confirmation_text="DELETE CUSTOMER"
        )
        self.assertEqual(response["cascaded_deletions"]["mandates_deleted"], 4)
