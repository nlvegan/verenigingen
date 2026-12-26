# Copyright (c) 2025, Vegan Netwerk Nederland and contributors
# For license information, please see license.txt

"""
Ponto Webhook Security

Handles JWT-based webhook signature verification for Ibanity/Ponto webhooks.
Ibanity uses RS512 JWT signatures with JWKS for key management.

The verification process:
1. Fetch signing keys from Ibanity's JWKS endpoint
2. Decode and verify the JWT signature header using RS512
3. Validate claims: audience, issuer, exp, iat
4. Verify payload digest matches SHA-512 hash of request body

Usage:
    from verenigingen.verenigingen_payments.ponto.utils.webhook_security import (
        verify_ponto_webhook,
    )

    try:
        claims = verify_ponto_webhook(
            payload=request.get_data(),
            signature=request.headers.get("Signature"),
            application_id="your-app-id",
        )
    except PontoWebhookError as e:
        # Handle verification failure
"""

import base64
import hashlib
import re
import time
from typing import Any, Dict, Optional

import frappe
import jwt
import requests
from jwt import PyJWKClient
from jwt.api_jwk import PyJWKSet

from verenigingen.verenigingen_payments.ponto.exceptions import PontoWebhookError
from verenigingen.verenigingen_payments.ponto.utils.secure_cert_manager import SecureCertManager

# Ibanity API endpoints
# All Ponto Connect mTLS operations go through api.ibanity.com, not api.myponto.com
IBANITY_API_BASE = "https://api.ibanity.com"
IBANITY_PONTO_API_BASE = IBANITY_API_BASE  # Webhook issuer is api.ibanity.com for mTLS

# JWKS endpoint - Ibanity publishes signing keys here
# Webhook keys are served from the main Ibanity API, not myponto.com
# See: https://documentation.ibanity.com/webhooks/api
IBANITY_JWKS_URL = f"{IBANITY_API_BASE}/webhooks/keys"
IBANITY_PONTO_JWKS_URL = IBANITY_JWKS_URL  # Same endpoint for all Ibanity products

# Default tolerance for timestamp validation (seconds)
DEFAULT_TOLERANCE = 30

# Algorithm used by Ibanity for JWT signing
SIGNING_ALGORITHM = "RS512"


