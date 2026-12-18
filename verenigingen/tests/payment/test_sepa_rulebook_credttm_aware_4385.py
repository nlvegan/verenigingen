"""
#4385: a pain.008 CreDtTm carrying ``Z`` or an offset must be judged against the
SITE clock, not crash the comparison.

``validate_creation_datetime`` parsed such a value as an aware datetime and compared it
to the naive ``now_datetime()``. The TypeError was swallowed one level up by
``_validate_rule`` (which logs to a logger nobody reads), so the rule produced NO issue:
a future-dated aware file was silently accepted as compliant.

Everything goes through the public ``validate_sepa_xml`` entry point. The site timezone
is pinned per test (CI is UTC, test sites are Asia/Kolkata) so the expected values do
not depend on where the suite runs; they are derived from the pinned site clock.
"""

from contextlib import contextmanager
from datetime import timedelta, timezone

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import get_system_timezone, now_datetime

from verenigingen.tests.payment.test_sepa_rulebook_validator import _build_xml
from verenigingen.verenigingen_payments.utils.sepa_rulebook_validator import SEPARulebookValidator

FAR_AHEAD_TZ = "Pacific/Kiritimati"  # UTC+14
FAR_BEHIND_TZ = "Pacific/Midway"  # UTC-11


@contextmanager
def _pinned_site_timezone_4385(tz_name):
    """Install tz_name as the site timezone (same lever as test_site_timezone_today)."""
    original = getattr(frappe.local, "system_settings", None)
    try:
        settings = frappe.get_doc("System Settings")
        settings.time_zone = tz_name
        frappe.local.system_settings = settings
        if get_system_timezone() != tz_name:
            raise RuntimeError(f"site timezone override did not take: {get_system_timezone()}")
        yield
    finally:
        frappe.local.system_settings = original


def _utc_z_4385(site_naive):
    """Render a naive site-clock value as the UTC instant it names, with a Z suffix."""
    from zoneinfo import ZoneInfo

    aware = site_naive.replace(tzinfo=ZoneInfo(get_system_timezone()))
    return aware.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _with_offset_4385(site_naive, hours):
    """Render a naive site-clock value as the same instant at a fixed +hh:00 offset."""
    from zoneinfo import ZoneInfo

    aware = site_naive.replace(tzinfo=ZoneInfo(get_system_timezone()))
    shifted = aware.astimezone(timezone(timedelta(hours=hours)))
    return shifted.isoformat(timespec="seconds")


def _msg002_issues_4385(cre_dt_tm):
    result = SEPARulebookValidator().validate_sepa_xml(_build_xml(cre_dt_tm=cre_dt_tm))
    return [i for i in result["issues"] if i["rule_id"] == "MSG002"]


class TestRulebookCreDtTmAware4385(FrappeTestCase):
    def _assert_future(self, value):
        issues = _msg002_issues_4385(value)
        self.assertTrue(
            any("future" in i["message"] for i in issues),
            f"{value} is in the future on the site clock and must be flagged; got {issues}",
        )

    def _assert_not_flagged(self, value):
        self.assertEqual(_msg002_issues_4385(value), [], f"{value} is in the past and must pass")

    def test_future_z_is_rejected_site_east_of_utc(self):
        with _pinned_site_timezone_4385(FAR_AHEAD_TZ):
            # 1h ahead on the site clock is 13h BEHIND naive UTC arithmetic, so a
            # tzinfo-stripping fix lets it through.
            self._assert_future(_utc_z_4385(now_datetime() + timedelta(hours=1)))

    def test_future_offset_is_rejected(self):
        with _pinned_site_timezone_4385(FAR_AHEAD_TZ):
            self._assert_future(_with_offset_4385(now_datetime() + timedelta(hours=1), 1))

    def test_future_z_is_rejected_in_a_second_site_timezone(self):
        with _pinned_site_timezone_4385("Asia/Kolkata"):
            self._assert_future(_utc_z_4385(now_datetime() + timedelta(days=2)))

    def test_past_z_is_accepted_site_west_of_utc(self):
        with _pinned_site_timezone_4385(FAR_BEHIND_TZ):
            # 1h ago on the site clock is 10h AHEAD of naive UTC arithmetic, so a
            # tzinfo-stripping fix reports a legitimate file as future-dated.
            self._assert_not_flagged(_utc_z_4385(now_datetime() - timedelta(hours=1)))

    def test_past_offset_is_accepted(self):
        with _pinned_site_timezone_4385(FAR_BEHIND_TZ):
            self._assert_not_flagged(_with_offset_4385(now_datetime() - timedelta(minutes=5), 1))

    def test_naive_values_unchanged(self):
        with _pinned_site_timezone_4385(FAR_AHEAD_TZ):
            self._assert_future((now_datetime() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"))
            self._assert_not_flagged((now_datetime() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"))
