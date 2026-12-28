"""The ONE driver-level fault injector for tests (#4445).

Raises a real MariaDB error from MySQLdb's ``BaseCursor.execute``, BELOW ``frappe.db.sql`` (which maps 1213 / 1205
to ``QueryDeadlockError`` / ``QueryTimeoutError`` itself) and so below every swallowing layer of the real path.
No business method is mocked. This replaces the per-issue copies (#3758, #4303, #4313, #4314, #4378, #4398).

Two selection modes, which combine (a statement must satisfy every condition given):

* frame keyed: ``frames={"fn_name", ...}`` fires only while a function of that name is on the call stack.
* predicate keyed: ``predicate=lambda text, args: ...`` and/or ``match="substring"`` (searched in the SQL and in
  its arguments) and/or ``write_only=True``.

and two firing modes: once (default; ``skip=N`` lets the first N eligible statements through, so the fault lands
on the N+1st) or ``persistent=True`` (every eligible statement fires, which is what makes a swallow-and-retry
visible).

``rollback_sql`` ("ROLLBACK", or "ROLLBACK TO SAVEPOINT x") is issued before a 1213 or a 1020 is raised, as the
server rolls the transaction back for both (1020 measured on 11.8, #4732); a 1205 undoes only the failing
statement, so it never rolls back.

It yields a ``Firings`` record. A test MUST assert on it (``assertTrue(fired, ...)``): a fault that never fired
turns a "the error propagates" test into one that passes against the unfixed code.

``information_schema`` statements never fire unless ``include_information_schema=True``.
"""
import re
import sys
from contextlib import contextmanager
from unittest.mock import patch

import MySQLdb
import MySQLdb.cursors

_WRITE = re.compile(r"^\s*(insert|update|delete|replace)\b", re.I)
_SELECT = re.compile(r"^\s*select\b", re.I)
_MESSAGES = {
    1213: "Deadlock found when trying to get lock",
    1205: "Lock wait timeout exceeded",
    1020: "Record has changed since last read in table",
}
_ROLLS_BACK = (1213, 1020)


def is_write_statement(text):
    """True for INSERT / UPDATE / DELETE / REPLACE."""
    return bool(_WRITE.match(text))


def is_select_statement(text):
    """True for SELECT."""
    return bool(_SELECT.match(text))


class Firings(list):
    """The statements that fired (first 160 chars each).

    ``matched``: every statement that satisfied the selectors, including the ``skip`` ones let through.
    ``seen``: every statement executed while the fault was installed (text + args), only with ``record_seen``.
    ``after``: the firings after the first, i.e. work repeated on a transaction a persistent fault broke.
    """

    def __init__(self):
        super().__init__()
        self.matched = []
        self.seen = []

    @property
    def after(self):
        return self[1:]


def _under_frame(start, frames):
    frame = start
    while frame:
        if frame.f_code.co_name in frames:
            return True
        frame = frame.f_back
    return False


@contextmanager
def driver_fault(
    code=1213,
    *,
    frames=None,
    predicate=None,
    match=None,
    write_only=False,
    skip=0,
    persistent=False,
    rollback_sql=None,
    error_class=None,
    message=None,
    include_information_schema=False,
    record_seen=False,
):
    """Raise MariaDB error ``code`` from the driver cursor for the selected statements. See the module doc.

    ``error_class`` defaults to ``MySQLdb.OperationalError``; pass ``MySQLdb.ProgrammingError`` for the errors
    the driver raises that way (1064). ``message`` overrides the text of the error."""
    firings = Firings()
    real = MySQLdb.cursors.BaseCursor.execute
    raised = error_class or MySQLdb.OperationalError
    text_of_error = message or _MESSAGES.get(code, f"injected {code}")
    wanted_frames = None if frames is None else frozenset(frames)

    def selected(text, args, caller):
        if not include_information_schema and "information_schema" in text.lower():
            return False
        if write_only and not _WRITE.match(text):
            return False
        if match is not None and match not in text and match not in str(args):
            return False
        if predicate is not None and not predicate(text, args):
            return False
        return wanted_frames is None or _under_frame(caller, wanted_frames)

    def execute(self, query, args=None):
        text = query.decode() if isinstance(query, bytes) else str(query)
        if record_seen:
            firings.seen.append(f"{text} {args!r}")
        if (persistent or not firings) and selected(text, args, sys._getframe(1)):
            firings.matched.append(text[:160])
            if len(firings.matched) > skip:
                firings.append(text[:160])
                if rollback_sql and code in _ROLLS_BACK:
                    real(self, rollback_sql)
                raise raised(code, text_of_error)
        return real(self, query, args)

    with patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
        yield firings


def db_fault_below(frame_names, code=1213, write_only=True, skip=0, match=None):
    """Preset kept for its many callers (#3758): fire ONCE on the first write (``write_only=False`` lets a
    read fire) issued while a frame in ``frame_names`` is on the stack; ``skip`` lets the first N through;
    ``match`` limits it to statements containing that text. Yields the ``Firings`` list."""
    return driver_fault(code, frames=frame_names, write_only=write_only, skip=skip, match=match)


def persistent_select_fault(frame_names, table, code=1213, rollback_sql=None):
    """Preset (#4303): fire on EVERY SELECT on ``table`` while a frame in ``frame_names`` is on the stack, i.e.
    a persistent read-side fault, so a swallow-and-retry shows up in ``Firings.after``. A non-lock ``code``
    (1064) is raised as the driver raises it, ``ProgrammingError``."""
    return driver_fault(
        code,
        frames=frame_names,
        match=f"`tab{table}`",
        predicate=lambda text, args: is_select_statement(text),
        persistent=True,
        rollback_sql=rollback_sql,
        error_class=None if code in _MESSAGES else MySQLdb.ProgrammingError,
        message=None if code in _MESSAGES else "injected ordinary error",
    )
