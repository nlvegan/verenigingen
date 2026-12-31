"""
Mollie Client - Core API Integration

A simple, robust wrapper around the Mollie API that focuses on the operations
actually needed by the Verenigingen application. This replaces the complex
mollie_client.py with a focused implementation.

Uses MollieConfigurationService for cached configuration access where appropriate.
API keys are NOT cached for security reasons - retrieved directly from Mollie Settings.
"""

import uuid
from typing import Any, Callable, Dict, Optional

import frappe

from verenigingen.verenigingen_payments.core.resilience import (
    CircuitBreakerConfig,
    RetryConfig,
    with_circuit_breaker,
    with_retry,
)
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

# Import configuration service for cached settings access
from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config
from verenigingen.verenigingen_payments.utils.mollie_customer_id_list import (
    names_listing_customer_id,
)

from ..exceptions import MolliePaymentError, MollieWebhookError

# Account-level lists `list_resource_page` may read.
_LISTABLE_RESOURCES = frozenset({"payments", "refunds", "chargebacks"})


def retried_sdk_read(operation: str, read: Callable[[], Any]) -> Any:
    """
    Run one raw-SDK READ (a ``.list()`` call) under the same retry as MollieClient's reads (#2778).

    For callers that hold the raw SDK (``sdk_client``, ``get_mollie_client()``) and want a
    transient 429 retried, not recorded as a failure. ``read`` is a zero-argument closure
    over the ``.list()`` call; it is retried as a whole, so it must be a pure read. Never pass
    a create/update/delete: a retried write can run twice. The caller's own ``except`` still
    sees the SDK's exception unchanged (nothing is wrapped or logged here); a job timeout is
    never retried.
    """

    @with_retry(RetryConfig(max_attempts=3, base_delay=1.0, max_delay=30.0), operation)
    def _attempt():
        return read()

    return _attempt()