class PontoWebhookVerifier:
    """
    Verifies Ponto webhook signatures using JWT/JWKS.

    Ibanity uses RS512 JWT signatures with rotating keys managed via JWKS.
    This class handles key fetching, caching, and signature verification.
    """

    # Cache JWKS keys for 5 minutes
    JWKS_CACHE_KEY = "ponto_webhook_jwks"
    JWKS_CACHE_TTL = 300

    def __init__(
        self,
        application_id: str,
        issuer: str = None,
        tolerance: int = DEFAULT_TOLERANCE,
        jwks_url: str = None,
    ):
        """
        Initialize the webhook verifier.

        Args:
            application_id: Ponto application ID (used as JWT audience)
            issuer: Expected JWT issuer (defaults to Ponto API base URL)
            tolerance: Timestamp tolerance in seconds (default 30)
            jwks_url: JWKS endpoint URL (defaults to Ibanity endpoint)
        """
        self.application_id = application_id
        self.issuer = issuer or IBANITY_PONTO_API_BASE
        self.tolerance = tolerance
        self.jwks_url = jwks_url or IBANITY_PONTO_JWKS_URL
        self._jwks_client = None

    def _get_jwks_client(self) -> PyJWKClient:
        """
        Get or create the JWKS client with caching.

        Returns:
            PyJWKClient configured with the JWKS endpoint
        """
        if self._jwks_client is None:
            self._jwks_client = PyJWKClient(self.jwks_url, cache_keys=True)
        return self._jwks_client

    def _is_mtls_enabled(self) -> bool:
        """Check if mTLS is enabled in Ponto Settings.

        An unreadable setting is not "off": the error propagates (to ``_fetch_signing_key``, which
        turns it into a PontoWebhookError, so the delivery is rejected and can be retried). This only
        fetches public keys, so no credential was at stake, but a read failure must not silently pick
        the other transport either.
        """
        return bool(frappe.get_single("Ponto Settings").use_ibanity_mtls)

    def _fetch_jwks_with_mtls(self) -> dict:
        """
        Fetch JWKS using mTLS authentication with caching.

        Uses Frappe's cache to store JWKS keys, falling back to cached keys
        if Ibanity's endpoint is temporarily unavailable (503 errors).

        Returns:
            JWKS response as dict

        Raises:
            PontoWebhookError: If fetch fails and no cached keys available
        """
        # Try to get from cache first
        cached_jwks = frappe.cache().get_value(self.JWKS_CACHE_KEY)

        with SecureCertManager() as cert_manager:
            if not cert_manager.setup_from_settings():
                # If we have cached keys, use them during cert setup issues
                if cached_jwks:
                    frappe.logger().warning("mTLS cert setup failed, using cached JWKS keys")
                    return cached_jwks
                raise PontoWebhookError(
                    message="Failed to setup mTLS certificates for JWKS fetch",
                    details={"jwks_url": self.jwks_url},
                )

            cert_files = cert_manager.get_cert_files()
            try:
                response = requests.get(
                    self.jwks_url,
                    cert=cert_files,
                    timeout=30,
                )
                response.raise_for_status()
                jwks_data = response.json()

                # Cache the successful response
                frappe.cache().set_value(
                    self.JWKS_CACHE_KEY,
                    jwks_data,
                    expires_in_sec=self.JWKS_CACHE_TTL,
                )

                return jwks_data

            except requests.RequestException as e:
                # If we have cached keys and this is a temporary error, use cache
                error_str = str(e)
                is_temporary = any(
                    code in error_str for code in ["503", "502", "504", "Connection", "Timeout"]
                )

                if cached_jwks and is_temporary:
                    frappe.logger().warning(f"JWKS fetch failed ({error_str}), using cached keys")
                    return cached_jwks

                raise PontoWebhookError(
                    message="Failed to fetch JWKS with mTLS",
                    details={"error": error_str, "jwks_url": self.jwks_url},
                )

    def _fetch_signing_key(self, token: str):
        """
        Fetch the signing key for a given JWT token.

        Uses mTLS if enabled in settings, otherwise falls back to standard HTTPS.

        Args:
            token: JWT token string

        Returns:
            Signing key for verification

        Raises:
            PontoWebhookError: If key cannot be fetched
        """
        try:
            # Get the key ID from the token header
            unverified_header = jwt.get_unverified_header(token)
            kid = unverified_header.get("kid")

            if self._is_mtls_enabled():
                # Fetch JWKS with mTLS
                jwks_data = self._fetch_jwks_with_mtls()
                jwks = PyJWKSet.from_dict(jwks_data)

                # Find the key by kid
                for key in jwks.keys:
                    if key.key_id == kid:
                        return key
                raise PontoWebhookError(
                    message="Signing key not found in JWKS",
                    details={"kid": kid, "available_kids": [k.key_id for k in jwks.keys]},
                )
            else:
                # Use standard PyJWKClient (no mTLS)
                jwks_client = self._get_jwks_client()
                return jwks_client.get_signing_key_from_jwt(token)

        except jwt.exceptions.PyJWKClientError as e:
            frappe.logger().error(f"Failed to fetch JWKS signing key: {e}")
            raise PontoWebhookError(
                message="Failed to fetch webhook signing keys",
                details={"error": str(e), "jwks_url": self.jwks_url},
            )
        except PontoWebhookError:
            raise
        except Exception as e:
            frappe.logger().error(f"Unexpected error fetching JWKS key: {e}")
            raise PontoWebhookError(
                message="Unexpected error fetching webhook signing keys",
                details={"error": str(e)},
            )

    def _compute_payload_digest(self, payload: bytes) -> str:
        """
        Compute SHA-512 base64 digest of payload.

        Args:
            payload: Raw request body bytes

        Returns:
            Base64-encoded SHA-512 digest
        """
        digest = hashlib.sha512(payload).digest()
        return base64.b64encode(digest).decode("utf-8")

    def verify(self, payload: bytes, signature: str) -> Dict[str, Any]:
        """
        Verify a Ponto webhook signature.

        Args:
            payload: Raw request body (bytes)
            signature: JWT signature from Signature header

        Returns:
            Dict with verified JWT claims

        Raises:
            PontoWebhookError: If verification fails
        """
        if not signature:
            raise PontoWebhookError(
                message="Missing webhook signature",
                details={"reason": "No Signature header provided"},
            )

        if not payload:
            raise PontoWebhookError(
                message="Empty webhook payload",
                details={"reason": "Request body is empty"},
            )

        try:
            # Fetch signing key from JWKS
            signing_key = self._fetch_signing_key(signature)

            # Decode and verify JWT
            claims = jwt.decode(
                signature,
                key=signing_key.key,
                algorithms=[SIGNING_ALGORITHM],
                audience=self.application_id,
                issuer=self.issuer,
                options={
                    "verify_aud": True,
                    "verify_iss": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "require": ["exp", "iat", "aud", "iss", "digest"],
                },
                leeway=self.tolerance,
            )

            # Verify payload digest
            expected_digest = claims.get("digest")
            if expected_digest:
                actual_digest = self._compute_payload_digest(payload)
                if expected_digest != actual_digest:
                    raise PontoWebhookError(
                        message="Webhook payload digest mismatch",
                        details={
                            "reason": "The payload has been tampered with",
                            "expected_digest_prefix": expected_digest[:20] + "...",
                            "actual_digest_prefix": actual_digest[:20] + "...",
                        },
                    )

            # Validate issued-at within tolerance
            iat = claims.get("iat")
            if iat:
                now = time.time()
                if abs(now - iat) > self.tolerance:
                    raise PontoWebhookError(
                        message="Webhook timestamp out of tolerance",
                        details={
                            "reason": "iat claim is too old or in the future",
                            "iat": iat,
                            "now": now,
                            "tolerance": self.tolerance,
                        },
                    )

            frappe.logger().info(
                f"Ponto webhook signature verified successfully for audience {self.application_id}"
            )
            return claims

        except jwt.ExpiredSignatureError:
            raise PontoWebhookError(
                message="Webhook signature expired",
                details={
                    "reason": "JWT exp claim indicates signature has expired",
                    **token_time_diagnostics(signature),
                },
            )
        except jwt.ImmatureSignatureError as e:
            # iat/nbf in the future beyond the leeway: a fast Ibanity clock or a slow ours
            raise PontoWebhookError(
                message="Webhook signature not yet valid",
                details={"reason": str(e), **token_time_diagnostics(signature)},
            )
        except jwt.InvalidAudienceError:
            raise PontoWebhookError(
                message="Invalid webhook audience",
                details={
                    "reason": "JWT aud claim does not match application ID",
                    "expected_audience": self.application_id,
                    "received_audience": received_claim(signature, "aud"),
                },
            )
        except jwt.InvalidIssuerError:
            raise PontoWebhookError(
                message="Invalid webhook issuer",
                details={
                    "reason": "JWT iss claim does not match expected issuer",
                    "expected_issuer": self.issuer,
                    "received_issuer": received_claim(signature, "iss"),
                },
            )
        except jwt.InvalidAlgorithmError:
            raise PontoWebhookError(
                message="Invalid webhook signature algorithm",
                details={
                    "reason": f"Expected {SIGNING_ALGORITHM} algorithm",
                    "received_algorithm": received_header_alg(signature),
                },
            )
        except jwt.DecodeError as e:
            raise PontoWebhookError(
                message="Failed to decode webhook signature",
                details={"reason": str(e)},
            )
        except PontoWebhookError:
            # Re-raise our own exceptions
            raise
        except Exception as e:
            frappe.logger().error(f"Unexpected webhook verification error: {e}")
            raise PontoWebhookError(
                message="Webhook verification failed",
                details={"error": str(e)},
            )


