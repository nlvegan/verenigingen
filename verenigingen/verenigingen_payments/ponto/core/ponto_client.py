# Copyright (c) 2025, Vegan Netwerk Nederland and contributors
# For license information, please see license.txt

"""
Ponto REST API Client

Low-level HTTP client for Ponto API with OAuth2 authentication,
circuit breaker protection, and retry logic.

Usage:
    from verenigingen.verenigingen_payments.ponto.core.ponto_client import (
        PontoClient,
        get_ponto_client,
    )

    client = get_ponto_client()
    accounts = client.get("/accounts")
    transactions = client.get_paginated("/accounts/{id}/transactions")
"""

import time
from typing import Any, Dict, List, Optional, Tuple

import frappe
import requests
import urllib3
from frappe import _

from verenigingen.utils.error_handling import sanitize_error_for_display
from verenigingen.verenigingen_payments.core.resilience import (
    CircuitBreakerConfig,
    RetryConfig,
    with_circuit_breaker,
    with_retry,
)
from verenigingen.verenigingen_payments.ponto.exceptions import (
    PontoAPIError,
    PontoAuthenticationError,
    PontoMTLSConfigurationError,
    PontoRateLimitError,
)
from verenigingen.verenigingen_payments.ponto.services.configuration_service import get_ponto_config
from verenigingen.verenigingen_payments.ponto.utils.secure_cert_manager import SecureCertManager
from verenigingen.verenigingen_payments.ponto.utils.token_manager import PontoTokenManager


def _sanitize_error_message(detailed_message: str, generic_message: str) -> str:
    """
    Return appropriate error message based on user permissions.

    Uses centralized sanitize_error_for_display utility for role-based
    error message display.

    Args:
        detailed_message: Full technical error message for admins
        generic_message: User-friendly message for regular users

    Returns:
        str: Appropriate message based on user role
    """
    return sanitize_error_for_display(detailed_message, generic_message)