class MollieClient:
    """
    Simple Mollie API client focused on payments and webhooks.

    This client provides a clean interface for the Mollie operations that
    the Verenigingen application actually uses, without unnecessary complexity.
    """

    def __init__(self, api_key: Optional[str] = None):
        """
        Initialize Mollie client.

        Args:
            api_key: Optional API key (defaults to settings)
        """
        self.api_key = api_key or self._get_api_key()
        self._mollie_client = None

    def _get_api_key(self) -> str:
        """Get API key from Mollie Settings."""
        try:
            mollie_settings = frappe.get_single("Mollie Settings")

            # In CI / `bench run-tests` the Mollie Settings test/live keys are empty,
            # so constructing a MollieClient (e.g. via DuesPaymentProcessor, the
            # settlement processor, or the payment-processing page) would otherwise
            # throw "Mollie test API key not configured" for every test that merely
            # instantiates a client without needing real Mollie I/O. Mirror the
            # in-test bypass MollieBaseClient already uses: hand back a dummy
            # "test_" key so __init__ succeeds. Tests that exercise real Mollie
            # behaviour mock the HTTP/SDK boundary anyway; tests that target this
            # method's production error path are unaffected because no test asserts
            # against this dummy value.
            if frappe.flags.in_test and not (
                mollie_settings.test_secret_key or mollie_settings.live_secret_key
            ):
                return "test_dummy_key_for_tests"

            # Use test_secret_key if in test mode, otherwise live_secret_key
            if mollie_settings.test_mode:
                api_key = mollie_settings.test_secret_key
                if not api_key:
                    raise MolliePaymentError("Mollie test API key not configured in Mollie Settings")
            else:
                api_key = mollie_settings.live_secret_key
                if not api_key:
                    raise MolliePaymentError("Mollie live API key not configured in Mollie Settings")

            return api_key
        except MolliePaymentError:
            # Re-raise our own exceptions without wrapping
            raise
        except Exception as e:
            raise MolliePaymentError(f"Failed to get Mollie API key: {e}", original_error=e) from e

    def _get_mollie_client(self):
        """Get or create the underlying Mollie API client."""
        if self._mollie_client is None:
            try:
                mollie_settings = frappe.get_single("Mollie Settings")
                self._mollie_client = mollie_settings.get_mollie_client()
            except Exception as e:
                raise MolliePaymentError(f"Failed to initialize Mollie client: {e}", original_error=e) from e
        return self._mollie_client

    @property
    def sdk_client(self):
        """
        Public property to access the underlying Mollie SDK client.

        This is provided for advanced operations that aren't wrapped
        by the MollieClient API (e.g., listing subscriptions, mandates).
        """
        return self._get_mollie_client()

    @with_circuit_breaker(
        "mollie_api_get_payment", CircuitBreakerConfig(failure_threshold=5, recovery_timeout=60)
    )
    @with_retry(RetryConfig(max_attempts=3, base_delay=1.0, max_delay=30.0), "get_payment")
    def get_payment(self, payment_id: str) -> Any:
        """
        Get payment details from Mollie with enhanced error recovery.

        Args:
            payment_id: The Mollie payment ID

        Returns:
            Mollie payment object

        Raises:
            MolliePaymentError: When payment cannot be retrieved after retries
        """
        try:
            client = self._get_mollie_client()
            return client.payments.get(payment_id)
        except Exception as e:
            # Check if this is a JSON parsing error
            if "Expecting value: line 1 column 1" in str(e):
                frappe.logger().error(f"🔍 JSON parsing error for payment {payment_id}: {e}")
                frappe.logger().error(f"🔍 Exception type: {type(e)}")
                # Try to get more details about the error (truncate response to avoid logging sensitive data)
                if hasattr(e, "response"):
                    frappe.logger().error(f"🔍 Response status: {getattr(e.response, 'status_code', 'N/A')}")
                    # Truncate response text to 200 chars to avoid logging sensitive data
                    response_text = getattr(e.response, "text", "N/A")
                    if response_text and len(response_text) > 200:
                        response_text = response_text[:200] + "... [truncated]"
                    frappe.logger().error(f"🔍 Response text (truncated): {response_text}")

            error_msg = f"Failed to get payment {payment_id} from Mollie: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, payment_id=payment_id, original_error=e)

    def create_payment(self, payment_data: Dict[str, Any], idempotency_key: Optional[str] = None) -> Any:
        """
        Create a new payment in Mollie with enhanced error recovery.

        Args:
            payment_data: Payment creation data
            idempotency_key: Optional caller key. Defaults to one key minted per call.

        Returns:
            Created Mollie payment object

        Raises:
            MolliePaymentError: When payment cannot be created after retries
        """
        # One key per logical create, shared by every retry attempt (#4012): the SDK mints
        # a fresh uuid4 per .create() call, so a retry after a lost response would otherwise
        # be a second payment instead of a replay Mollie can dedupe.
        return self._post_payment(payment_data, idempotency_key or str(uuid.uuid4()))

    @with_circuit_breaker(
        "mollie_api_create_payment", CircuitBreakerConfig(failure_threshold=3, recovery_timeout=120)
    )
    @with_retry(RetryConfig(max_attempts=2, base_delay=2.0, max_delay=30.0), "create_payment")
    def _post_payment(self, payment_data: Dict[str, Any], idempotency_key: str) -> Any:
        try:
            client = self._get_mollie_client()
            return client.payments.create(payment_data, idempotency_key=idempotency_key)
        except Exception as e:
            error_msg = f"Failed to create payment in Mollie: {e}"
            frappe.log_error(title="Mollie Client", message=error_msg)
            raise MolliePaymentError(error_msg, original_error=e)

    def get_customer(self, customer_id: str) -> Any:
        """
        Get customer details from Mollie.

        Args:
            customer_id: The Mollie customer ID

        Returns:
            Mollie customer object

        Raises:
            MolliePaymentError: When customer cannot be retrieved
        """
        try:
            client = self._get_mollie_client()
            return client.customers.get(customer_id)
        except Exception as e:
            error_msg = f"Failed to get customer {customer_id} from Mollie: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, original_error=e)

    def create_customer(self, customer_data: Dict[str, Any], idempotency_key: Optional[str] = None) -> Any:
        """
        Create a new customer in Mollie.

        Args:
            customer_data: Customer creation data
            idempotency_key: Optional Mollie Idempotency-Key; a caller-supplied key makes a repeated
                create (a double submit) return the first customer instead of making another

        Returns:
            Created Mollie customer object

        Raises:
            MolliePaymentError: When customer cannot be created
        """
        try:
            client = self._get_mollie_client()
            if idempotency_key:
                return client.customers.create(customer_data, idempotency_key=idempotency_key)
            return client.customers.create(customer_data)
        except Exception as e:
            error_msg = f"Failed to create customer in Mollie: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, original_error=e)

    def create_subscription(
        self, customer_id: str, subscription_data: Dict[str, Any], idempotency_key: Optional[str] = None
    ) -> Any:
        """
        Create a subscription for a customer.

        Args:
            customer_id: The Mollie customer ID
            subscription_data: Subscription creation data
            idempotency_key: Optional Mollie Idempotency-Key; the SDK makes a fresh random
                one when omitted, so only a caller-supplied key can dedupe a retried create

        Returns:
            Created Mollie subscription object

        Raises:
            MolliePaymentError: When subscription cannot be created
        """
        try:
            client = self._get_mollie_client()
            customer = client.customers.get(customer_id)
            if idempotency_key:
                return customer.subscriptions.create(subscription_data, idempotency_key=idempotency_key)
            return customer.subscriptions.create(subscription_data)
        except Exception as e:
            error_msg = f"Failed to create subscription for customer {customer_id}: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, original_error=e)

    def list_subscriptions(self, customer_id: str) -> list:
        """
        List a customer's subscriptions (live and terminal), across every page (#4011).

        Mirrors ``list_mandates``: the SDK's list iterates only the current page, so this walks
        ``get_next()``. A pure read.

        Raises:
            MolliePaymentError: When the subscriptions cannot be listed (``original_error`` keeps the SDK error)
        """
        try:
            client = self._get_mollie_client()
            customer = client.customers.get(customer_id)
            subscriptions = []
            page = customer.subscriptions.list()
            while page is not None:
                subscriptions.extend(page)
                page = page.get_next()
            return subscriptions
        except Exception as e:
            error_msg = f"Failed to list subscriptions for customer {customer_id}: {e}"
            frappe.log_error(title="Mollie Client", message=error_msg)
            raise MolliePaymentError(error_msg, original_error=e)

    def get_subscription(self, customer_id: str, subscription_id: str) -> Any:
        """
        Get subscription details from Mollie.

        Args:
            customer_id: The Mollie customer ID
            subscription_id: The subscription ID

        Returns:
            Mollie subscription object

        Raises:
            MolliePaymentError: When subscription cannot be retrieved
        """
        try:
            client = self._get_mollie_client()
            customer = client.customers.get(customer_id)
            return customer.subscriptions.get(subscription_id)
        except Exception as e:
            error_msg = f"Failed to get subscription {subscription_id} for customer {customer_id}: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, original_error=e)

    def list_subscription_payments(self, customer_id: str, subscription_id: str, limit: int = 250) -> Any:
        """
        First page of a subscription's payments (newest first), with retry.

        A pure read, so retrying cannot create or charge anything. Returns the
        SDK's paginated list; advance it with `get_next_payments_page`, not
        `page.get_next()`, so every page request is retried too (#929).

        The retried part is `_read_subscription_payments`; the error is logged
        and wrapped here, once, after the retries are exhausted, rather than
        once per attempt.

        Raises:
            MolliePaymentError: When the page cannot be retrieved after retries
        """
        try:
            return self._read_subscription_payments(customer_id, subscription_id, limit)
        except Exception as e:
            reraise_if_job_timeout(e)  # #2777: never turn an RQ job timeout into a MolliePaymentError
            error_msg = (
                f"Failed to list payments of subscription {subscription_id} for customer {customer_id}: {e}"
            )
            frappe.log_error(title="Mollie Client", message=error_msg)
            raise MolliePaymentError(error_msg, original_error=e)

    @with_retry(RetryConfig(max_attempts=3, base_delay=1.0, max_delay=30.0), "list_subscription_payments")
    def _read_subscription_payments(self, customer_id: str, subscription_id: str, limit: int) -> Any:
        client = self._get_mollie_client()
        subscription = client.customers.get(customer_id).subscriptions.get(subscription_id)
        return subscription.payments.list(limit=limit)

    def get_next_payments_page(self, page: Any) -> Any:
        """
        The page after `page` from `list_subscription_payments`, with retry (a pure read).

        Raises:
            MolliePaymentError: When the page cannot be retrieved after retries
        """
        try:
            return self._read_next_payments_page(page)
        except Exception as e:
            reraise_if_job_timeout(e)  # #2777: never turn an RQ job timeout into a MolliePaymentError
            error_msg = f"Failed to fetch the next page of Mollie payments: {e}"
            frappe.log_error(title="Mollie Client", message=error_msg)
            raise MolliePaymentError(error_msg, original_error=e)

    @with_retry(RetryConfig(max_attempts=3, base_delay=1.0, max_delay=30.0), "get_next_payments_page")
    def _read_next_payments_page(self, page: Any) -> Any:
        return page.get_next()

    def list_resource_page(self, resource: str, **params: Any) -> Any:
        """
        First page of an account-level Mollie list (payments, refunds or chargebacks), with retry.

        A pure read. Advance the returned page with `get_next_payments_page` (it only
        calls `page.get_next()`, so it serves any list), or pass `from=<last id>` in a
        new call, so every page request is retried (#2755). The error is logged and
        wrapped once, after the retries are exhausted.

        Raises:
            ValueError: For a resource outside the allowlist (a programming error, not retried)
            MolliePaymentError: When the page cannot be retrieved after retries
        """
        if resource not in _LISTABLE_RESOURCES:
            raise ValueError(f"Cannot list Mollie resource {resource!r}")
        try:
            return self._read_resource_page(resource, params)
        except Exception as e:
            reraise_if_job_timeout(e)
            error_msg = f"Failed to list Mollie {resource}: {e}"
            frappe.log_error(title="Mollie Client", message=error_msg)
            raise MolliePaymentError(error_msg, original_error=e)

    @with_retry(RetryConfig(max_attempts=3, base_delay=1.0, max_delay=30.0), "list_resource_page")
    def _read_resource_page(self, resource: str, params: Dict[str, Any]) -> Any:
        return getattr(self._get_mollie_client(), resource).list(**params)

    def update_subscription(self, customer_id: str, subscription_id: str, update_data: Dict[str, Any]) -> Any:
        """
        PATCH fields on an existing subscription (amount, description,
        webhookUrl, ...) without replacing it.

        Args:
            customer_id: The Mollie customer ID
            subscription_id: The subscription ID
            update_data: Fields to update, in Mollie API shape

        Returns:
            The updated Mollie subscription object

        Raises:
            MolliePaymentError: When the subscription cannot be updated
        """
        try:
            client = self._get_mollie_client()
            customer = client.customers.get(customer_id)
            return customer.subscriptions.update(subscription_id, update_data)
        except Exception as e:
            error_msg = f"Failed to update subscription {subscription_id} for customer {customer_id}: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, original_error=e)

    def cancel_subscription(self, customer_id: str, subscription_id: str) -> Any:
        """
        Cancel a subscription.

        Args:
            customer_id: The Mollie customer ID
            subscription_id: The subscription ID to cancel

        Returns:
            Cancelled Mollie subscription object

        Raises:
            MolliePaymentError: When subscription cannot be cancelled
        """
        try:
            client = self._get_mollie_client()
            customer = client.customers.get(customer_id)
            return customer.subscriptions.delete(subscription_id)
        except Exception as e:
            error_msg = f"Failed to cancel subscription {subscription_id}: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, original_error=e)

    def create_mandate(self, customer_id: str, mandate_data: Dict[str, Any]) -> Any:
        """
        Create a payment mandate (e.g. SEPA direct debit) for a customer.

        Args:
            customer_id: The Mollie customer ID
            mandate_data: Mandate creation data

        Returns:
            Created Mollie mandate object

        Raises:
            MolliePaymentError: When the mandate cannot be created
        """
        try:
            client = self._get_mollie_client()
            customer = client.customers.get(customer_id)
            return customer.mandates.create(data=mandate_data)
        except Exception as e:
            error_msg = f"Failed to create mandate for customer {customer_id}: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, original_error=e)

    def list_mandates(self, customer_id: str) -> list:
        """
        List all payment mandates for a customer, across every page.

        Mollie's SDK returns a ``PaginationList`` whose iterator only yields
        the first page (50 results). Callers need the complete set, so this
        walks ``get_next()`` and returns a flat list.

        Args:
            customer_id: The Mollie customer ID

        Returns:
            List of Mollie mandate objects

        Raises:
            MolliePaymentError: When the mandates cannot be listed
        """
        try:
            client = self._get_mollie_client()
            customer = client.customers.get(customer_id)
            mandates = []
            page = customer.mandates.list()
            while page is not None:
                mandates.extend(page)
                page = page.get_next()
            return mandates
        except Exception as e:
            error_msg = f"Failed to list mandates for customer {customer_id}: {e}"
            frappe.log_error(title="Mollie Client", message=error_msg)
            raise MolliePaymentError(error_msg, original_error=e)

    def list_customer_payments(self, customer_id: str, limit: int = 50) -> Any:
        """
        List payments for a customer.

        Args:
            customer_id: The Mollie customer ID
            limit: Maximum number of payments to return (default 50)

        Returns:
            List of Mollie payment objects

        Raises:
            MolliePaymentError: When payments cannot be retrieved
        """
        try:
            client = self._get_mollie_client()
            customer = client.customers.get(customer_id)
            return list(customer.payments.list(limit=limit))
        except Exception as e:
            error_msg = f"Failed to list payments for customer {customer_id}: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, original_error=e)

    def is_test_mode(self) -> bool:
        """
        Check if the client is in test mode.

        Uses MollieConfigurationService for cached access to test_mode setting.
        Falls back to API key prefix check if configuration unavailable.

        Returns:
            True if in test mode, False if in live mode
        """
        try:
            return get_mollie_config().is_test_mode()
        except Exception as e:
            if isinstance(e, frappe.PermissionError):
                # not an answer to the user: the role may not read the configuration, the key says the mode too
                frappe.clear_last_message()
            # Fallback to API key check if config service unavailable
            return self.api_key.startswith("test_") if self.api_key else False

    def get_refund(self, payment_id: str, refund_id: str) -> Any:
        """
        Get refund details from Mollie.

        Args:
            payment_id: The Mollie payment ID
            refund_id: The Mollie refund ID

        Returns:
            Mollie refund object

        Raises:
            MolliePaymentError: When refund cannot be retrieved
        """
        try:
            client = self._get_mollie_client()
            payment = client.payments.get(payment_id)
            return payment.refunds.get(refund_id)
        except Exception as e:
            error_msg = f"Failed to get refund {refund_id} for payment {payment_id} from Mollie: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, payment_id=payment_id, original_error=e)

    def create_refund(
        self, payment_id: str, refund_data: Dict[str, Any], idempotency_key: Optional[str] = None
    ) -> Any:
        """
        Create a refund for a payment with enhanced error recovery.

        Args:
            payment_id: The Mollie payment ID to refund
            refund_data: Refund creation data
            idempotency_key: Optional caller key (e.g. derived from the business request so a
                double submit dedupes at Mollie). Defaults to one key minted per call.

        Returns:
            Created Mollie refund object

        Raises:
            MolliePaymentError: When refund cannot be created after retries
        """
        # One key per logical refund, shared by every retry attempt (#4012); see create_payment.
        return self._post_refund(payment_id, refund_data, idempotency_key or str(uuid.uuid4()))

    @with_circuit_breaker(
        "mollie_api_create_refund", CircuitBreakerConfig(failure_threshold=3, recovery_timeout=120)
    )
    @with_retry(RetryConfig(max_attempts=2, base_delay=2.0, max_delay=30.0), "create_refund")
    def _post_refund(self, payment_id: str, refund_data: Dict[str, Any], idempotency_key: str) -> Any:
        try:
            client = self._get_mollie_client()
            payment = client.payments.get(payment_id)
            return payment.refunds.create(refund_data, idempotency_key=idempotency_key)
        except Exception as e:
            error_msg = f"Failed to create refund for payment {payment_id}: {e}"
            frappe.log_error(title="Mollie Client", message=error_msg)
            raise MolliePaymentError(error_msg, payment_id=payment_id, original_error=e)

    def get_chargeback(self, payment_id: str, chargeback_id: str) -> Any:
        """
        Get chargeback details from Mollie.

        Args:
            payment_id: The Mollie payment ID
            chargeback_id: The Mollie chargeback ID

        Returns:
            Mollie chargeback object

        Raises:
            MolliePaymentError: When chargeback cannot be retrieved
        """
        try:
            client = self._get_mollie_client()
            payment = client.payments.get(payment_id)
            return payment.chargebacks.get(chargeback_id)
        except Exception as e:
            error_msg = f"Failed to get chargeback {chargeback_id} for payment {payment_id} from Mollie: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, payment_id=payment_id, original_error=e)

    def list_payment_refunds(self, payment_id: str) -> Any:
        """
        List all refunds for a payment.

        Args:
            payment_id: The Mollie payment ID

        Returns:
            List of Mollie refund objects

        Raises:
            MolliePaymentError: When refunds cannot be retrieved
        """
        try:
            client = self._get_mollie_client()
            payment = client.payments.get(payment_id)
            return payment.refunds.list()
        except Exception as e:
            error_msg = f"Failed to list refunds for payment {payment_id}: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, payment_id=payment_id, original_error=e)

    def list_payment_chargebacks(self, payment_id: str) -> Any:
        """
        List all chargebacks for a payment.

        Args:
            payment_id: The Mollie payment ID

        Returns:
            List of Mollie chargeback objects

        Raises:
            MolliePaymentError: When chargebacks cannot be retrieved
        """
        try:
            client = self._get_mollie_client()
            payment = client.payments.get(payment_id)
            return payment.chargebacks.list()
        except Exception as e:
            error_msg = f"Failed to list chargebacks for payment {payment_id}: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(error_msg, payment_id=payment_id, original_error=e)

    def get_webhook_url(self, endpoint: str = "mollie_payment_webhook", env: str = None) -> str:
        """
        Get the webhook URL for this site with environment parameter.

        Uses MollieConfigurationService for cached access to test_mode setting.

        Args:
            endpoint: The webhook endpoint name
            env: Environment parameter ("test" or "live"). If None, auto-detects from current mode.

        Returns:
            Full webhook URL with environment parameter
        """
        site_url = frappe.utils.get_url()
        base_url = f"{site_url}/api/method/verenigingen.verenigingen_payments.mollie.api.webhooks.{endpoint}"

        # Use explicit env parameter if provided, otherwise auto-detect
        if env is not None:
            env_param = env
        else:
            # Auto-detect environment using configuration service (cached)
            env_param = "test" if self.is_test_mode() else "live"

        return f"{base_url}?env={env_param}"

    # Debug and Administrative Methods

    @with_retry(RetryConfig(max_attempts=2, base_delay=1.0))
    @with_circuit_breaker(CircuitBreakerConfig())
    def debug_customer(self, customer_id: str) -> Dict[str, Any]:
        """
        Get comprehensive customer debug information including subscriptions and mandates.

        Args:
            customer_id: Mollie customer ID

        Returns:
            Dict with customer data, subscriptions, mandates, and database records

        Raises:
            MolliePaymentError: If customer retrieval fails
        """
        try:
            result = {
                "customer_id": customer_id,
                "test_mode": self.is_test_mode(),
                "timestamp": frappe.utils.now(),
                "customer_found": False,
                "subscriptions": [],
                "mandates": [],
                "database_records": {"members": [], "donors": []},
                "error": None,
            }

            # Get customer data
            customer = self.get_customer(customer_id)
            result["customer_found"] = True
            result["customer_data"] = {
                "id": getattr(customer, "id", "Unknown"),
                "name": getattr(customer, "name", "Unknown"),
                "email": getattr(customer, "email", "Unknown"),
                "created_at": str(getattr(customer, "created_at", "Unknown")),
                "mode": getattr(customer, "mode", "Unknown"),
            }

            # Get subscriptions and mandates using raw client for list operations
            client = self._get_mollie_client()
            customer_obj = client.customers.get(customer_id)

            # Get subscriptions
            subscriptions = customer_obj.subscriptions.list()
            for sub in subscriptions:
                amount_str = "Unknown"
                try:
                    if hasattr(sub, "amount") and sub.amount:
                        if isinstance(sub.amount, dict):
                            amount_str = f"{sub.amount.get('value', '0')} {sub.amount.get('currency', 'EUR')}"
                        else:
                            amount_str = str(sub.amount)
                except Exception:
                    amount_str = "Error parsing amount"

                result["subscriptions"].append(
                    {
                        "id": getattr(sub, "id", "Unknown"),
                        "status": getattr(sub, "status", "Unknown"),
                        "amount": amount_str,
                        "interval": getattr(sub, "interval", "Unknown"),
                        "description": getattr(sub, "description", "Unknown"),
                        "created_at": str(getattr(sub, "created_at", "Unknown")),
                        "next_payment_date": (
                            str(getattr(sub, "next_payment_date", None))
                            if getattr(sub, "next_payment_date", None)
                            else None
                        ),
                        "canceled_at": (
                            str(getattr(sub, "canceled_at", None))
                            if getattr(sub, "canceled_at", None)
                            else None
                        ),
                    }
                )

            # Get mandates via list_mandates so every page is included
            # (the raw PaginationList iterator only yields the first).
            mandates = self.list_mandates(customer_id)
            for mandate in mandates:
                result["mandates"].append(
                    {
                        "id": getattr(mandate, "id", "Unknown"),
                        "status": getattr(mandate, "status", "Unknown"),
                        "method": getattr(mandate, "method", "Unknown"),
                        "created_at": str(getattr(mandate, "created_at", "Unknown")),
                        "mandate_reference": getattr(mandate, "mandate_reference", None),
                        "signature_date": (
                            str(getattr(mandate, "signature_date", None))
                            if getattr(mandate, "signature_date", None)
                            else None
                        ),
                    }
                )

            # Check database records
            members = frappe.get_all(
                "Member",
                filters={"name": ["in", names_listing_customer_id("Member", customer_id, limit=None)]},
                fields=[
                    "name",
                    "full_name",
                    "mollie_subscription_id",
                    "subscription_status",
                    "payment_method",
                ],
            )
            result["database_records"]["members"] = members

            donors = frappe.get_all(
                "Donor",
                filters={"name": ["in", names_listing_customer_id("Donor", customer_id, limit=None)]},
                fields=["name", "donor_name", "member"],
            )
            result["database_records"]["donors"] = donors

            return result

        except Exception as e:
            error_msg = f"Failed to debug customer {customer_id}: {e}"
            frappe.log_error(error_msg, "Mollie Client Debug")
            raise MolliePaymentError(error_msg, customer_id=customer_id, original_error=e)

    @with_retry(RetryConfig(max_attempts=2, base_delay=1.0))
    @with_circuit_breaker(CircuitBreakerConfig())
    def debug_subscription(self, customer_id: str, subscription_id: str) -> Dict[str, Any]:
        """
        Get detailed subscription debug information.

        Args:
            customer_id: Mollie customer ID
            subscription_id: Mollie subscription ID

        Returns:
            Dict with subscription details

        Raises:
            MolliePaymentError: If subscription retrieval fails
        """
        try:
            result = {
                "subscription_id": subscription_id,
                "customer_id": customer_id,
                "test_mode": self.is_test_mode(),
                "timestamp": frappe.utils.now(),
                "subscription_found": False,
                "error": None,
            }

            client = self._get_mollie_client()
            customer_obj = client.customers.get(customer_id)
            subscription = customer_obj.subscriptions.get(subscription_id)

            result["subscription_found"] = True
            result["subscription_data"] = {
                "id": subscription.id,
                "customer_id": subscription.customer_id,
                "status": subscription.status,
                "amount": f"{subscription.amount['value']} {subscription.amount['currency']}",
                "interval": subscription.interval,
                "description": subscription.description,
                "created_at": subscription.created_at,
                "next_payment_date": getattr(subscription, "next_payment_date", None),
                "canceled_at": getattr(subscription, "canceled_at", None),
                "metadata": getattr(subscription, "metadata", {}),
            }

            return result

        except Exception as e:
            error_msg = f"Failed to debug subscription {subscription_id}: {e}"
            frappe.log_error(error_msg, "Mollie Client Debug")
            raise MolliePaymentError(error_msg, subscription_id=subscription_id, original_error=e)

    @with_retry(RetryConfig(max_attempts=2, base_delay=1.0))
    @with_circuit_breaker(CircuitBreakerConfig())
    def debug_mandate(self, customer_id: str, mandate_id: str) -> Dict[str, Any]:
        """
        Get detailed mandate debug information.

        Args:
            customer_id: Mollie customer ID
            mandate_id: Mollie mandate ID

        Returns:
            Dict with mandate details

        Raises:
            MolliePaymentError: If mandate retrieval fails
        """
        try:
            result = {
                "mandate_id": mandate_id,
                "customer_id": customer_id,
                "test_mode": self.is_test_mode(),
                "timestamp": frappe.utils.now(),
                "mandate_found": False,
                "error": None,
            }

            client = self._get_mollie_client()
            customer_obj = client.customers.get(customer_id)
            mandate = customer_obj.mandates.get(mandate_id)

            result["mandate_found"] = True
            result["mandate_data"] = {
                "id": mandate.id,
                "status": mandate.status,
                "method": mandate.method,
                "created_at": mandate.created_at,
                "mandate_reference": getattr(mandate, "mandate_reference", None),
                "signature_date": getattr(mandate, "signature_date", None),
                "consumer_name": getattr(mandate, "consumer_name", None),
                "consumer_account": getattr(mandate, "consumer_account", None),
            }

            return result

        except Exception as e:
            error_msg = f"Failed to debug mandate {mandate_id}: {e}"
            frappe.log_error(error_msg, "Mollie Client Debug")
            raise MolliePaymentError(error_msg, mandate_id=mandate_id, original_error=e)

    @with_retry(RetryConfig(max_attempts=2, base_delay=1.0))
    @with_circuit_breaker(CircuitBreakerConfig())
    def revoke_mandate(self, customer_id: str, mandate_id: str) -> Any:
        """
        Revoke a customer's mandate.

        Args:
            customer_id: Mollie customer ID
            mandate_id: Mandate ID to revoke

        Returns:
            Revoked mandate object

        Raises:
            MolliePaymentError: If mandate revocation fails
        """
        try:
            client = self._get_mollie_client()
            customer_obj = client.customers.get(customer_id)
            revoked_mandate = customer_obj.mandates.delete(mandate_id)

            frappe.logger().info(f"Mandate {mandate_id} revoked for customer {customer_id}")
            return revoked_mandate

        except Exception as e:
            error_msg = f"Failed to revoke mandate {mandate_id} for customer {customer_id}: {e}"
            frappe.log_error(error_msg, "Mollie Client")
            raise MolliePaymentError(
                error_msg, customer_id=customer_id, mandate_id=mandate_id, original_error=e
            )
