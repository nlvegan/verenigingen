"""Both scheduled batch jobs read `batch_creation_days` the same way (#4689).

`create_monthly_dues_collection_batch` (gate: `get_batch_timing_config`) and
`daily_batch_optimization` (gate: `is_batch_creation_day`) each parsed the setting
themselves. A blank value meant the 19th and 20th to the first and the 1st to the
second, and a value with no usable day ("abc") still fired the second on the 1st.

Only the settings READ is replaced here (an unsaved copy of the real Single with the
field under test changed); the parsing and both gates are real. Nothing is written to
the Single, so there is nothing to restore.
"""

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from freezegun import freeze_time

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.api import dd_batch_scheduler as sched
from verenigingen.verenigingen_payments.doctype.direct_debit_batch import sepa_processor
from verenigingen.verenigingen_payments.utils import sepa_config_manager

# July 2027 has 31 days; 06:00 UTC is the same calendar day in every site timezone used here.
PROBE_DAYS_4689 = (1, 5, 15, 18, 19, 20, 31)
UNUSABLE_TITLE_4689 = "SEPA batch creation days unusable"
SETTINGS_4689 = "Verenigingen Payments Settings"
NOTIFY_4689 = "verenigingen.verenigingen_payments.api.sepa_batch_notifications.send_system_error_notification"


@contextmanager
def payments_settings_with_creation_days_4689(value):
    settings = frappe.get_single("Verenigingen Payments Settings")
    settings.batch_creation_days = value
    settings.enable_auto_batch_creation = 1
    settings.auto_submit_sepa_batches = 0
    with (
        patch.object(sched, "get_payments_settings", return_value=settings),
        patch.object(sepa_config_manager, "get_payments_settings", return_value=settings),
    ):
        yield settings


def firing_days_per_job_4689(value):
    """(days the monthly job's gate opens, days the optimizer's gate opens)."""
    monthly, optimizer = [], []
    with payments_settings_with_creation_days_4689(value):
        for day in PROBE_DAYS_4689:
            with freeze_time(f"2027-07-{day:02d} 06:00:00"):
                timing = sepa_config_manager.get_sepa_config_manager().get_batch_timing_config()
                if timing["is_creation_day"]:
                    monthly.append(day)
                if sched.is_batch_creation_day():
                    optimizer.append(day)
    return monthly, optimizer


def unusable_days_error_logs_4689():
    return frappe.db.count("Error Log", {"method": UNUSABLE_TITLE_4689})


