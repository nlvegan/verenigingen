"""Small attribute-swapping context managers shared by the #701 savepoint tests
(`test_atomic_migration_operation_savepoints.py`, `test_migration_transaction_savepoints.py`).

`unittest.mock.patch.object` does not fit either case cleanly:

* `frappe.db.rollback` is a bound method on the live connection object, and these
  tests need the replacement to still call through to the real implementation
  while recording how it was invoked -- `patch.object(..., wraps=...)` works for a
  plain function but `frappe.db` is a singleton shared across the whole test
  process, so swapping the attribute directly and restoring it in a `finally` is
  the more explicit, less surprising choice here.
* `security_helper.rollback_to_savepoint` / `security_helper.release_savepoint_if_present`
  are plain names imported into that module's namespace (`from
  verenigingen.utils.transaction_errors import ...`), not `frappe.X` attributes,
  so patching `security_helper.frappe` (as the older mock-based
  `test_migration_transaction.py` suite does) does not reach them at all --
  they must be patched by name on the module itself.
"""

from contextlib import contextmanager

import frappe


def swap_db_attr(name, replacement):
    """Install `replacement` as `frappe.db.<name>`; return a callable that undoes it.

    `commit`, `get_value`, `rollback`, ... are CLASS attributes of `Database`. Restoring with
    `frappe.db.<name> = original` writes an INSTANCE attribute that outlives the test and shadows the
    class for the rest of the process (it disarms SingletonSnapshot's commit detector, #4232, and
    zeroes query counters, #4231). So the restorer deletes the attribute unless the connection
    already carried its own before the swap, in which case it puts that one back.

    The live `frappe.local.db` is resolved when the restorer runs: a reconnect mid-test replaces the
    object, and popping from the dead one would leave the live connection wrapped.
    """
    db = frappe.local.db
    had_own = name in db.__dict__
    own_value = db.__dict__.get(name)
    setattr(db, name, replacement)

    def restore():
        live = frappe.local.db
        if live is db and had_own:
            setattr(live, name, own_value)
        else:
            live.__dict__.pop(name, None)

    return restore


@contextmanager
def patch_db_attr(name, replacement):
    """Swap `frappe.db.<name>` for the duration of the block; see `swap_db_attr`."""
    restore = swap_db_attr(name, replacement)
    try:
        yield
    finally:
        restore()


@contextmanager
def patch_db_rollback(replacement):
    """Swap `frappe.db.rollback` for the duration of the block."""
    with patch_db_attr("rollback", replacement):
        yield


@contextmanager
def patch_module_attr(module, name, replacement):
    """Swap a plain module-level attribute (a function imported by name, not a
    `frappe.db` method)."""
    original = getattr(module, name)
    setattr(module, name, replacement)
    try:
        yield
    finally:
        setattr(module, name, original)
