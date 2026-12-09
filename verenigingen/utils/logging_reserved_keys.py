"""One definition of the LogRecord keys that ``extra=`` may not carry, and the two merge policies.

``Logger.makeRecord`` raises ``KeyError("Attempt to overwrite ...")`` for any ``extra`` key that is
an attribute of a LogRecord, or ``message``/``asctime``. Callers that forward caller-supplied keys
into ``extra=`` therefore need to rename or drop those keys (#2954, #2977).

The two policies differ on purpose; they decide what ends up in the log, which someone may parse:

* ``merge_keeping_reserved_as_ctx`` (MollieLogger): reserved key -> ``ctx_<key>``, others unchanged.
* ``merge_ctx_prefixed`` (error_handling.log_error): every key -> ``ctx_<key>``, except the keys
  the caller names in ``dropped``, which are discarded.
"""

import logging
from typing import Any, Dict, Iterable

# Derived from a real LogRecord so it cannot drift from the stdlib (e.g. taskName arrived in 3.12);
# "message"/"asctime" are rejected by makeRecord too but are set only on formatting, so they are
# not in __dict__.
LOG_RECORD_RESERVED_KEYS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
}


def merge_keeping_reserved_as_ctx(context: Dict[str, Any], caller_kwargs: Dict[str, Any]) -> None:
    """Merge caller kwargs into ``context``; a reserved LogRecord key is kept as ``ctx_<key>``."""
    for key, value in caller_kwargs.items():
        context[f"ctx_{key}" if key in LOG_RECORD_RESERVED_KEYS else key] = value


def merge_ctx_prefixed(
    context: Dict[str, Any], caller_context: Dict[str, Any], dropped: Iterable[str] = ()
) -> None:
    """Merge caller context into ``context`` as ``ctx_<key>``, discarding the keys in ``dropped``."""
    for key, value in caller_context.items():
        if key not in dropped:
            context[f"ctx_{key}"] = value