class TestBatchCreationDaysOneReader4689(EnhancedTestCase):
    def test_both_jobs_open_on_exactly_the_configured_days(self):
        expected_by_value = {
            "1": [1],
            "19,20": [19, 20],
            " 5 , 15 ": [5, 15],
            "20,5,5": [5, 20],
            "31": [31],
            # a usable day next to an unusable token keeps firing on the usable day
            "15,x": [15],
            "15,32": [15],
        }
        for value, expected in expected_by_value.items():
            with self.subTest(value=value):
                monthly, optimizer = firing_days_per_job_4689(value)
                self.assertEqual(monthly, expected)
                self.assertEqual(optimizer, expected)

    def test_a_value_without_a_usable_day_opens_neither_job_on_any_day(self):
        for value in ("", None, "   ", ",", "abc", "0,32", "1.5"):
            with self.subTest(value=value):
                monthly, optimizer = firing_days_per_job_4689(value)
                self.assertEqual(monthly, [], "the monthly job would create a batch on a day nobody set")
                self.assertEqual(optimizer, [], "the optimizer would create a batch on a day nobody set")

    def test_the_parser_reports_what_it_could_not_read(self):
        parse = sepa_config_manager.parse_batch_creation_days
        self.assertEqual(parse("20,1,1,10"), ([1, 10, 20], []))
        self.assertEqual(parse("1,32,abc, ,0"), ([1], ["32", "abc", "0"]))
        self.assertEqual(parse(None), ([], []))
        self.assertEqual(parse(15), ([15], []))
        # Only plain digits are a day: int() would also take these three.
        self.assertEqual(parse("+5,1_5,\u0665,05"), ([5], ["+5", "1_5", "\u0665"]))
        self.assertEqual(parse("\u00b2"), ([], ["\u00b2"]))

    def test_the_optimizer_records_an_unusable_value_and_does_not_run(self):
        for value, logs_expected in (("", 1), ("abc", 1), ("15,x", 1), ("15", 0)):
            with self.subTest(value=value):
                before = unusable_days_error_logs_4689()
                with (
                    payments_settings_with_creation_days_4689(value),
                    freeze_time("2027-07-01 06:00:00"),
                    patch.object(sched, "create_optimal_batches") as create_batches,
                ):
                    sched._daily_batch_optimization_impl()
                create_batches.assert_not_called()
                self.assertEqual(unusable_days_error_logs_4689() - before, logs_expected)

    def test_the_monthly_job_records_an_unusable_value_and_does_not_run(self):
        for value, logs_expected in (("", 1), ("abc", 1), ("15,x", 1), ("15", 0)):
            with self.subTest(value=value):
                before = unusable_days_error_logs_4689()
                with (
                    payments_settings_with_creation_days_4689(value),
                    freeze_time("2027-07-19 06:00:00"),
                    patch.object(sepa_processor, "get_sepa_error_handler") as batch_run,
                ):
                    self.assertIsNone(sepa_processor._create_monthly_dues_collection_batch_impl())
                batch_run.assert_not_called()
                self.assertEqual(unusable_days_error_logs_4689() - before, logs_expected)

    def test_both_jobs_still_run_on_a_configured_day(self):
        """Control for the two tests above: the stubs are where a run arrives."""
        with payments_settings_with_creation_days_4689("14"), freeze_time("2027-07-14 06:00:00"):
            with (
                patch.object(sched, "create_optimal_batches", return_value={"success": True}) as create_batches,
                patch.object(sched, "should_skip_batch_creation", return_value=False),
            ):
                sched._daily_batch_optimization_impl()
            create_batches.assert_called_once()
            with patch.object(sepa_processor, "get_sepa_error_handler") as batch_run:
                batch_run.return_value.execute_with_retry.return_value = {"success": True, "result": None}
                sepa_processor._create_monthly_dues_collection_batch_impl()
            batch_run.assert_called_once()

    def test_a_job_with_auto_creation_off_records_nothing(self):
        before = unusable_days_error_logs_4689()
        with payments_settings_with_creation_days_4689("") as settings, freeze_time("2027-07-01 06:00:00"):
            settings.enable_auto_batch_creation = 0
            sched._daily_batch_optimization_impl()
            self.assertIsNone(sepa_processor._create_monthly_dues_collection_batch_impl())
        self.assertEqual(unusable_days_error_logs_4689(), before)

    def test_a_failed_settings_read_does_not_open_the_optimizer_on_the_first(self):
        with (
            freeze_time("2027-07-01 06:00:00"),
            patch.object(sched, "get_payments_settings", side_effect=RuntimeError("settings unreadable")),
        ):
            with self.assertRaises(RuntimeError):
                sched.is_batch_creation_day()

    def test_the_schedule_shown_for_an_unusable_value_names_no_day(self):
        with payments_settings_with_creation_days_4689("abc"), freeze_time("2027-07-01 06:00:00"):
            schedule = sched.get_batch_creation_schedule()
        self.assertEqual(schedule["configured_days"], [])
        self.assertIsNone(schedule["next_run"])
        with payments_settings_with_creation_days_4689("20,5"), freeze_time("2027-07-01 06:00:00"):
            schedule = sched.get_batch_creation_schedule()
        self.assertEqual(schedule["configured_days"], [5, 20])
        self.assertEqual(str(schedule["next_run"]), "2027-07-05")

    def test_staff_are_told_when_no_day_is_set_and_only_then(self):
        """One notification per job run; a value with a usable day is logged, not mailed."""
        for value, notifications in (("", 1), ("abc", 1), ("15,x", 0), ("15", 0)):
            with self.subTest(value=value, job="optimizer"):
                with (
                    payments_settings_with_creation_days_4689(value),
                    freeze_time("2027-07-01 06:00:00"),
                    patch(NOTIFY_4689) as notify,
                ):
                    sched._daily_batch_optimization_impl()
                self.assertEqual(notify.call_count, notifications)
                if notifications:
                    self.assertIn("names no day", notify.call_args.args[0])
            with self.subTest(value=value, job="monthly"):
                with (
                    payments_settings_with_creation_days_4689(value),
                    freeze_time("2027-07-19 06:00:00"),
                    patch(NOTIFY_4689) as notify,
                ):
                    sepa_processor._create_monthly_dues_collection_batch_impl()
                self.assertEqual(notify.call_count, notifications)

    def test_staff_are_not_told_while_auto_creation_is_off(self):
        with (
            payments_settings_with_creation_days_4689("") as settings,
            freeze_time("2027-07-01 06:00:00"),
            patch(NOTIFY_4689) as notify,
        ):
            settings.enable_auto_batch_creation = 0
            sched._daily_batch_optimization_impl()
            sepa_processor._create_monthly_dues_collection_batch_impl()
        notify.assert_not_called()

    def test_asking_whether_today_is_a_creation_day_records_nothing(self):
        """The diagnostics endpoint asks this too, also while auto creation is off."""
        before = unusable_days_error_logs_4689()
        with payments_settings_with_creation_days_4689(""), freeze_time("2027-07-01 06:00:00"):
            self.assertFalse(sched.is_batch_creation_day())
        self.assertEqual(unusable_days_error_logs_4689(), before)

    def test_unreadable_settings_stop_the_optimizer_and_are_named_as_the_cause(self):
        before_unusable = unusable_days_error_logs_4689()
        before_unread = frappe.db.count("Error Log", {"method": sched.SETTINGS_UNREADABLE_TITLE})
        with (
            freeze_time("2027-07-01 06:00:00"),
            patch.object(sched, "get_payments_settings", return_value=None),
            patch.object(sched, "create_optimal_batches") as create_batches,
            patch(NOTIFY_4689) as notify,
        ):
            self.assertFalse(sched.is_batch_creation_day())
            sched._daily_batch_optimization_impl()
        create_batches.assert_not_called()
        self.assertEqual(unusable_days_error_logs_4689(), before_unusable)
        self.assertEqual(
            frappe.db.count("Error Log", {"method": sched.SETTINGS_UNREADABLE_TITLE}) - before_unread, 1
        )
        notify.assert_called_once()
        self.assertIn("could not be read", notify.call_args.args[0])


