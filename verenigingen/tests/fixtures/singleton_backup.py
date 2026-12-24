"""
Singleton DocType Backup/Restore Utility for Tests

Prevents tests from permanently corrupting singleton settings like
Ponto Settings, Verenigingen Settings, etc.

TWO FLAVOURS (#2160). Pick by one question: does anything COMMIT between `backup()`
and `restore()`?

* `SingletonSnapshot` / `singleton_snapshot` / `snapshot_singleton` /
  `SingletonSnapshotMixin` -- DEFAULT. Never commits. If a commit lands inside the
  window, `restore()` still puts the values back (uncommitted) and then raises
  `AssertionError`, so the leak reddens the test that caused it instead of a stranger
  later in the shard.
* `CommittingSingletonBackup` / `committing_singleton_backup` /
  `committing_backup_singleton` / `CommittingSingletonBackupMixin` -- ends in
  `frappe.db.commit()`. Only for a window that really commits (a test or class setup
  that saves credentials and commits, production code under test that commits, or the
  harness drain in a class-level window). A committing restore makes any incomplete
  restore permanent for the rest of the shard (#2029, #2091).

The usage examples below show the flavour-neutral shape; substitute the name you need.

Usage:

1. As a context manager:
    ```python
    from verenigingen.tests.fixtures.singleton_backup import singleton_snapshot

    def test_something(self):
        with singleton_snapshot("Ponto Settings"):
            settings = frappe.get_single("Ponto Settings")
            settings.sandbox_mode = 0  # Modify for test
            settings.save()
            # ... test code ...
        # Original values automatically restored
    ```

2. As a decorator:
    ```python
    from verenigingen.tests.fixtures.singleton_backup import snapshot_singleton

    @snapshot_singleton("Ponto Settings")
    def test_something(self):
        # Modify settings freely - they'll be restored after
        pass

    # Multiple singletons:
    @snapshot_singleton("Ponto Settings", "Verenigingen Settings")
    def test_something(self):
        pass
    ```

3. In setUpClass/tearDownClass:
    ```python
    from verenigingen.tests.fixtures.singleton_backup import SingletonSnapshot

    class TestMyFeature(FrappeTestCase):
        @classmethod
        def setUpClass(cls):
            super().setUpClass()
            cls._singleton_backup = SingletonSnapshot("Ponto Settings")
            cls._singleton_backup.backup()
            # Now safe to modify settings

        @classmethod
        def tearDownClass(cls):
            cls._singleton_backup.restore()
            super().tearDownClass()
    ```

4. Multiple singletons:
    ```python
    with singleton_snapshot("Ponto Settings", "Verenigingen Settings"):
        # Both will be restored
        pass
    ```
"""

import functools
import traceback
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

import frappe
from frappe.utils.password import (
    get_decrypted_password,
    remove_encrypted_password,
    set_encrypted_password,
)

# At module level, not inside `restore()`: the first import runs ERPNext's `BootStrapTestData()`, which
# commits, and in `restore()` that persisted a half-restored Single (#4679).
from verenigingen.tests.fixtures.enhanced_test_factory import suspend_insert_capture
from verenigingen.tests.harness_logger import get_harness_logger

# Cache-clearing methods to call after a restore, per doctype.
#
# `restore()` deliberately does not run `on_update` (see `_restore_singleton`),
# but for `Ponto Settings` that hook is nothing BUT cache invalidation, and
# losing it trades one contamination vector for another:
# `tests/sepa/test_ponto_client.py` plants `PontoTokenManager.TOKEN_CACHE_KEY` in
# SHARED redis with a 3600s TTL and never clears it, and `ponto_settings_cache`
# (300s) is read by `ponto_client`, `betaalverzoek_client` and
# `transaction_importer`. Measured: without this map both keys survive a restore
# that used to clear them.
#
# Named methods rather than `on_update` itself, because on the other singles that
# hook writes CSS into the public dir, syncs Select options across doctypes,
# registers payment gateways and calls the Mollie API. A doctype absent from this
# map gets no invalidation, which is the old failing path's behaviour, so adding
# an entry can only ever help.
CACHE_CLEARING_METHODS = {
    "Ponto Settings": ("clear_configuration_cache", "clear_token_cache"),
    # MollieConfigurationService caches the whole Single. Without this entry a
    # restore put the original rows back while the service went on serving the
    # values the test had written.
    "Mollie Settings": ("clear_configuration_cache",),
}


