"""`CommittingSingletonBackup.restore()` (formerly `SingletonBackup`) must put a Single back even when its controller
would reject that state on save (#537).

Measured on PR #525 (43/43 green, so this is `develop`, not a regression): across
all twelve shard logs there are **34** `Failed to restore` lines and every one of
them is `Failed to restore Ponto Settings: Sandbox Client ID is required when
Sandbox Mode is enabled`. No other doctype appears, and there are no
`Failed to backup` or `No backup found` lines at all. The restore went through
`doc.save()`, which gave `validate()` a veto over putting back a state that had
**already been persisted**.

The state it cannot put back is `Ponto Settings`' own factory default:
`sandbox_mode` carries `"default": "1"` and `sandbox_client_id` carries none, so
on a fresh site the very first `backup()` captures a state `doc.save()` rejects.
Nothing a test did wrong is required.

The consequence is not noise. `tests/sepa/test_ponto_client._setup_test_settings`
commits `sandbox_client_id = "test_client_id"`; the restore is swallowed; the
literal stays in the Single. Both `test_site_3` and the live site were measured
carrying exactly that value, and outside test mode
`PontoSettings.validate_no_test_credentials` then throws on it -- so the leaked
state also makes the Single unsavable through the UI.

These tests drive a real `FrappeTestCase` through `unittest`, the way
`test_harness_settings_restoration._run_case` does, because the property that
matters is class-scoped: the Single is back to its pre-class value once
`tearDownClass` has returned. A test that called `restore()` directly would also
pass against a version whose `frappe.db.commit()` was missing, and that commit is
load-bearing -- `FrappeTestCase` registers `_rollback_db` as a class cleanup.

These tests mutate a Single and commit; `setUp` snapshots its entire `tabSingles`
row set plus the Password field from `__Auth`, and `addCleanup` writes both back
and commits. Whole row set rather than the fields written, for the reason given
there.
"""

import sys
import unittest
from unittest import mock

import frappe
from cryptography.fernet import Fernet
from frappe.database.database import Database
from frappe.tests.utils import FrappeTestCase
from frappe.utils.password import encrypt, get_decrypted_password, set_encrypted_password

from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackup, singleton_snapshot

DT = "Ponto Settings"
LEAKED_ID = "test_client_id"
LEAKED_SECRET = "leaked-secret-537"
PASSWORD_FIELD = "sandbox_client_secret"


def _raw(field):
    """Read straight out of `tabSingles`.

    `frappe.db.get_single_value` memoises on `frappe.local`, so it can report the
    pre-restore value; the row is the only ground truth here.
    """
    row = frappe.db.sql("select value from tabSingles where doctype=%s and field=%s", (DT, field))
    return row[0][0] if row else None


def _auth_ciphertext_4679():
    """The stored `__Auth` value as is: `get_decrypted_password` cannot tell "no row" from "unreadable".

    Assert on `is None` / `==` through `assertTrue`: a failure message must not print stored ciphertext.
    """
    row = frappe.db.sql(
        "select password from `__Auth` where doctype=%s and name=%s and fieldname=%s",
        (DT, DT, PASSWORD_FIELD),
    )
    return row[0][0] if row else None


