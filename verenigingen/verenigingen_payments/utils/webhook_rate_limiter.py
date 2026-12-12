"""
Webhook Rate Limiting and DDoS Protection

Provides comprehensive rate limiting specifically designed for payment webhook endpoints
to prevent volumetric attacks and resource exhaustion.
"""

import hashlib
import threading
import time
from typing import Dict, List, Optional, Tuple

import frappe
from frappe import _
from frappe.utils import cint

from verenigingen.utils.security.api_security_framework import OperationType, high_security_api
from verenigingen.utils.security.atomic_counter import decr_if_present, incr_with_ttl
from verenigingen.verenigingen_payments.utils.webhook_ack import log_error_once, short_id

KEY_PREFIX = "webhook_rate_limit"

# Defaults sit near the limits that were EFFECTIVE before the counters moved to Redis: the old
# per-process counters (20/min per IP, 200/min global) were multiplied by the 9 gunicorn
# workers, so a shared 20/200 would have throttled a legitimate Mollie burst (#3492 ruling).
DEFAULT_IP_LIMIT_PER_MINUTE = 180
DEFAULT_WEBHOOK_ID_LIMIT_PER_MINUTE = 5
DEFAULT_GLOBAL_LIMIT_PER_MINUTE = 1800
PENALTY_TTL_SECONDS = 600

# INCR, clamp to the cap (SET clears the TTL, so EXPIRE comes last), all atomically.
_RAISE_PENALTY = """
local n = redis.call('INCR', KEYS[1])
if n > tonumber(ARGV[2]) then redis.call('SET', KEYS[1], ARGV[2]) end
redis.call('EXPIRE', KEYS[1], ARGV[1])
return n
"""


class WebhookRateLimitExceeded(frappe.ValidationError):
    """Raised when webhook rate limit is exceeded"""

    pass