class PontoClient:
    """
    Low-level REST client for Ponto API.

    Handles:
    - OAuth2 authentication via PontoTokenManager
    - JSON:API content type headers
    - Retry logic for transient errors
    - Cursor-based pagination

    Attributes:
        BASE_URL: Ponto API base URL
    """

    BASE_URL = "https://api.myponto.com"

    # Retry configuration for transient failures (network timeouts, 5xx errors)
    # - max_attempts: 3 retries balances reliability vs latency
    # - base_delay: 1 second initial backoff
    # - max_delay: 30 seconds cap to prevent excessive waits
    DEFAULT_RETRY_CONFIG = RetryConfig(
        max_attempts=3,
        base_delay=1.0,
        max_delay=30.0,
    )

    # NOTE: there is NO working circuit breaker. with_circuit_breaker() is a deprecated
    # pass-through (core/resilience/__init__.py), so a Ponto outage is retried per call
    # and callers (e.g. the scheduled status poll) must bound their own failure cost.
    # The values below are therefore inert.
    # - failure_threshold: 5 failures before opening circuit (prevents hammering)
    # - recovery_timeout: 60 seconds before allowing test request
    # - success_threshold: 3 successes needed to close circuit
    DEFAULT_CIRCUIT_CONFIG = CircuitBreakerConfig(
        failure_threshold=5,
        recovery_timeout=60,
        success_threshold=3,
    )

    def __init__(self, token_manager: Optional[PontoTokenManager] = None):
        """
        Initialize Ponto client.

        Args:
            token_manager: Optional token manager instance (creates new if not provided)
        """
        self._token_manager = token_manager or PontoTokenManager()
        self._session = requests.Session()
        self._config = get_ponto_config()

        # mTLS configuration using SecureCertManager
        self._use_mtls = False
        self._cert_files: Optional[Tuple[str, str]] = None
        self._cert_manager: Optional[SecureCertManager] = None

        # Check if mTLS is enabled
        self._setup_mtls()

    def _setup_mtls(self):
        """
        Set up mTLS certificate authentication if enabled.

        Uses SecureCertManager for secure certificate file handling. With mTLS switched on and no
        usable certificate and key this RAISES (PontoMTLSConfigurationError) instead of carrying on
        without client certificates; neither that raise nor the flag read below is inside a try/except.
        """
        # No try/except around this read: a setting that cannot be READ is not "mTLS off", and
        # carrying on as if it were sent the credentials to the plain endpoint. The failure
        # propagates as itself (a lock timeout or deadlock included).
        settings = frappe.get_single("Ponto Settings")
        if not settings.use_ibanity_mtls:
            self._refuse_if_token_manager_decided_otherwise()
            return

        cert_manager = SecureCertManager()
        cert_manager.setup_or_refuse()
        self._cert_manager = cert_manager
        self._use_mtls = True
        self._cert_files = cert_manager.get_cert_files()
        self._refuse_if_token_manager_decided_otherwise()

        # Update base URL to Ibanity Ponto Connect API
        ibanity_base = settings.ibanity_api_url or "https://api.ibanity.com"
        self.BASE_URL = f"{ibanity_base.rstrip('/')}/ponto-connect"

        frappe.logger().info(f"Ponto mTLS enabled, using {self.BASE_URL}")

    def _refuse_if_token_manager_decided_otherwise(self):
        """Refuse when the token manager and this client disagree on mTLS (both read the flag themselves).

        If the setting changed between the two reads, or a token manager built under another
        setting was injected, one side would use client certificates and the other not: the OAuth
        credentials would go to the plain token URL while this client believed it was using mTLS.
        A token manager that does not carry a boolean decision (a test double) is not compared.
        """
        decided = getattr(self._token_manager, "_use_mtls", None)
        if not isinstance(decided, bool) or decided == self._use_mtls:
            return
        raise PontoMTLSConfigurationError(
            _(
                "The Ponto client and its token manager disagree on whether client certificates "
                "(mTLS) are used. No connection was made; try again."
            ),
            reason="token_manager_mismatch",
        )

    def __del__(self):
        """Clean up certificate files on object destruction."""
        # getattr: __init__ can raise before the attribute exists (the mTLS refusal)
        cert_manager = getattr(self, "_cert_manager", None)
        if cert_manager:
            cert_manager._cleanup()
            self._cert_manager = None

    def _get_headers(self) -> Dict[str, str]:
        """
        Get HTTP headers with OAuth2 token.

        Returns:
            Dict with Authorization and JSON:API content type headers
        """
        return {
            "Authorization": f"Bearer {self._token_manager.get_valid_token()}",
            "Content-Type": "application/vnd.api+json",
            "Accept": "application/vnd.api+json",
        }

    def _handle_error_response(self, response: requests.Response, endpoint: str):
        """
        Handle error responses from Ponto API.

        Error messages are sanitized based on user permissions:
        - System Managers see detailed technical information
        - Regular users see generic, user-friendly messages

        Detailed errors are always logged for debugging.

        Args:
            response: HTTP response object
            endpoint: API endpoint for error context

        Raises:
            PontoAuthenticationError: For 401 errors
            PontoRateLimitError: For 429 errors
            PontoAPIError: For other error responses
        """
        status_code = response.status_code

        # Try to parse JSON:API error response
        error_data = {}
        error_code = None
        detailed_message = f"Ponto API error on {endpoint}"

        try:
            data = response.json()
            if "errors" in data and data["errors"]:
                error = data["errors"][0]
                error_code = error.get("code")
                detailed_message = error.get("detail") or error.get("title") or detailed_message
                error_data = error
        except (ValueError, KeyError):
            detailed_message = response.text[:200] if response.text else detailed_message

        # Always log detailed error for debugging (admin-visible in Error Log)
        frappe.logger().error(
            f"Ponto API error: status={status_code}, endpoint={endpoint}, "
            f"message={detailed_message}, code={error_code}"
        )

        if status_code == 401:
            # Invalidate token and raise auth error
            self._token_manager.invalidate_token()
            user_message = _sanitize_error_message(
                f"Ponto authentication failed: {detailed_message}",
                "Bank connection authentication failed. Please contact support.",
            )
            raise PontoAuthenticationError(
                user_message,
                details={"endpoint": endpoint, "error": error_data},
            )

        if status_code == 429:
            retry_after = response.headers.get("Retry-After")
            retry_seconds = int(retry_after) if retry_after and retry_after.isdigit() else None
            user_message = _sanitize_error_message(
                f"Ponto rate limit exceeded on {endpoint}",
                "Too many requests. Please try again in a few minutes.",
            )
            raise PontoRateLimitError(
                user_message,
                retry_after=retry_seconds,
                details={"endpoint": endpoint},
            )

        user_message = _sanitize_error_message(
            detailed_message,
            "An error occurred while communicating with the bank. Please try again later.",
        )
        raise PontoAPIError(
            user_message,
            status_code=status_code,
            error_code=error_code,
            details={"endpoint": endpoint, "response": error_data},
        )

    @with_circuit_breaker("ponto_api", DEFAULT_CIRCUIT_CONFIG)
    @with_retry(DEFAULT_RETRY_CONFIG, "ponto_request")
    def get(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: int = 30,
    ) -> Dict[str, Any]:
        """
        Make GET request to Ponto API.

        Args:
            endpoint: API endpoint (e.g., "/accounts")
            params: Query parameters
            timeout: Request timeout in seconds

        Returns:
            Dict with JSON response data

        Raises:
            PontoAPIError: For API errors
            PontoAuthenticationError: For auth failures
            PontoRateLimitError: For rate limiting
        """
        url = f"{self.BASE_URL}{endpoint}" if endpoint.startswith("/") else endpoint

        frappe.logger().debug(f"Ponto GET: {url} (mTLS: {self._use_mtls})")

        try:
            # Build request kwargs
            request_kwargs = {
                "headers": self._get_headers(),
                "params": params,
                "timeout": timeout,
            }
            # Add client certificate for mTLS
            if self._use_mtls and self._cert_files:
                request_kwargs["cert"] = self._cert_files

            response = self._session.get(url, **request_kwargs)
        except requests.RequestException as e:
            frappe.logger().error(f"Ponto request failed: {e}")
            user_message = _sanitize_error_message(
                f"Failed to connect to Ponto API: {str(e)}",
                "Unable to connect to the bank service. Please try again later.",
            )
            raise PontoAPIError(
                user_message,
                details={"endpoint": endpoint, "error": str(e)},
            )

        if not response.ok:
            self._handle_error_response(response, endpoint)

        return response.json()

    def post(
        self,
        endpoint: str,
        data: Optional[Dict[str, Any]] = None,
        timeout: int = 30,
    ) -> Dict[str, Any]:
        """
        Make POST request to Ponto API.

        Retried ONLY when it cannot have been executed: a connect-phase failure (the
        request never left this host) or a 401 (rejected before the bank acts; the token
        is refreshed). A POST that may have reached the bank (read timeout, a 5xx/429
        response, a reset mid-flight) is NOT retried: Ponto Connect documents no
        idempotency key for its POST endpoints, so a replay could create a second
        payment (#4080).

        Args:
            endpoint: API endpoint
            data: Request body (JSON:API format)
            timeout: Request timeout in seconds

        Returns:
            Dict with JSON response data

        Raises:
            PontoAPIError: For API errors
        """
        max_attempts = self.DEFAULT_RETRY_CONFIG.max_attempts
        for attempt in range(1, max_attempts + 1):
            try:
                return self._post_once(endpoint, data, timeout)
            except (PontoAPIError, PontoAuthenticationError) as e:
                # A 401 is rejected before the bank acts, and _handle_error_response already
                # invalidated the token, so the retry re-authenticates.
                safe_to_replay = getattr(e, "request_never_sent", False) or isinstance(
                    e, PontoAuthenticationError
                )
                if not safe_to_replay or attempt >= max_attempts:
                    raise
                time.sleep(self.DEFAULT_RETRY_CONFIG.base_delay * 2 ** (attempt - 1))

    @staticmethod
    def _request_never_sent(error: requests.RequestException) -> bool:
        """True only for failures raised while connecting, before any bytes were sent."""
        if isinstance(error, requests.exceptions.ConnectTimeout):
            return True
        if isinstance(error, requests.exceptions.ConnectionError) and not isinstance(
            error, requests.exceptions.ReadTimeout
        ):
            reason = getattr(error.args[0], "reason", None) if error.args else None
            return isinstance(reason, urllib3.exceptions.NewConnectionError)
        return False

    def _post_once(
        self,
        endpoint: str,
        data: Optional[Dict[str, Any]],
        timeout: int,
    ) -> Dict[str, Any]:
        url = f"{self.BASE_URL}{endpoint}" if endpoint.startswith("/") else endpoint

        frappe.logger().debug(f"Ponto POST: {url} (mTLS: {self._use_mtls})")

        try:
            # Build request kwargs
            request_kwargs = {
                "headers": self._get_headers(),
                "json": data,
                "timeout": timeout,
            }
            # Add client certificate for mTLS
            if self._use_mtls and self._cert_files:
                request_kwargs["cert"] = self._cert_files

            response = self._session.post(url, **request_kwargs)
        except requests.RequestException as e:
            frappe.logger().error(f"Ponto request failed: {e}")
            user_message = _sanitize_error_message(
                f"Failed to connect to Ponto API: {str(e)}",
                "Unable to connect to the bank service. Please try again later.",
            )
            error = PontoAPIError(
                user_message,
                details={"endpoint": endpoint, "error": str(e)},
            )
            error.request_never_sent = self._request_never_sent(e)
            raise error

        if not response.ok:
            self._handle_error_response(response, endpoint)

        # POST may return 201 with empty body
        if response.status_code == 201 and not response.text:
            return {}

        return response.json()

    @with_circuit_breaker("ponto_api", DEFAULT_CIRCUIT_CONFIG)
    @with_retry(DEFAULT_RETRY_CONFIG, "ponto_request")
    def delete(
        self,
        endpoint: str,
        timeout: int = 30,
    ) -> bool:
        """
        Make DELETE request to Ponto API.

        Args:
            endpoint: API endpoint
            timeout: Request timeout in seconds

        Returns:
            True if successful (204 No Content)

        Raises:
            PontoAPIError: For API errors
        """
        url = f"{self.BASE_URL}{endpoint}" if endpoint.startswith("/") else endpoint

        frappe.logger().debug(f"Ponto DELETE: {url} (mTLS: {self._use_mtls})")

        try:
            # Build request kwargs
            request_kwargs = {
                "headers": self._get_headers(),
                "timeout": timeout,
            }
            # Add client certificate for mTLS
            if self._use_mtls and self._cert_files:
                request_kwargs["cert"] = self._cert_files

            response = self._session.delete(url, **request_kwargs)
        except requests.RequestException as e:
            frappe.logger().error(f"Ponto request failed: {e}")
            user_message = _sanitize_error_message(
                f"Failed to connect to Ponto API: {str(e)}",
                "Unable to connect to the bank service. Please try again later.",
            )
            raise PontoAPIError(
                user_message,
                details={"endpoint": endpoint, "error": str(e)},
            )

        if not response.ok:
            self._handle_error_response(response, endpoint)

        return True

    def get_paginated(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        limit: int = 100,
        max_pages: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Fetch all pages from a paginated endpoint.

        Uses cursor-based pagination via JSON:API links.

        Args:
            endpoint: API endpoint
            params: Initial query parameters
            limit: Items per page (default 100)
            max_pages: Maximum pages to fetch (None for unlimited)

        Returns:
            List of all data items across all pages

        Raises:
            PontoAPIError: For API errors
        """
        results = []
        current_url = endpoint
        current_params = params.copy() if params else {}
        current_params["limit"] = limit
        page_count = 0
        seen_urls = set()

        while current_url:
            if max_pages and page_count >= max_pages:
                frappe.logger().debug(f"Reached max pages ({max_pages}) for {endpoint}")
                break

            # Guard against a non-advancing cursor: a malformed API response that
            # keeps returning the same links.next would otherwise loop forever and
            # grow `results` without bound, exhausting memory. Stop if a URL repeats.
            if current_url in seen_urls:
                frappe.logger().warning(
                    f"Ponto pagination cursor did not advance for {endpoint} "
                    f"(repeated URL after {page_count} pages); stopping."
                )
                break
            seen_urls.add(current_url)

            # First request uses params, subsequent use full URL from links.next
            if page_count == 0:
                data = self.get(current_url, params=current_params)
            else:
                # links.next includes all params
                data = self.get(current_url)

            results.extend(data.get("data", []))
            page_count += 1

            # Get next page URL from JSON:API links
            links = data.get("links", {})
            current_url = links.get("next")

            frappe.logger().debug(
                f"Fetched page {page_count}, items: {len(data.get('data', []))}, "
                f"total so far: {len(results)}"
            )

        return results


def get_ponto_client() -> PontoClient:
    """
    Factory function to get PontoClient instance.

    Returns:
        PontoClient: Client instance ready for API calls
    """
    return PontoClient()
