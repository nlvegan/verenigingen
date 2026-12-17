"""Fault injector for #3758: raises a real driver-level 1213/1205 from MySQLdb's Cursor.execute."""
import re
import sys
from contextlib import contextmanager
from unittest.mock import patch

import MySQLdb
import MySQLdb.cursors

_WRITE = re.compile(r"^\s*(insert|update|delete|replace)\b", re.I)


@contextmanager
def db_fault_below(frame_names, code=1213, write_only=True):
    """Raise MariaDB error ``code`` from the first write issued while any frame in ``frame_names`` is on the
    stack. Injected at the driver cursor, below frappe.db.sql (which maps 1213/1205 to QueryDeadlockError /
    QueryTimeoutError itself) and so below every swallowing layer of the real path. information_schema and
    reads never fire. Yields a list of the statements that fired."""
    fired = []
    real = MySQLdb.cursors.BaseCursor.execute

    def execute(self, query, args=None):
        text = query.decode() if isinstance(query, bytes) else str(query)
        if not fired and "information_schema" not in text.lower() and (not write_only or _WRITE.match(text)):
            frame = sys._getframe(1)
            while frame:
                if frame.f_code.co_name in frame_names:
                    fired.append(text[:160])
                    msg = "Deadlock found when trying to get lock" if code == 1213 else "Lock wait timeout exceeded"
                    raise MySQLdb.OperationalError(code, msg)
                frame = frame.f_back
        return real(self, query, args)

    with patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
        yield fired
