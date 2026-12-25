"""The password policy is applied by `after_migrate` as well as at install, raises a weaker
minimum score only, and never touches the periodic-reset setting."""

import frappe
from frappe.core.doctype.system_settings.system_settings import clear_system_settings_cache
from frappe.tests.utils import FrappeTestCase

from verenigingen.setup.security_setup import setup_password_policy
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.tests.fixtures.driver_lock_fault import db_fault_below
from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackup

FIELDS = ("enable_password_policy", "minimum_password_score", "force_user_to_reset_password")


class TestPasswordPolicyOnMigrate(FrappeTestCase):
    def setUp(self):
        super().setUp()
        backup = CommittingSingletonBackup("System Settings")
        backup.backup()
        # LIFO: the restore runs first, then the cache is cleared so no stale copy outlives it.
        self.addCleanup(clear_system_settings_cache)
        self.addCleanup(backup.restore)
        # The settings this test relies on are written here, not borrowed from the site.
        self._set(language="en", time_zone="Europe/Amsterdam", session_expiry="06:00")

    def _set(self, **values):
        frappe.db.set_single_value("System Settings", values)
        clear_system_settings_cache()

    def _read(self):
        return {f: frappe.db.get_single_value("System Settings", f) for f in FIELDS}

    def test_after_migrate_hook_runs_the_password_policy(self):
        self.assertIn(
            "verenigingen.setup.security_setup.setup_password_policy", frappe.get_hooks("after_migrate")
        )

    def test_weaker_score_is_raised_and_reset_setting_is_untouched(self):
        self._set(enable_password_policy=1, minimum_password_score="2", force_user_to_reset_password=0)

        self.assertTrue(setup_password_policy())

        state = self._read()
        self.assertEqual(int(state["minimum_password_score"]), 3)
        self.assertEqual(int(state["enable_password_policy"]), 1)
        self.assertEqual(int(state["force_user_to_reset_password"]), 0)

    def test_administrator_chosen_reset_interval_is_kept(self):
        self._set(enable_password_policy=1, minimum_password_score="2", force_user_to_reset_password=30)

        setup_password_policy()

        state = self._read()
        self.assertEqual(int(state["minimum_password_score"]), 3)
        self.assertEqual(int(state["force_user_to_reset_password"]), 30)

    def test_stricter_score_is_not_lowered(self):
        self._set(enable_password_policy=1, minimum_password_score="4", force_user_to_reset_password=0)

        self.assertTrue(setup_password_policy())

        state = self._read()
        self.assertEqual(int(state["minimum_password_score"]), 4)
        self.assertEqual(int(state["force_user_to_reset_password"]), 0)

    def test_policy_switched_off_by_an_administrator_stays_off(self):
        # Frappe blanks the score itself on a save with the policy off, so the end state alone
        # cannot tell "left alone" from "saved". An old `modified` stamp can: a save moves it.
        stamp = "2000-01-01 00:00:00"
        self._set(enable_password_policy=0, minimum_password_score="", force_user_to_reset_password=0)
        frappe.db.set_single_value("System Settings", "modified", stamp, update_modified=False)
        clear_system_settings_cache()

        self.assertTrue(setup_password_policy())

        state = self._read()
        self.assertEqual(int(state["enable_password_policy"]), 0)
        self.assertFalse(state["minimum_password_score"])
        self.assertEqual(str(frappe.db.get_single_value("System Settings", "modified")), stamp)

    def test_skip_before_language_is_set_then_next_run_applies(self):
        self._set(
            language="", enable_password_policy=1, minimum_password_score="2", force_user_to_reset_password=0
        )

        self.assertFalse(setup_password_policy())
        self.assertEqual(int(self._read()["minimum_password_score"]), 2)

        self._set(language="en")
        self.assertTrue(setup_password_policy())
        self.assertEqual(int(self._read()["minimum_password_score"]), 3)

    def test_failed_save_does_not_raise_and_is_logged(self):
        # A value System Settings itself refuses on save (real validate, not a stub).
        self._set(
            enable_password_policy=1,
            minimum_password_score="2",
            force_user_to_reset_password=0,
            session_expiry="not-a-time",
        )
        before = frappe.db.count("Error Log", {"method": "Password Policy Setup Failed"})

        self.assertFalse(setup_password_policy())

        self.assertEqual(int(self._read()["minimum_password_score"]), 2)
        self.assertEqual(frappe.db.count("Error Log", {"method": "Password Policy Setup Failed"}), before + 1)

    def test_lock_errors_are_not_swallowed(self):
        for code in (1213, 1205):
            with self.subTest(code=code):
                self._set(enable_password_policy=1, minimum_password_score="2", force_user_to_reset_password=0)
                with db_fault_below({"setup_password_policy"}, code=code) as fired:
                    with self.assertRaises(NON_RESUMABLE_DB_ERRORS):
                        setup_password_policy()
                self.assertTrue(fired, "the injected lock error never fired")
