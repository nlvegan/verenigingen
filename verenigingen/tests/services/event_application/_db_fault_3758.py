"""Fault injector for #3758: raises a real driver-level 1213/1205 from MySQLdb's Cursor.execute."""
import re
import sys
from contextlib import contextmanager
from unittest.mock import patch

import MySQLdb
import MySQLdb.cursors

_WRITE = re.compile(r"^\s*(insert|update|delete|replace)\b", re.I)
_MESSAGES = {1213: "Deadlock found when trying to get lock", 1205: "Lock wait timeout exceeded"}


@contextmanager
def db_fault_below(frame_names, code=1213, write_only=True, skip=0, match=None):
    """Raise MariaDB error ``code`` from the first write issued while any frame in ``frame_names`` is on the
    stack. Injected at the driver cursor, below frappe.db.sql (which maps 1213/1205 to QueryDeadlockError /
    QueryTimeoutError itself) and so below every swallowing layer of the real path. information_schema and
    reads never fire (unless ``write_only=False``). ``match`` limits the fault to statements containing that text and ``skip`` lets the first
    N matching writes under those frames through (#4437). Yields a list of the statements that fired."""
    fired = []
    seen = [0]
    real = MySQLdb.cursors.BaseCursor.execute

    def execute(self, query, args=None):
        text = query.decode() if isinstance(query, bytes) else str(query)
        eligible = (
            not fired
            and "information_schema" not in text.lower()
            and (not write_only or _WRITE.match(text))
            and (match is None or match in text)
        )
        if eligible:
            frame = sys._getframe(1)
            while frame:
                if frame.f_code.co_name in frame_names:
                    seen[0] += 1
                    if seen[0] > skip:
                        fired.append(text[:160])
                        msg = _MESSAGES.get(code, f"injected {code}")
                        raise MySQLdb.OperationalError(code, msg)
                    break
                frame = frame.f_back
        return real(self, query, args)

    with patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
        yield fired
