"""One atomic, always-expiring counter for the rate limiters (#3492).

``INCRBY`` then a separate ``EXPIRE`` is two round-trips: a crash between them leaves a
counter with no TTL, and a limiter that keys on it then blocks forever once the limit is
reached. Both steps run in ONE Lua script, which is atomic on every Redis version (EXPIRE NX
and MULTI-with-conditions are not available before Redis 7). The TTL is set only when the key
has none, so the window is fixed from the first count and a key that lost its TTL is repaired
by the next hit.

Keys must be built with ``frappe.cache.make_key`` (site-prefixed): raw redis calls do not
prefix them.
"""

import frappe
from frappe.utils import cint

_INCR_WITH_TTL = """
local n = redis.call('INCRBY', KEYS[1], 1)
if redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return n
"""

# DECR only a key that still exists: DECRBY on an expired key would create it at -1 with no TTL.
_DECR_IF_PRESENT = """
if redis.call('EXISTS', KEYS[1]) == 1 then return redis.call('DECRBY', KEYS[1], 1) end
return 0
"""


def incr_with_ttl(key, ttl_seconds: int) -> int:
    """Atomically add one to ``key`` and return the new count; the key always has a TTL."""
    return cint(frappe.cache.eval(_INCR_WITH_TTL, 1, key, int(ttl_seconds)))


def decr_if_present(key) -> int:
    """Undo one ``incr_with_ttl`` without resurrecting a key that already expired."""
    return cint(frappe.cache.eval(_DECR_IF_PRESENT, 1, key))