_TABLE_FIELDTYPES = ("Table", "Table MultiSelect")


def _child_filters(doctype_name: str, fieldname: str) -> Dict[str, str]:
    return {"parent": doctype_name, "parenttype": doctype_name, "parentfield": fieldname}


class _SingletonBackupBase:
    """
    Shared backup/restore machinery. Use `SingletonSnapshot` or `CommittingSingletonBackup`.

    Backup and restore singleton DocType values.

    Handles regular fields and Password fields separately to ensure
    encrypted values are properly preserved.

    `restore()` writes straight into `tabSingles` and `__Auth`; it does NOT go
    through `doc.save()`, so no `validate`/`before_save`/`on_update` hook runs.
    That is deliberate -- see `_restore_singleton` (#537). The cache invalidation
    those hooks used to give it is done explicitly instead, per
    `CACHE_CLEARING_METHODS`.

    Child tables ARE backed up and restored (#2091): the raw rows of every `Table` /
    `Table MultiSelect` field are captured, and `restore()` deletes whatever the test left
    and re-inserts the captured rows with their original names. They used to be skipped, so a
    test that replaced `Verenigingen Email Configuration.notification_types` left the
    replacement behind, and the restore's own commit made it permanent for the rest of the shard.
    """

    def __init__(self, *doctype_names: str):
        """
        Initialize backup for one or more singleton DocTypes.

        Args:
            *doctype_names: Names of singleton DocTypes to backup
        """
        self.doctype_names = doctype_names
        self._backups: Dict[str, Dict[str, Any]] = {}
        self._password_backups: Dict[str, Dict[str, str]] = {}
        self._empty_password_fields: Dict[str, List[str]] = {}
        self._child_backups: Dict[str, Dict[str, Any]] = {}

    def backup(self) -> None:
        """
        Capture current values of all configured singletons.

        Call this before modifying settings in tests.
        """
        for doctype_name in self.doctype_names:
            self._backup_singleton(doctype_name)

    def restore(self) -> None:
        """
        Restore all singletons to their backed-up values.

        Call this after tests complete (in tearDown/tearDownClass).
        """
        for doctype_name in self.doctype_names:
            self._restore_singleton(doctype_name)

    def _persist(self) -> None:
        """Hook: make the restore permanent. Nothing here; see `CommittingSingletonBackup`."""

    def _backup_singleton(self, doctype_name: str) -> None:
        """Backup a single singleton DocType."""
        # A reused object must not keep an earlier answer if this backup fails half way (#4679).
        self._empty_password_fields.pop(doctype_name, None)
        try:
            doc = frappe.get_single(doctype_name)
            meta = frappe.get_meta(doctype_name)

            # Backup regular fields
            field_values = {}
            password_fields = []

            for field in meta.fields:
                if field.fieldtype == "Password":
                    password_fields.append(field.fieldname)
                    # The `***` placeholder in `tabSingles`, which `if doc.<field>` reads (#4679).
                    field_values[field.fieldname] = getattr(doc, field.fieldname, None)
                elif field.fieldtype not in (
                    "Section Break",
                    "Column Break",
                    "Tab Break",
                    "HTML",
                    "Button",
                    # Child tables need special handling. `Table MultiSelect` is
                    # here because its value is a LIST of child documents too:
                    # `setattr` + `save()` coped with one, a `tabSingles` write
                    # would not. No app Single declares one today.
                    "Table",
                    "Table MultiSelect",
                ):
                    field_values[field.fieldname] = getattr(doc, field.fieldname, None)

            self._backups[doctype_name] = field_values
            # Backup password fields separately (they're encrypted)
            password_values = {}
            for fieldname in password_fields:
                try:
                    value = get_decrypted_password(
                        doctype_name, doctype_name, fieldname, raise_exception=False
                    )
                    if value:
                        password_values[fieldname] = value
                except Exception:
                    # Field might not have a value
                    pass

            self._password_backups[doctype_name] = password_values

            # Empty means NO `__Auth` row. `get_decrypted_password` also answers None for a value it
            # cannot decrypt, and restore() must not delete that one (#4679).
            stored = frappe.db.sql_list(
                "select fieldname from `__Auth` where doctype=%s and name=%s", (doctype_name, doctype_name)
            )
            self._empty_password_fields[doctype_name] = [f for f in password_fields if f not in stored]

            # Last, and on its own: a failure capturing a child table must not cost the
            # password backup above (the restore would then skip those fields).
            self._backup_child_tables(doctype_name, meta)

            get_harness_logger("singleton-backup").debug(
                "Backed up %s (%d fields, %d passwords)",
                doctype_name,
                len(field_values),
                len(password_values),
            )

        except Exception as e:
            get_harness_logger("singleton-backup").warning(
                "Failed to backup %s: %s", doctype_name, e
            )

    def _restore_singleton(self, doctype_name: str) -> None:
        """Restore a single singleton DocType."""
        if doctype_name not in self._backups:
            get_harness_logger("singleton-backup").warning(
                "No backup found for %s, skipping restore", doctype_name
            )
            return

        try:
            # Straight into `tabSingles`, NOT through doc.save(): a restore puts
            # back a state that was already persisted, so a controller's
            # validate() must not get a veto over it. It used to, and the state it
            # rejected was `Ponto Settings`' own factory default -- `sandbox_mode`
            # defaults to 1 with no `sandbox_client_id`, which
            # `validate_credentials_configured` throws on. Measured across all 12
            # shards of PR #525 (green): 34 swallowed restores, every one that
            # pair, leaving the test's credential in the Single for the rest of
            # the shard and on the site afterwards (#537).
            #
            # Skipping the lifecycle is wanted, not merely tolerable: `on_update`
            # on these singles writes CSS into the public dir, syncs Select
            # options across doctypes and registers payment gateways, and
            # `Mollie Settings.validate` calls the Mollie API. A teardown must do
            # none of that. The one thing worth keeping from `on_update` is the
            # cache invalidation, done explicitly below. Password fields are
            # restored below too -- they live in `__Auth`; only their `***`
            # placeholder is in `field_values`.
            #
            # `set_single_value` runs values through `sbool`, which converts
            # exactly "true"/"1"/"false"/"0" (case-insensitive) and leaves
            # everything else alone -- "yes"/"no" included. "1"/"0" round-trip
            # byte-identically (True -> literal 1 -> read back "1"), which is what
            # the eight sbool-ambiguous Single defaults declare, e.g.
            # `E-Boekhouden Settings.fiscal_year_start_month`. Only a literal
            # "true"/"false" in a text field would be lossy and nothing declares
            # one, so the framework's own Single-write API is worth more than
            # hand-rolling the insert to avoid that edge.
            field_values = self._backups[doctype_name]
            if field_values:
                frappe.db.set_single_value(doctype_name, dict(field_values))

            # Restore password fields
            password_values = self._password_backups.get(doctype_name, {})
            for fieldname, value in password_values.items():
                try:
                    set_encrypted_password(
                        doctype_name,
                        doctype_name,  # For singletons, name == doctype
                        value,
                        fieldname=fieldname,
                    )
                except Exception as e:
                    # Neither `e` nor `fieldname`. This logger writes to stderr, which
                    # in CI is a PUBLIC job log, and both are derived from the password
                    # map: `e` comes out of `set_encrypted_password(..., value, ...)`,
                    # and CodeQL flags the loop key itself as sensitive
                    # (py/clear-text-logging-sensitive-data, high -- it was raised
                    # against both in turn). Conservative on the analyser's side rather
                    # than arguing that a field name is not a secret: the doctype and
                    # the failure class are what a reader acts on, and a Single has few
                    # password fields.
                    #
                    # The alert only exists because this stopped being a bare
                    # `frappe.logger()`, which CodeQL does not recognise as a sink. The
                    # exposure was always here; nothing was watching.
                    get_harness_logger("singleton-backup").warning(
                        "Failed to restore a password field on %s: %s",
                        doctype_name,
                        type(e).__name__,
                    )

            for fieldname in self._empty_password_fields.get(doctype_name, []):
                remove_encrypted_password(doctype_name, doctype_name, fieldname)

            # Before the child tables: if their restore raises, no test secret may stay behind (#4679).
            self._persist()

            self._restore_child_tables(doctype_name)
            self._persist()

            self._clear_derived_caches(doctype_name)

            get_harness_logger("singleton-backup").debug(
                "Restored %s (%d fields, %d passwords)",
                doctype_name,
                len(field_values),
                len(password_values),
            )

        except Exception as e:
            # get_harness_logger, NOT frappe.logger(): a failed restore leaves a
            # single carrying whatever this test set, for every test that follows
            # it in the shard. That is a contamination vector, and through
            # frappe.logger() it announced itself only in logs/frappe.log, which
            # CI does not surface (#433).
            get_harness_logger("singleton-backup").error(
                "Failed to restore %s: %s", doctype_name, e
            )


    def _backup_child_tables(self, doctype_name: str, meta) -> None:
        try:
            self._child_backups[doctype_name] = {
                f.fieldname: (f.options, self._child_rows(doctype_name, f.fieldname, f.options))
                for f in meta.fields
                if f.fieldtype in _TABLE_FIELDTYPES
            }
        except Exception as e:
            get_harness_logger("singleton-backup").warning(
                "Failed to back up child tables of %s: %s", doctype_name, e
            )

    @staticmethod
    def _child_rows(doctype_name: str, fieldname: str, child_doctype: str) -> List[Dict[str, Any]]:
        return frappe.get_all(
            child_doctype,
            filters=_child_filters(doctype_name, fieldname),
            fields=["*"],
            order_by="idx asc",
            limit_page_length=0,
        )

    def _restore_child_tables(self, doctype_name: str) -> None:
        """Replace each child table with the rows captured by `backup()`, names included.

        Raw delete + `db_insert`, like the scalar restore, so no controller hook runs. The
        document cache is dropped because the rows changed underneath it.

        The re-insert runs under `suspend_insert_capture()`: inside an `EnhancedTestCase` body the
        captured-insert drain would otherwise claim the restored rows as "created by this test" and
        delete them at teardown, leaving the table EMPTY (measured: 88 rows -> 0 after one test).
        """
        for fieldname, (child_doctype, rows) in self._child_backups.get(doctype_name, {}).items():
            frappe.db.delete(child_doctype, _child_filters(doctype_name, fieldname))
            # Also by NAME: a captured row that a test moved to another parentfield/parent is not
            # matched by the filter above, and re-inserting its name would raise IntegrityError
            # after the delete, leaving the table half restored.
            if rows:
                frappe.db.delete(child_doctype, {"name": ("in", [r["name"] for r in rows])})
            with suspend_insert_capture():
                for row in rows:
                    frappe.get_doc({**row, "doctype": child_doctype}).db_insert()
        frappe.clear_document_cache(doctype_name, doctype_name)

    @staticmethod
    def _clear_derived_caches(doctype_name: str) -> None:
        """Drop app-level caches keyed off this Single. See CACHE_CLEARING_METHODS."""
        methods = CACHE_CLEARING_METHODS.get(doctype_name)
        if not methods:
            return
        doc = frappe.get_single(doctype_name)
        for method in methods:
            getattr(doc, method)()