def received_claim(signature, claim: str) -> Any:
    """A claim a webhook JWT carries, read WITHOUT verifying it, for diagnostics only (#2172).

    Called after verification already failed, so nothing trusts the value (aud and iss are
    public identifiers). The claim may be a string, a list, of any JSON type, or missing. Never
    raises: a token that cannot be read yields None, and the value is cut so a caller cannot
    bloat the Error Log.
    """
    try:
        value = jwt.decode(signature, options={"verify_signature": False}).get(claim)
    except Exception:
        return None
    if isinstance(value, list):
        return [str(v)[:200] for v in value[:5]]
    return None if value is None else str(value)[:200]


def received_header_alg(signature) -> Any:
    """The ``alg`` a webhook JWT's header carries, read WITHOUT verifying it (#2324).

    Diagnostics only, called after verification already failed. Never raises: an unreadable
    token yields None, and the value is cut so a caller cannot bloat the Error Log.
    """
    try:
        value = jwt.get_unverified_header(signature).get("alg")
    except Exception:
        return None
    # a hostile header must not smuggle line breaks or control bytes into the Error Log
    return None if value is None else re.sub(r"[^\x20-\x7e]", "?", str(value))[:50]


def token_time_diagnostics(signature) -> Dict[str, Any]:
    """``exp``, ``iat`` and ``nbf`` of a webhook JWT (unverified) next to the server clock (#2324).

    Without the server's own epoch, a clock skew and a replayed old delivery look the same.
    Never raises; the claims are None when the token cannot be read.
    """
    return {
        "exp": received_claim(signature, "exp"),
        "iat": received_claim(signature, "iat"),
        "nbf": received_claim(signature, "nbf"),
        "server_time": int(time.time()),
    }