class TestSingletonBackupRestoresAStateSaveWouldReject(unittest.TestCase):
    def setUp(self):
        # The WHOLE row set, not the fields this test means to touch. Two reasons,
        # both measured. A Single with zero rows in `tabSingles` gets its declared
        # defaults applied (`Document.load_from_db` only calls `new_doc` when
        # `not single_doc`); write even one row and every other field reads as
        # None instead. So planting two rows on a fresh CI site would flip the
        # doctype to partial-row semantics, the nested `backup()` would capture
        # None for the other ~35 fields, and `restore()` would materialise them --
        # leaving e.g. `require_webhook_signature` at 0 against its declared
        # default of 1 for the rest of the shard. Restoring only the two fields
        # this test writes cannot undo that. Taking the whole row set also puts
        # back the Password field's star placeholder, whose LENGTH the nested
        # class's save() rewrites.
        self._rows = frappe.db.sql("select field, value from tabSingles where doctype=%s", DT)
        self._snapshot_secret = get_decrypted_password(DT, DT, PASSWORD_FIELD, raise_exception=False)
        self.addCleanup(self._restore_site_state)

    def _restore_site_state(self):
        frappe.db.sql("delete from tabSingles where doctype=%s", DT)
        for field, value in self._rows:
            frappe.db.sql(
                "insert into tabSingles (doctype, field, value) values (%s, %s, %s)",
                (DT, field, value),
            )
        if self._snapshot_secret:
            set_encrypted_password(DT, DT, self._snapshot_secret, fieldname=PASSWORD_FIELD)
        else:
            frappe.db.sql(
                "delete from `__Auth` where doctype=%s and name=%s and fieldname=%s",
                (DT, DT, PASSWORD_FIELD),
            )
        frappe.clear_document_cache(DT, DT)
        frappe.db.commit()

    def _set_state(self, client_id, secret=None):
        """Establish the pre-class state, committed, without going through save().

        `set_single_value` is used deliberately: the whole point of the failing
        case is that `doc.save()` cannot produce it.
        """
        frappe.db.set_single_value(DT, {"sandbox_mode": 1, "sandbox_client_id": client_id})
        if secret is not None:
            set_encrypted_password(DT, DT, secret, fieldname=PASSWORD_FIELD)
        frappe.clear_document_cache(DT, DT)
        frappe.db.commit()

    def _run_a_class_that_leaks(self, also_set_secret=False, plant_caches=None):
        """Run a real class shaped like the eight modules that hit this.

        backup() in setUpClass, a committed mutation in the body, restore() in
        tearDownClass -- and the mutation is the verbatim one from
        `test_ponto_client._setup_test_settings`.
        """
        seen = {}

        class _Case(FrappeTestCase):
            @classmethod
            def setUpClass(cls):
                super().setUpClass()
                cls._singleton_backup = CommittingSingletonBackup(DT)
                cls._singleton_backup.backup()

            @classmethod
            def tearDownClass(cls):
                cls._singleton_backup.restore()
                super().tearDownClass()

            def test_body(inner):
                settings = frappe.get_single(DT)
                settings.sandbox_mode = 1
                settings.sandbox_client_id = LEAKED_ID
                if also_set_secret:
                    settings.sandbox_client_secret = LEAKED_SECRET
                settings.save()
                frappe.db.commit()
                seen["during"] = _raw("sandbox_client_id")
                # AFTER the last save, because that save fires on_update and
                # clears these itself -- planting them earlier made the cache
                # assertions pass with the invalidation deleted. This is also the
                # real shape: test_ponto_client plants the token key once and
                # never saves again.
                if plant_caches:
                    plant_caches()

        result = unittest.TestResult()
        unittest.TestLoader().loadTestsFromTestCase(_Case).run(result)
        self.assertEqual(result.errors, [], f"the nested class errored: {result.errors}")
        self.assertEqual(result.failures, [], f"the nested class failed: {result.failures}")
        frappe.clear_document_cache(DT, DT)
        return seen

    def test_the_precondition_is_a_state_that_save_rejects(self):
        """Guards the guard: without this the failing test could go vacuous.

        If `validate_credentials_configured` were relaxed, the state below would
        become savable and the test underneath would pass against the unfixed
        restore. This is also the state a fresh site starts in --
        `sandbox_mode` defaults to 1 and `sandbox_client_id` to nothing.

        Matched on the message, not just the exception class: a `validate()` that
        started throwing for some unrelated reason would keep this green while the
        premise it guards had silently changed. No rollback afterwards -- a
        `validate()` throw on a Single writes nothing, and a bare
        `frappe.db.rollback()` from a plain `unittest.TestCase` body would discard
        whatever uncommitted work the process is carrying (#433).
        """
        self._set_state(None)

        doc = frappe.get_single(DT)
        with self.assertRaisesRegex(frappe.ValidationError, "Sandbox Client ID"):
            doc.save()

    def test_a_state_save_rejects_is_restored_anyway(self):
        """The defect. `sandbox_client_id` was empty and must be empty again."""
        self._set_state(None)

        seen = self._run_a_class_that_leaks()

        self.assertEqual(
            seen["during"],
            LEAKED_ID,
            "the nested class never actually changed the single, so this proves nothing",
        )
        self.assertIn(
            _raw("sandbox_client_id"),
            (None, ""),
            "CommittingSingletonBackup left the test's credential in Ponto Settings: restore() "
            "went through doc.save(), whose validate() rejects the state that was "
            "captured -- see #537",
        )

    def test_a_state_save_accepts_is_restored(self):
        """The control. Distinguishes 'restore works' from 'restore is quiet'."""
        self._set_state("pristine-client-id")

        seen = self._run_a_class_that_leaks()

        self.assertEqual(seen["during"], LEAKED_ID)
        self.assertEqual(_raw("sandbox_client_id"), "pristine-client-id")

    def test_the_password_field_is_restored_too(self):
        """A Password field lives in `__Auth`, not in `tabSingles`.

        `tabSingles` holds only a `***` placeholder for one, so the row proves
        nothing and only the decrypted value discriminates. Two ways to fail
        this: a bypass that writes captured values to `tabSingles` and forgets
        `set_encrypted_password`, or -- the current defect -- an exception on the
        field pass that aborts before the password pass is reached. Hence the
        unsavable state here as well.
        """
        self._set_state(None, secret="pristine-secret-537")

        self._run_a_class_that_leaks(also_set_secret=True)

        self.assertEqual(
            get_decrypted_password(DT, DT, PASSWORD_FIELD, raise_exception=False),
            "pristine-secret-537",
            "the Password field was not restored from __Auth",
        )

    def _clear_secret_4679(self):
        """No `__Auth` row and no placeholder, committed: the field as a fresh site has it."""
        frappe.db.delete("__Auth", {"doctype": DT, "name": DT, "fieldname": PASSWORD_FIELD})
        frappe.db.set_single_value(DT, PASSWORD_FIELD, None)
        self._set_state(None)

    def test_a_password_field_that_was_empty_is_empty_again(self):
        """#4679: the restore only ever SET passwords, so a field empty at backup kept the test's value.

        The placeholder counts too: `if settings.sandbox_client_secret` reads the `***` in `tabSingles`,
        so leaving it would report a credential that is no longer there.
        """
        self._clear_secret_4679()

        self._run_a_class_that_leaks(also_set_secret=True)

        self.assertTrue(_auth_ciphertext_4679() is None, "the test's credential is still in __Auth (#4679)")
        self.assertFalse(_raw(PASSWORD_FIELD), "the placeholder still says a credential is stored")

    def test_the_snapshot_clears_it_too_when_something_commits(self):
        """`SingletonSnapshot` shares the restore; a commit in its window persists the leak."""
        self._clear_secret_4679()

        with self.assertRaisesRegex(AssertionError, "while SingletonSnapshot"):
            with singleton_snapshot(DT):
                self._set_state(LEAKED_ID, secret=LEAKED_SECRET)
                self.assertTrue(_auth_ciphertext_4679(), "staging: the window never set the secret")

        self.assertTrue(_auth_ciphertext_4679() is None, "the test's credential is still in __Auth (#4679)")

    def test_the_restore_does_not_import_the_test_factory(self):
        """Importing `enhanced_test_factory` runs ERPNext's `BootStrapTestData()`, which COMMITS.

        `restore()` used to import it between the scalars and the passwords, after `SingletonSnapshot` had
        closed its window: the first restore of a process committed a half-restored Single, and the class
        rollback then undid the rest (measured: `test_ponto_mtls_key_storage` left three secrets behind).
        """
        self._clear_secret_4679()
        backup = CommittingSingletonBackup(DT)
        backup.backup()
        set_encrypted_password(DT, DT, LEAKED_SECRET, fieldname=PASSWORD_FIELD)

        factory = "verenigingen.tests.fixtures.enhanced_test_factory"
        loaded = sys.modules.get(factory)
        sys.modules[factory] = None  # an import of it now raises ImportError
        try:
            backup.restore()
        finally:
            if loaded is None:
                del sys.modules[factory]
            else:
                sys.modules[factory] = loaded

        self.assertTrue(_auth_ciphertext_4679() is None, "restore() imported the factory and stopped half way")

    def test_a_failed_second_backup_does_not_reuse_the_first_ones_empty_fields(self):
        """One object, two backups: a stale "was empty" entry made restore() delete a stored password."""
        self._clear_secret_4679()
        backup = CommittingSingletonBackup(DT)
        backup.backup()
        self._set_state(None, secret="stored-later-4679")

        real_sql_list = Database.sql_list
        failed = []

        def fail_on_auth(db, query, *args, **kwargs):
            if "__Auth" in str(query):
                failed.append(1)
                raise RuntimeError("planted")
            return real_sql_list(db, query, *args, **kwargs)

        with mock.patch.object(Database, "sql_list", fail_on_auth):
            backup.backup()
        self.assertTrue(failed, "staging: the second backup never reached the __Auth query")

        backup.restore()

        self.assertTrue(_auth_ciphertext_4679() is not None, "restore() deleted a password that was stored")

    def test_a_failing_child_table_restore_does_not_keep_the_secret(self):
        """The rollback stands in for the class cleanup: the cleared secret must already be committed."""
        self._clear_secret_4679()
        backup = CommittingSingletonBackup(DT)
        backup.backup()
        self._set_state(None, secret=LEAKED_SECRET)

        with mock.patch.object(
            CommittingSingletonBackup, "_restore_child_tables", side_effect=RuntimeError("planted")
        ) as child_restore:
            backup.restore()
        child_restore.assert_called_once()
        frappe.db.rollback()

        self.assertTrue(_auth_ciphertext_4679() is None, "the test's credential is still in __Auth")

    def test_a_password_that_cannot_be_decrypted_is_not_deleted(self):
        """Control for #4679: unreadable is not empty.

        `get_decrypted_password(raise_exception=False)` answers None for both, so clearing every field it
        reported as None would destroy a credential whose key is merely missing from this site's config.
        """
        self._clear_secret_4679()
        foreign = encrypt("unreadable-4679", encryption_key=Fernet.generate_key().decode())
        frappe.db.sql(
            "insert into `__Auth` (doctype, name, fieldname, password, encrypted) values (%s, %s, %s, %s, 1)",
            (DT, DT, PASSWORD_FIELD, foreign),
        )
        # With an empty placeholder the nested save() would delete the row itself.
        frappe.db.set_single_value(DT, PASSWORD_FIELD, "*****")
        self._set_state(None)
        self.assertIsNone(
            get_decrypted_password(DT, DT, PASSWORD_FIELD, raise_exception=False),
            "staging: the planted value must be unreadable",
        )

        self._run_a_class_that_leaks()

        self.assertTrue(_auth_ciphertext_4679() == foreign, "restore() deleted or changed an unreadable password")

    def test_the_caches_keyed_off_the_single_are_dropped(self):
        """Restoring the row is not enough while a stale cache still answers.

        `PontoSettings.on_update` is nothing but these two cache drops, and going
        round `doc.save()` skipped it. `test_ponto_client` plants the token key in
        SHARED redis with a 3600s TTL and never clears it, so losing this would
        trade one contamination vector for another (#537 review).
        """
        from verenigingen.verenigingen_payments.ponto.services.configuration_service import (
            PontoConfigurationService,
        )
        from verenigingen.verenigingen_payments.ponto.utils.token_manager import PontoTokenManager

        self._set_state("pristine-client-id")
        cache = frappe.cache()

        def plant():
            cache.set_value(PontoConfigurationService.CACHE_KEY, {"probe": 1})
            cache.set_value(PontoTokenManager.TOKEN_CACHE_KEY, "PROBE-TOKEN")

        self._run_a_class_that_leaks(plant_caches=plant)
        self.addCleanup(PontoTokenManager.clear_cache)
        self.addCleanup(PontoConfigurationService.clear_cache)

        self.assertIsNone(
            cache.get_value(PontoConfigurationService.CACHE_KEY),
            "the config cache still holds a value the restored row disagrees with",
        )
        self.assertIsNone(
            cache.get_value(PontoTokenManager.TOKEN_CACHE_KEY),
            "the OAuth token cache outlived the class that planted it",
        )