class CommittingSingletonBackup(_SingletonBackupBase):
    """Backup/restore whose `restore()` ENDS IN `frappe.db.commit()`.

    Use it only where something really commits inside the backup..restore window, so an
    uncommitted restore would be undone by (or interleaved with) that commit: a test or
    `setUpClass` that saves credentials and commits, production code under test that commits
    (`configuration_service`, `oauth2_service`, `webhook`, `request_to_join`,
    `sync_category_options_to_doctypes`, the notification patch), or a class-level window that
    spans the harness drain (`_drain_captured_inserts` commits at every test teardown).

    The cost: the commit also makes permanent anything else left uncommitted, and any
    incomplete restore for the rest of the shard (#2029, #2091). Where nothing commits, use
    `SingletonSnapshot`, which reddens the causing test instead.

    WARNING: call `backup()` on COMMITTED state. After blanking a stored password uncommitted, `backup()`
    records the field as empty; a rollback brings the real password back, and `restore()` then deletes
    it and commits. The same holds for any other field: what is restored is what `backup()` saw.
    """

    def _persist(self) -> None:
        frappe.db.commit()


# While any `SingletonSnapshot` window is open, `Database.commit` of the live connection is
# wrapped ONCE and every open window is told. Wrapping the instance rather than adding a
# `frappe.db.before_commit` hook: `Database.rollback` calls `before_commit.reset()`, so a hook
# armed before a rollback is dropped and a later commit (that persists state the test re-created)
# goes unseen -- measured for `own_notification_keys` in the #2160 census. An instance attribute
# survives rollbacks. Not seen: DDL implicit commits, `frappe.db.sql("commit")`, other connections.
#
# Known limits (#2160 review). (1) If `frappe.local.db` is REPLACED after a window opened (a second
# `frappe.connect()`), the new connection is not wrapped: a false negative only, never a false alarm.
# (2) A window whose `backup()` is never followed by `restore()` stays in `_ACTIVE_WINDOWS` and keeps the
# wrapper installed for the rest of the process. It never raises (nobody calls its `restore()`), and
# `_open_window` re-checks the connection itself, so later windows still work. Not reset from a shared
# teardown on purpose: a per-module/per-class reset would hide the leak instead of the helper's callers
# closing their windows (see `test_ponto_doctype_coverage_extra._mapped_bank_account`).
_ACTIVE_WINDOWS: List["SingletonSnapshot"] = []
_PATCHED_DB: List[Any] = []