def verify_ponto_webhook(
    payload: bytes,
    signature: str,
    application_id: str = None,
    issuer: str = None,
    tolerance: int = DEFAULT_TOLERANCE,
) -> Dict[str, Any]:
    """
    Verify a Ponto webhook signature.

    Convenience function that creates a verifier and validates the webhook.

    Args:
        payload: Raw request body (bytes)
        signature: JWT signature from Signature header
        application_id: Ponto application ID (uses settings if not provided)
        issuer: Expected JWT issuer (defaults to Ponto API)
        tolerance: Timestamp tolerance in seconds

    Returns:
        Dict with verified JWT claims

    Raises:
        PontoWebhookError: If verification fails
    """
    # Get application ID from settings if not provided
    if not application_id:
        settings = frappe.get_single("Ponto Settings")
        # The webhook JWT aud is the client ID of the active environment (#2172); a
        # blank webhook_application_id falls back to it
        application_id = settings.get_webhook_application_id()

    if not application_id:
        raise PontoWebhookError(
            message="Cannot verify webhook: no application ID configured",
            details={"reason": "Configure client_id in Ponto Settings"},
        )

    verifier = PontoWebhookVerifier(
        application_id=application_id,
        issuer=issuer,
        tolerance=tolerance,
    )

    return verifier.verify(payload, signature)


def get_webhook_verifier(
    application_id: str = None,
    issuer: str = None,
    tolerance: int = DEFAULT_TOLERANCE,
) -> PontoWebhookVerifier:
    """
    Factory function to get a configured webhook verifier.

    Args:
        application_id: Ponto application ID (uses settings if not provided)
        issuer: Expected JWT issuer
        tolerance: Timestamp tolerance in seconds

    Returns:
        Configured PontoWebhookVerifier instance
    """
    if not application_id:
        settings = frappe.get_single("Ponto Settings")
        application_id = settings.get_active_client_id()

    return PontoWebhookVerifier(
        application_id=application_id,
        issuer=issuer,
        tolerance=tolerance,
    )
