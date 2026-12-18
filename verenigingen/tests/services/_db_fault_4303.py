"""Driver-level fault injector for #4303: a persistent 1213/1205 (or ordinary error) on matching SELECTs.

Injected at MySQLdb's Cursor.execute, below frappe.db.sql (which maps 1213/1205 to QueryDeadlockError /
QueryTimeoutError itself) and so below every swallowing layer. Precedent: event_application/_db_fault_3758.py,
which only fires on the first WRITE; the payment-history reads need a persistent, read-side fault.
"""
import re
import sys
from contextlib import contextmanager
from unittest.mock import patch

import MySQLdb
import MySQLdb.cursors

_SELECT = re.compile(r"^\s*select\b", re.I)


@contextmanager
def persistent_select_fault(frame_names, table, code=1213, real_rollback=False):
    """Raise MariaDB error ``code`` from EVERY SELECT on ``table`` issued while a frame in ``frame_names``
    is on the stack (a persistent lock error, which is what makes a swallow-and-retry visible).
    ``real_rollback`` issues a real ROLLBACK first, as the server does for 1213.
    Yields ``(fired, after)``: the faulted statements, and every later statement touching ``table``."""
    fired, after = [], []
    real = MySQLdb.cursors.BaseCursor.execute
    errors = {1213: "Deadlock found when trying to get lock", 1205: "Lock wait timeout exceeded"}

    def execute(self, query, args=None):
        text = query.decode() if isinstance(query, bytes) else str(query)
        if f"`tab{table}`" in text and _SELECT.match(text) and "information_schema" not in text.lower():
            frame = sys._getframe(1)
            while frame:
                if frame.f_code.co_name in frame_names:
                    if fired:
                        after.append(text[:120])
                    fired.append(text[:120])
                    if real_rollback and code == 1213:
                        real(self, "ROLLBACK")
                    if code in errors:
                        raise MySQLdb.OperationalError(code, errors[code])
                    raise MySQLdb.ProgrammingError(code, "injected ordinary error")
                frame = frame.f_back
        return real(self, query, args)

    with patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
        yield fired, after