def _count_commit_in_open_windows() -> None:
    stack = "".join(traceback.format_stack(limit=10)[:-2])
    for window in _ACTIVE_WINDOWS:
        window.commits += 1
        if window._first_commit_stack is None:
            window._first_commit_stack = stack


def _open_window(window: "SingletonSnapshot") -> None:
    db = frappe.local.db
    if "commit" not in db.__dict__:

        def commit_and_count(*args, **kwargs):
            _count_commit_in_open_windows()
            # Resolved at CALL time through the class, not captured when the window opened: a
            # `Database.commit` stub installed after the wrapper must still be honoured (a captured
            # bound method bypassed it and made a real commit).
            return type(db).commit(db, *args, **kwargs)

        db.commit = commit_and_count
        _PATCHED_DB[:] = [db]
    _ACTIVE_WINDOWS.append(window)


def _close_window(window: "SingletonSnapshot") -> None:
    if window in _ACTIVE_WINDOWS:
        _ACTIVE_WINDOWS.remove(window)
    if not _ACTIVE_WINDOWS and _PATCHED_DB:
        _PATCHED_DB.pop().__dict__.pop("commit", None)


class SingletonSnapshot(_SingletonBackupBase):
    """Non-committing backup/restore. A commit inside the window FAILS the test (#2160).

    Frappe's per-test rollback already undoes UNCOMMITTED Single edits, so the restore only
    has real work to do when something commits in the window -- and then a committing restore
    would hide the leak. Instead `restore()` writes the original values back uncommitted and, if
    any `frappe.db.commit()` ran between `backup()` and `restore()`, raises `AssertionError`
    naming the first committing call site. Move that window to `CommittingSingletonBackup`
    only if the commit is genuinely needed.

    Detection is on `Database.commit` calls (see `_open_window`), which also catches a commit
    after a rollback. The restored values are still written first, so the failure does not itself
    leave the Single dirty.
    """

    def __init__(self, *doctype_names: str):
        super().__init__(*doctype_names)
        self.commits = 0
        self._first_commit_stack: Optional[str] = None

    def backup(self) -> None:
        super().backup()
        self.commits = 0
        self._first_commit_stack = None
        _open_window(self)

    def restore(self) -> None:
        _close_window(self)
        super().restore()
        if self.commits:
            raise AssertionError(
                f"frappe.db.commit() ran {self.commits} time(s) while SingletonSnapshot"
                f"{self.doctype_names!r} was open. The values were restored but NOT committed; "
                "use CommittingSingletonBackup if this commit is genuine (#2160). "
                f"First commit from:\n{self._first_commit_stack}"
            )