class WebhookRateLimiter:
    """
    Multi-tier rate limiting for webhook endpoints with DDoS protection

    Implements:
    - IP-based rate limiting (prevents IP flooding)
    - Webhook ID-based rate limiting (prevents duplicate webhook spam)
    - Global rate limiting (prevents total system overload)
    - Progressive penalties for repeat offenders

    Counters live in Redis under site-prefixed keys (``frappe.cache.make_key``), so every
    gunicorn worker of a site shares one count and sites on one bench do not share any (#3492).
    Windows are FIXED one-minute buckets (the key carries the window number), so a burst
    straddling a minute boundary can see up to twice the limit. Each key is created with its
    TTL in one Lua script (``incr_with_ttl``), so no key can outlive its window without an expiry.
    A rejected request is not recorded (its increments are undone), as before.
    """

    def __init__(self):
        # Configuration (can be overridden in site_config.json)
        webhook_config = frappe.conf.get("webhook_rate_limiting", {})

        # Limits per minute
        self.ip_limit = cint(webhook_config.get("ip_limit_per_minute", DEFAULT_IP_LIMIT_PER_MINUTE))
        self.webhook_id_limit = cint(
            webhook_config.get("webhook_id_limit_per_minute", DEFAULT_WEBHOOK_ID_LIMIT_PER_MINUTE)
        )
        self.global_limit = cint(
            webhook_config.get("global_limit_per_minute", DEFAULT_GLOBAL_LIMIT_PER_MINUTE)
        )

        # Time windows
        self.time_window = 60  # 1 minute in seconds

        # Progressive penalty settings
        self.penalty_threshold = 3  # Number of violations before penalties start
        self.max_penalty_multiplier = 10

    def check_rate_limit(self, ip_address: str, webhook_id: Optional[str] = None) -> Tuple[bool, str]:
        """
        Check if request should be rate limited

        Args:
            ip_address: Source IP address
            webhook_id: Webhook identifier (optional)

        Returns:
            Tuple[bool, str]: (is_allowed, reason_if_blocked)
        """
        window = self._window_number()
        recorded: List[bytes] = []

        # Global first (most critical), then IP with penalties, then webhook id.
        global_count = self._hit(self._key("global", "", window), recorded)
        if global_count > self.global_limit:
            self._undo(recorded)
            # Once an hour per kind, not per rejected request (#2179).
            log_error_once(
                "Webhook DDoS Protection",
                f"Global webhook rate limit exceeded: {global_count - 1} requests in last minute",
            )
            return False, f"System overloaded. Global rate limit exceeded ({self.global_limit}/min)"

        ip_allowed, ip_reason, ip_count = self._check_ip_limit(ip_address, window, recorded)
        if not ip_allowed:
            self._undo(recorded)
            return False, ip_reason

        if webhook_id:
            webhook_allowed, webhook_reason = self._check_webhook_id_limit(
                webhook_id, window, ip_address, recorded
            )
            if not webhook_allowed:
                self._undo(recorded)
                return False, webhook_reason

        self._relax_penalty_if_well_behaved(ip_address, ip_count)
        return True, "Request allowed"

    def _check_ip_limit(self, ip_address: str, window: int, recorded: List[bytes]) -> Tuple[bool, str, int]:
        """Check IP-based rate limit with progressive penalties."""
        penalty_multiplier = min(self._penalty(ip_address), self.max_penalty_multiplier)
        effective_limit = max(1, self.ip_limit // (1 + penalty_multiplier))

        count = self._hit(self._key("ip", ip_address, window), recorded)
        if count > effective_limit:
            current_count = count - 1
            self._raise_penalty(ip_address)

            # Keyed on the IP: one row per offending address per hour, not per request (#2179).
            log_error_once(
                "Webhook Rate Limiting",
                f"IP rate limit exceeded: {ip_address} made {current_count} requests "
                f"(limit: {effective_limit}, penalty: {penalty_multiplier}x)",
                ip_address,
            )

            penalty_note = f" (penalty: {penalty_multiplier}x)" if penalty_multiplier > 0 else ""
            return (
                False,
                f"IP rate limit exceeded: {current_count}/{effective_limit} per minute{penalty_note}",
                count,
            )

        return True, "IP rate limit check passed", count

    def _check_webhook_id_limit(
        self, webhook_id: str, window: int, ip_address: str, recorded: List[bytes]
    ) -> Tuple[bool, str]:
        """Check webhook ID-based rate limit (prevents duplicate webhook spam)."""
        # The id is caller-chosen: hashed so a long id cannot make an oversized key.
        digest = hashlib.sha256(str(webhook_id).encode()).hexdigest()[:32]
        count = self._hit(self._key("id", digest, window), recorded)
        if count > self.webhook_id_limit:
            current_count = count - 1
            # The id is caller-chosen, so it is cut in the message and NOT in the dedupe key; the
            # key is the requesting IP, which a caller cannot multiply (#2179).
            log_error_once(
                "Webhook Duplicate Protection",
                f"Webhook ID rate limit exceeded: {short_id(webhook_id)} processed {current_count} times "
                "in last minute",
                ip_address,
            )
            return (
                False,
                f"Webhook processed too frequently: {current_count}/{self.webhook_id_limit} per minute",
            )

        return True, "Webhook ID rate limit check passed"

    # ---- shared state -------------------------------------------------

    def _window_number(self) -> int:
        return int(time.time() // self.time_window)

    def _key(self, kind: str, ident: str, window: int) -> bytes:
        return frappe.cache.make_key(f"{KEY_PREFIX}:{kind}:{ident}:{window}")

    def _penalty_key(self, ip_address: str) -> bytes:
        return frappe.cache.make_key(f"{KEY_PREFIX}:penalty:{ip_address}")

    def _hit(self, key: bytes, recorded: List[bytes]) -> int:
        """Atomically count one request; the key always carries a TTL."""
        count = incr_with_ttl(key, 2 * self.time_window)
        recorded.append(key)
        return count

    def _undo(self, recorded: List[bytes]):
        """A rejected request is not recorded (matches the old in-memory behaviour)."""
        for key in recorded:
            decr_if_present(key)

    def _penalty(self, ip_address: str) -> int:
        return cint(frappe.cache.get(self._penalty_key(ip_address)))

    def _raise_penalty(self, ip_address: str):
        """Count one violation, capped at max_penalty_multiplier, and refresh the TTL (one Lua)."""
        frappe.cache.eval(
            _RAISE_PENALTY, 1, self._penalty_key(ip_address), PENALTY_TTL_SECONDS, self.max_penalty_multiplier
        )

    def _relax_penalty_if_well_behaved(self, ip_address: str, ip_count: int):
        """Reset penalty if IP is behaving well."""
        if ip_count < self.ip_limit // 2 and self._penalty(ip_address) > 0:
            if frappe.cache.decrby(self._penalty_key(ip_address), 1) <= 0:
                frappe.cache.delete(self._penalty_key(ip_address))

    def _keys_of_kind(self, kind: str) -> List[str]:
        prefix = frappe.cache.make_key(f"{KEY_PREFIX}:{kind}:").decode()
        return [k.decode()[len(prefix) :] for k in frappe.cache.get_keys(f"{KEY_PREFIX}:{kind}:")]

    def tracked_ips(self) -> set:
        """IPs holding a live counter (any window not yet expired)."""
        return {rest.rsplit(":", 1)[0] for rest in self._keys_of_kind("ip")}

    def clear_state(self):
        """Delete every counter and penalty of this site."""
        frappe.cache.delete_keys(f"{KEY_PREFIX}:")

    def get_stats(self) -> Dict:
        """Get current rate limiting statistics for monitoring"""
        window = self._window_number()
        recent_global = cint(frappe.cache.get(self._key("global", "", window)))
        current = f":{window}"
        recent_ips = len([r for r in self._keys_of_kind("ip") if r.endswith(current)])

        return {
            "global_requests_per_minute": recent_global,
            "global_limit": self.global_limit,
            "active_ips": recent_ips,
            "total_tracked_ips": len(self.tracked_ips()),
            "penalized_ips": len(self._keys_of_kind("penalty")),
            "tracked_webhook_ids": len({r.rsplit(":", 1)[0] for r in self._keys_of_kind("id")}),
            "utilization_percent": (
                (recent_global / self.global_limit) * 100 if self.global_limit > 0 else 0
            ),
        }

    def reset_ip_penalty(self, ip_address: str):
        """Reset penalty for a specific IP (for admin use)"""
        frappe.cache.delete(self._penalty_key(ip_address))
        frappe.logger().info(f"Reset rate limit penalty for IP: {ip_address}")


# Global rate limiter instance
_webhook_rate_limiter = None
_limiter_lock = threading.Lock()


def get_webhook_rate_limiter() -> WebhookRateLimiter:
    """Get or create global webhook rate limiter instance"""
    global _webhook_rate_limiter

    if _webhook_rate_limiter is None:
        with _limiter_lock:
            if _webhook_rate_limiter is None:
                _webhook_rate_limiter = WebhookRateLimiter()

    return _webhook_rate_limiter


def reset_rate_limiter():
    """Reset rate limiter (for testing)"""
    global _webhook_rate_limiter
    with _limiter_lock:
        _webhook_rate_limiter = None
    # The counters are shared state now, so dropping the singleton no longer clears them.
    frappe.cache.delete_keys(f"{KEY_PREFIX}:")


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def get_webhook_rate_limit_stats():
    """API endpoint to get rate limiting statistics.

    allow_guest was removed: the endpoint requires System Settings read,
    so a guest was always rejected anyway, and a guest-accessible endpoint
    contradicts the security decorator.
    """
    # Only allow this for system managers
    if not frappe.has_permission("System Settings", "read"):
        frappe.throw(_("Insufficient permissions to view rate limit statistics"))

    limiter = get_webhook_rate_limiter()
    return limiter.get_stats()
