"""One atomic, always-expiring counter for the rate limiters (#3492).

``INCRBY`` then a separate ``EXPIRE`` is two round-trips: a crash between them leaves a
counter with no TTL, and a limiter that keys on it then blocks forever once the limit is
reached. Here both commands run in ONE MULTI, and ``EXPIRE ... NX`` (Redis 7+) only sets a
TTL when the key has none, so the window is fixed from the first count and a key that lost its
TTL is repaired by the next hit.

Keys must be built with ``frappe.cache.make_key`` (site-prefixed): raw redis calls do not
prefix them.
"""

import frappe
from frappe.utils import cint


def incr_with_ttl(key, ttl_seconds: int) -> int:
    """Atomically add one to ``key`` and return the new count; the key always has a TTL."""
    pipe = frappe.cache.pipeline(transaction=True)
    pipe.incrby(key, 1)
    pipe.expire(key, ttl_seconds, nx=True)
    return cint(pipe.execute()[0])