def _backup_context(backup_class):
    @contextmanager
    def context(*doctype_names: str):
        backup = backup_class(*doctype_names)
        backup.backup()
        try:
            yield backup
        except BaseException:
            # Restore, but never let a failing restore (e.g. the commit-in-window AssertionError)
            # replace the exception the body raised: that one is the real failure.
            try:
                backup.restore()
            except Exception as restore_error:
                get_harness_logger("singleton-backup").warning(
                    "restore after a failing block also failed: %s", type(restore_error).__name__
                )
            raise
        else:
            backup.restore()

    return context


def _backup_decorator(context):
    def decorator_factory(*doctype_names: str):
        def decorator(func):
            @functools.wraps(func)
            def wrapper(*args, **kwargs):
                with context(*doctype_names):
                    return func(*args, **kwargs)

            return wrapper

        return decorator

    return decorator_factory


singleton_snapshot = _backup_context(SingletonSnapshot)
singleton_snapshot.__doc__ = """Context manager: `with singleton_snapshot("Ponto Settings"):`. Non-committing;
a commit inside the block raises `AssertionError` on exit (see `SingletonSnapshot`)."""

committing_singleton_backup = _backup_context(CommittingSingletonBackup)
committing_singleton_backup.__doc__ = """Context manager whose exit COMMITS the restore (see
`CommittingSingletonBackup` for when that is justified)."""

