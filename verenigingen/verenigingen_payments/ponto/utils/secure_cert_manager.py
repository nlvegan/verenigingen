# Copyright (c) 2025, Vegan Netwerk Nederland and contributors
# For license information, please see license.txt

"""
Secure Certificate Manager

Handles temporary certificate and key files with secure cleanup.

Features:
- Context manager protocol for guaranteed cleanup
- Secure deletion (overwrite before delete) for sensitive key material
- Centralized certificate preparation logic
- Works with both encrypted and unencrypted private keys

Usage:
    from verenigingen.verenigingen_payments.ponto.utils.secure_cert_manager import (
        SecureCertManager,
    )

    with SecureCertManager() as cert_manager:
        cert_files = cert_manager.get_cert_files()
        # Use cert_files tuple (cert_path, key_path) with requests
        response = requests.post(url, cert=cert_files, ...)
    # Files are securely cleaned up when context exits
"""

import os
import tempfile
from typing import Optional, Tuple

import frappe
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from frappe import _

from verenigingen.verenigingen_payments.ponto.exceptions import PontoMTLSConfigurationError


class SecureCertManager:
    """
    Secure manager for temporary certificate and key files.

    Uses context manager protocol to ensure files are always cleaned up,
    even on exceptions. Implements secure deletion by overwriting files
    with random data before unlinking.
    """

    # Number of bytes for secure overwrite (matches typical cert/key sizes)
    SECURE_OVERWRITE_PASSES = 3

    @staticmethod
    def _refusal_text(reason: str) -> str:
        """What is wrong, in words an operator can act on. Fixed strings: no key text."""
        texts = {
            "mtls_disabled": _("client certificates are not switched on"),
            "certificate_missing": _("the client certificate is missing"),
            "private_key_missing": _("the private key is missing or cannot be decrypted"),
            "certificate_unreadable": _("the client certificate is not a readable PEM certificate"),
            "private_key_unreadable": _("the private key is not a readable PEM key"),
            "passphrase_missing": _("the private key is encrypted and no passphrase is set"),
            "passphrase_wrong": _("the private key passphrase is wrong"),
            "key_certificate_mismatch": _("the private key does not belong to the client certificate"),
        }
        return texts.get(reason, _("the client certificate and key could not be set up"))

    def __init__(self):
        """Initialize certificate manager."""
        self._cert_path: Optional[str] = None
        self._key_path: Optional[str] = None
        self._is_setup = False
        # Why the last setup_from_settings() returned False: one of REFUSAL_TEXTS' keys, never
        # exception text (a parser error must not be able to carry key material into a log).
        self.failure_reason: Optional[str] = None

    def __enter__(self) -> "SecureCertManager":
        """Enter context manager - files created on demand."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Exit context manager - securely clean up temp files."""
        self._cleanup()
        return False  # Don't suppress exceptions

    def _secure_delete(self, filepath: str):
        """
        Securely delete a file by overwriting with random data before unlinking.

        This helps prevent recovery of sensitive key material from disk.

        Args:
            filepath: Path to file to securely delete
        """
        try:
            if not os.path.exists(filepath):
                return

            # Get file size
            file_size = os.path.getsize(filepath)

            # Overwrite with random data multiple times
            for _ in range(self.SECURE_OVERWRITE_PASSES):
                with open(filepath, "wb") as f:
                    f.write(os.urandom(file_size))
                    f.flush()
                    os.fsync(f.fileno())

            # Now unlink the file
            os.unlink(filepath)
            frappe.logger().debug(f"Securely deleted temp file: {filepath}")

        except Exception as e:
            # Fall back to simple delete
            frappe.logger().warning(f"Secure delete failed, using simple delete: {e}")
            try:
                os.unlink(filepath)
            except Exception:
                pass

    def _cleanup(self):
        """Clean up temporary certificate and key files."""
        for filepath in [self._cert_path, self._key_path]:
            if filepath:
                self._secure_delete(filepath)

        self._cert_path = None
        self._key_path = None
        self._is_setup = False

    def _prepare_private_key(self, key_pem: str, passphrase: Optional[str] = None) -> bytes:
        """
        Prepare private key for use with requests library.

        If the key is encrypted and a passphrase is provided, decrypt it.
        The requests library cannot handle encrypted keys directly.

        Args:
            key_pem: PEM-encoded private key (possibly encrypted)
            passphrase: Passphrase for encrypted key (optional)

        Returns:
            bytes: Decrypted PEM-encoded private key
        """
        key_bytes = key_pem.encode("utf-8")

        # Check if key is encrypted (contains ENCRYPTED in header)
        if b"ENCRYPTED" in key_bytes and passphrase:
            password = passphrase.encode("utf-8")
            private_key = load_pem_private_key(key_bytes, password=password)
            return private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )

        return key_bytes

    def setup_from_settings(self) -> bool:
        """
        Set up certificate files from Ponto Settings.

        Reads certificate and private key from settings, checks that they are usable (both
        parse, the key matches the certificate, an encrypted key has its passphrase), decrypts
        if needed, and writes to secure temporary files.

        Returns:
            bool: True if mTLS is configured and files are set up. On False,
            ``failure_reason`` says why (a fixed code, never key text).
        """
        self.failure_reason = None
        try:
            settings = frappe.get_single("Ponto Settings")

            if not settings.use_ibanity_mtls:
                self.failure_reason = "mtls_disabled"
                return False

            # The key is a Password field: no document read returns it, only get_password does.
            # None when never set, cleared, or stored under an encryption key this site no longer has.
            private_key = settings.get_password("ibanity_private_key", raise_exception=False)
            # The passphrase is optional (Ibanity keys are usually unencrypted); get_password()
            # raises when the Password field is empty, so suppress that and treat it as None.
            passphrase = settings.get_password("ibanity_key_passphrase", raise_exception=False)

            self.failure_reason = self._unusable_reason(settings.ibanity_certificate, private_key, passphrase)
            if self.failure_reason:
                frappe.logger().warning(f"mTLS enabled but not usable: {self.failure_reason}")
                return False

            # Write certificate to temp file
            cert_fd, self._cert_path = tempfile.mkstemp(suffix=".pem", prefix="ponto_cert_")
            try:
                os.write(cert_fd, settings.ibanity_certificate.encode("utf-8"))
            finally:
                os.close(cert_fd)

            # Prepare and write private key (decrypt if needed).
            key_content = self._prepare_private_key(private_key, passphrase)

            key_fd, self._key_path = tempfile.mkstemp(suffix=".pem", prefix="ponto_key_")
            try:
                os.write(key_fd, key_content)
            finally:
                os.close(key_fd)

            # Set restrictive permissions on key file
            os.chmod(self._key_path, 0o600)

            self._is_setup = True
            frappe.logger().debug("Secure certificate manager initialized")
            return True

        except Exception as e:
            # The exception CLASS only: its text can come from a parser that saw the key.
            self.failure_reason = "setup_failed"
            frappe.logger().error(f"Failed to setup mTLS certificates: {type(e).__name__}")
            self._cleanup()
            return False

    @staticmethod
    def _unusable_reason(certificate_pem, private_key_pem, passphrase) -> Optional[str]:
        """Why this certificate/key pair cannot be used for a client-certificate connection, or None.

        "Present" is not "usable": a key that does not parse, one that belongs to another
        certificate, or an encrypted one without (the right) passphrase would otherwise only
        fail at the first handshake, or not at all.
        """
        if not (certificate_pem or "").strip():
            return "certificate_missing"
        if not (private_key_pem or "").strip():
            return "private_key_missing"
        try:
            certificate = x509.load_pem_x509_certificate(certificate_pem.encode("utf-8"))
        except Exception:
            return "certificate_unreadable"

        key_bytes = private_key_pem.encode("utf-8")
        encrypted = b"ENCRYPTED" in key_bytes
        if encrypted and not passphrase:
            return "passphrase_missing"
        try:
            key = load_pem_private_key(key_bytes, password=passphrase.encode("utf-8") if encrypted else None)
        except Exception:
            return "passphrase_wrong" if encrypted else "private_key_unreadable"

        spki = serialization.PublicFormat.SubjectPublicKeyInfo
        der = serialization.Encoding.DER
        if certificate.public_key().public_bytes(der, spki) != key.public_key().public_bytes(der, spki):
            return "key_certificate_mismatch"
        return None

    def setup_or_refuse(self) -> None:
        """Set up from settings, or raise ``PontoMTLSConfigurationError``.

        For a caller that has established that mTLS is switched on: continuing without client
        certificates would send the OAuth credentials to the plain endpoint, so there is no
        "carry on" outcome. Raised before any request. Nothing here logs or returns key text.
        """
        if self.setup_from_settings():
            return
        reason = self.failure_reason or "setup_failed"
        raise PontoMTLSConfigurationError(
            _(
                "Ponto client certificates (mTLS) are switched on in Ponto Settings "
                "(Use Ibanity mTLS Authentication) but {0}. No connection was made. "
                "Fix the certificate and key, or switch mTLS off."
            ).format(self._refusal_text(reason)),
            reason=reason,
        )

    def setup_from_pem(
        self,
        certificate_pem: str,
        private_key_pem: str,
        passphrase: Optional[str] = None,
    ) -> bool:
        """
        Set up certificate files from PEM strings.

        Args:
            certificate_pem: PEM-encoded certificate
            private_key_pem: PEM-encoded private key (possibly encrypted)
            passphrase: Passphrase for encrypted key (optional)

        Returns:
            bool: True if files are set up successfully
        """
        try:
            # Write certificate to temp file
            cert_fd, self._cert_path = tempfile.mkstemp(suffix=".pem", prefix="ponto_cert_")
            try:
                os.write(cert_fd, certificate_pem.encode("utf-8"))
            finally:
                os.close(cert_fd)

            # Prepare and write private key
            key_content = self._prepare_private_key(private_key_pem, passphrase)

            key_fd, self._key_path = tempfile.mkstemp(suffix=".pem", prefix="ponto_key_")
            try:
                os.write(key_fd, key_content)
            finally:
                os.close(key_fd)

            # Set restrictive permissions on key file
            os.chmod(self._key_path, 0o600)

            self._is_setup = True
            return True

        except Exception as e:
            frappe.logger().error(f"Failed to setup certificates from PEM: {e}")
            self._cleanup()
            return False

    def get_cert_files(self) -> Optional[Tuple[str, str]]:
        """
        Get the certificate file paths for use with requests.

        Returns:
            Tuple of (cert_path, key_path) or None if not set up
        """
        if self._is_setup and self._cert_path and self._key_path:
            return (self._cert_path, self._key_path)
        return None

    @property
    def is_configured(self) -> bool:
        """Check if certificates are configured and ready."""
        return self._is_setup


def refusal_message_for(error: Exception, fallback: str) -> str:
    """The text to show a user for ``error`` when a payment could not be started.

    Whoever can change Ponto Settings sees what is wrong: an mTLS refusal names a setting and the
    problem with the key; any other failure keeps ``fallback`` (which carries the error text).
    Anyone else (a member or donor paying, a guest) gets a generic "temporarily unavailable" for
    ANY failure, because a database or transport error string can carry internals. The detail is
    in the Error Log row the caller writes before it calls this.
    """
    if not frappe.has_permission("Ponto Settings", "write"):
        return _(
            "Payments through Ponto are temporarily unavailable. Please try again later or contact the office."
        )
    if isinstance(error, PontoMTLSConfigurationError):
        return str(error.message)
    return fallback