class TestBatchCreationDaysRefusedOnSave4689(EnhancedTestCase):
    """Nothing here is committed: the per-test rollback restores the Single."""

    def _payments_settings_4689(self, auto_creation, days):
        settings = frappe.get_single("Verenigingen Payments Settings")
        settings.enable_auto_batch_creation = auto_creation
        settings.batch_creation_days = days
        return settings

    def test_saving_with_auto_creation_on_needs_readable_days(self):
        for days in ("", None, "abc", "0", "15,x", "+5"):
            with self.subTest(days=days):
                settings = self._payments_settings_4689(1, days)
                with self.assertRaises(frappe.ValidationError) as refused:
                    settings.save()
                self.assertIn("Batch Creation Days", str(refused.exception))

    def test_saving_with_auto_creation_on_and_readable_days_is_accepted(self):
        settings = self._payments_settings_4689(1, "1, 15")
        settings.save()
        self.assertEqual(
            frappe.db.get_single_value("Verenigingen Payments Settings", "batch_creation_days"), "1, 15"
        )

    def test_an_old_unusable_value_does_not_block_saving_while_auto_creation_is_off(self):
        for days in ("", None, "abc"):
            with self.subTest(days=days):
                self._payments_settings_4689(0, days).save()

    def _stored_payments_settings_4689(self, auto_creation, days, **other):
        """Put the Single in a stored state (uncommitted) the way an older version could have left it."""
        for field, value in dict(enable_auto_batch_creation=auto_creation, batch_creation_days=days, **other).items():
            frappe.db.set_single_value(SETTINGS_4689, field, value)
        frappe.clear_document_cache(SETTINGS_4689, SETTINGS_4689)

    def test_a_stored_unusable_state_does_not_block_saving_other_fields(self):
        for days in ("", "abc", "15,x"):
            with self.subTest(days=days):
                self._stored_payments_settings_4689(1, days, financial_admin_emails="")
                settings = frappe.get_single(SETTINGS_4689)
                settings.financial_admin_emails = "treasurer-4689@example.com"
                settings.save()
                self.assertEqual(
                    frappe.db.get_single_value(SETTINGS_4689, "financial_admin_emails"),
                    "treasurer-4689@example.com",
                )
                self.assertEqual(frappe.db.get_single_value(SETTINGS_4689, "enable_auto_batch_creation"), 1)

    def test_the_webhook_user_save_goes_through_on_a_stored_unusable_state(self):
        """The save `configure_webhook_user_in_settings` performs after a migrate: same load, same
        document, a changed `webhook_user`. (The function itself commits, so it is not driven here.)"""
        self._stored_payments_settings_4689(1, "", webhook_user="Guest")
        settings_doc = frappe.get_doc(SETTINGS_4689, SETTINGS_4689)
        settings_doc.webhook_user = None
        settings_doc.save()
        self.assertFalse(frappe.db.get_single_value(SETTINGS_4689, "webhook_user"))

    def test_turning_auto_creation_on_or_spoiling_the_days_is_still_refused(self):
        cases = (
            ("turn on over blank days", (0, ""), dict(enable_auto_batch_creation=1)),
            ("turn on over unreadable days", (0, "15,x"), dict(enable_auto_batch_creation=1)),
            ("blank the days while on", (1, "1"), dict(batch_creation_days="")),
            ("spoil the days while on", (1, "1"), dict(batch_creation_days="1,x")),
            ("change unusable days to other unusable days", (1, ""), dict(batch_creation_days="abc")),
        )
        for label, stored, change in cases:
            with self.subTest(label):
                self._stored_payments_settings_4689(*stored)
                settings = frappe.get_single(SETTINGS_4689)
                settings.update(change)
                with self.assertRaises(frappe.ValidationError) as refused:
                    settings.save()
                self.assertIn("Batch Creation Days", str(refused.exception))

    def test_the_config_manager_does_not_store_an_unusable_value(self):
        manager = sepa_config_manager.SEPAConfigManager()
        self._payments_settings_4689(0, "7").save()
        for days in ("", "abc", "15,x"):
            with self.subTest(days=days):
                self.assertFalse(manager.update_setting("batch_timing", "batch_creation_days", days))
                self.assertEqual(
                    frappe.db.get_single_value("Verenigingen Payments Settings", "batch_creation_days"), "7"
                )
        self.assertTrue(manager.update_setting("batch_timing", "batch_creation_days", "8,9"))
        self.assertEqual(
            frappe.db.get_single_value("Verenigingen Payments Settings", "batch_creation_days"), "8,9"
        )