snapshot_singleton = _backup_decorator(singleton_snapshot)
snapshot_singleton.__doc__ = """Decorator: `@snapshot_singleton("Ponto Settings")` around a test body.
Non-committing; fails the test if a commit lands inside it."""

committing_backup_singleton = _backup_decorator(committing_singleton_backup)
committing_backup_singleton.__doc__ = """Decorator form of `committing_singleton_backup`."""


class _BackupMixinBase:
    """Backs up `protected_singletons` in setUp() and restores them in tearDown()."""

    protected_singletons: List[str] = []
    _backup_class = SingletonSnapshot

    def setUp(self):
        """Back up singletons before each test."""
        super().setUp()
        if self.protected_singletons:
            self._singleton_backup = self._backup_class(*self.protected_singletons)
            self._singleton_backup.backup()

    def tearDown(self):
        """Restore singletons after each test."""
        try:
            if hasattr(self, "_singleton_backup"):
                self._singleton_backup.restore()
        finally:
            # A raising restore (commit in the window) must not skip the harness drain/rollback.
            super().tearDown()


class SingletonSnapshotMixin(_BackupMixinBase):
    """Per-test non-committing snapshot of `protected_singletons` (see `SingletonSnapshot`).

        class TestMyFeature(SingletonSnapshotMixin, FrappeTestCase):
            protected_singletons = ["Ponto Settings", "Verenigingen Settings"]
    """


class CommittingSingletonBackupMixin(_BackupMixinBase):
    """Per-test COMMITTING backup of `protected_singletons` (see `CommittingSingletonBackup`)."""

    _backup_class = CommittingSingletonBackup


class FlagBackupMixin:
    """
    Mixin class for test cases that need frappe.flags backup/restore.

    Usage:
        class TestMyFeature(FlagBackupMixin, FrappeTestCase):
            # Specify which flags to manage
            protected_flags = ["suppress_notifications", "suppress_all_notifications", "in_import"]

            def test_something(self):
                frappe.flags.suppress_notifications = True
                # Flag will be automatically restored after test
                pass

    The mixin automatically:
    - Backs up flag values in setUp()
    - Restores them in tearDown()
    """

    # Override in subclass to specify which flags to protect
    protected_flags: List[str] = []

    def setUp(self):
        """Back up flags before each test."""
        super().setUp()
        self._flag_backup = {}
        for flag_name in self.protected_flags:
            self._flag_backup[flag_name] = getattr(frappe.flags, flag_name, None)

    def tearDown(self):
        """Restore flags after each test."""
        for flag_name, original_value in self._flag_backup.items():
            if original_value is None:
                # Remove the flag if it wasn't set before
                if hasattr(frappe.flags, flag_name):
                    delattr(frappe.flags, flag_name)
            else:
                setattr(frappe.flags, flag_name, original_value)
        super().tearDown()


@contextmanager
def flag_backup(*flag_names: str):
    """
    Context manager for backing up and restoring frappe.flags.

    Usage:
        with flag_backup("suppress_notifications", "in_import"):
            frappe.flags.suppress_notifications = True
            # ... test code ...
        # Flags automatically restored

    Args:
        *flag_names: Names of flags to backup
    """
    backup = {}
    for flag_name in flag_names:
        backup[flag_name] = getattr(frappe.flags, flag_name, None)

    try:
        yield
    finally:
        for flag_name, original_value in backup.items():
            if original_value is None:
                if hasattr(frappe.flags, flag_name):
                    delattr(frappe.flags, flag_name)
            else:
                setattr(frappe.flags, flag_name, original_value)