class TestMollieSettingsCacheIsDroppedOnRestore(FrappeTestCase):
    """`Mollie Settings` needs the same cache drop `Ponto Settings` gets.

    `MollieConfigurationService` caches the whole Single in
    `frappe.cache()["mollie_settings_cache"]` for 300s. `MollieSettings.on_update`
    drops it, but `_restore_singleton` goes round `doc.save()` on purpose (#537),
    so nothing fired and a restore put the original rows back while the service
    went on serving whatever the test had written -- including the GL account
    fields the #540 guard reads.
    """

    def test_the_configuration_cache_does_not_survive_the_restore(self):
        from verenigingen.verenigingen_payments.services.mollie_configuration_service import (
            MollieConfigurationService,
        )

        # TWO originals on purpose, read through the two different paths, because
        # conflating them is what made this test fail on CI while passing here:
        # `db.get_value` returns None when the field has no `tabSingles` row at all
        # (a fresh site), while `frappe.get_single()` reports `''` for the same
        # absence -- so `assertEqual(None, '')` on shard 7. The assertion below
        # compares service-read to service-read; the cleanup restores what the DB
        # actually held.
        db_original = frappe.db.get_value("Mollie Settings", "Mollie Settings", "mollie_bank_account")
        self.addCleanup(MollieConfigurationService.clear_cache)
        self.addCleanup(
            frappe.db.set_value, "Mollie Settings", "Mollie Settings", "mollie_bank_account", db_original
        )
        MollieConfigurationService.clear_cache()
        service_original = MollieConfigurationService.get_settings()["mollie_bank_account"]

        backup = CommittingSingletonBackup("Mollie Settings")
        backup.backup()
        frappe.db.set_value(
            "Mollie Settings", "Mollie Settings", "mollie_bank_account", "SENTINEL-NOT-AN-ACCOUNT"
        )
        MollieConfigurationService.clear_cache()

        # Warm the cache with the test's value, so there is something stale to drop.
        self.assertEqual(
            MollieConfigurationService.get_settings()["mollie_bank_account"],
            "SENTINEL-NOT-AN-ACCOUNT",
            "staging: the service must be caching the test's value before the restore",
        )
        self.assertIsNotNone(frappe.cache().get_value(MollieConfigurationService.CACHE_KEY))

        backup.restore()

        self.assertIsNone(
            frappe.cache().get_value(MollieConfigurationService.CACHE_KEY),
            "the restore put the row back but left the service caching the test's value",
        )
        self.assertEqual(
            MollieConfigurationService.get_settings()["mollie_bank_account"],
            service_original,
            "the service must serve the restored value, not the sentinel",
        )
