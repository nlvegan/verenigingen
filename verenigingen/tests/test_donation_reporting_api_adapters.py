"""
Donation reporting API is exposed on two whitelisted dotted paths (#3911, s2_services-17):

* ``verenigingen.services.donation.reporting_service.<fn>`` -> OperationResult dict
* ``verenigingen.verenigingen.doctype.donation.donation.<fn>`` -> the raw service
  dict/list, exceptions escaping

Both must keep their response shape, and both must refuse an unparseable date the
same way (the OperationResult path as a failed result, the raw path as a
``frappe.ValidationError``) instead of letting it reach the SQL layer.
"""

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.services.donation import reporting_service as svc_api
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.donation import donation as doc_api

# name -> (positional args before the dates, date params are (from_date, to_date))
PAIRS = {
    "get_anbi_donations_for_reporting": (),
    "get_donations_by_chapter": ("CHAPTER",),
    "get_donations_by_campaign": ("CAMPAIGN",),
    "get_donation_summary_by_purpose": (),
    "get_donation_accounting_summary": (),
    "create_donation_allocation_report": ("CHAPTER",),
}
# create_donation_allocation_report's chapter is optional; the others require theirs
ANBI = "get_anbi_donations_for_reporting"


class TestDonationReportingApiAdapters(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        # Own the Chapter (tracked, drained at teardown): scanning for one is order-dependent
        # and skips every test on a site that has none.
        self.chapter = self.create_chapter(chapter_name=f"TEST DonRep Chapter {frappe.generate_hash()[:8]}").name
        self.donor = self.create_test_donor(donor_name="Adapter Donor")
        self.create_test_donation(
            donor=self.donor.name,
            amount=25.0,
            donation_date=today(),
            anbi_agreement_number=f"ANBI-ADP-{frappe.generate_hash(length=6)}",
        )

    def _args(self, name, from_date, to_date):
        lead = tuple(self.chapter if a == "CHAPTER" else "ADAPTER-CAMPAIGN" for a in PAIRS[name])
        return (*lead, from_date, to_date)

    def test_every_pair_is_whitelisted_on_both_paths(self):
        for name in PAIRS:
            for module in (svc_api, doc_api):
                self.assertIn(
                    getattr(module, name), frappe.whitelisted, f"{module.__name__}.{name} not whitelisted"
                )

    def test_valid_range_keeps_each_paths_documented_shape(self):
        from_date, to_date = str(add_days(getdate(), -1)), str(add_days(getdate(), 1))
        for name in PAIRS:
            args = self._args(name, from_date, to_date)
            wrapped = getattr(svc_api, name)(*args)
            raw = getattr(doc_api, name)(*args)
            self.assertTrue(wrapped["success"], f"{name}: {wrapped}")
            self.assertEqual(
                frappe.as_json(wrapped["data"]), frappe.as_json(raw), f"{name}: paths disagree on data"
            )
            self.assertIsInstance(raw, list if name == ANBI else dict, name)
            self.assertNotIn("success", raw if isinstance(raw, dict) else {}, f"{name}: raw path got wrapped")

    def test_anbi_valid_range_contains_the_seeded_row_on_both_paths(self):
        args = (str(add_days(getdate(), -1)), str(add_days(getdate(), 1)))
        self.assertTrue(getattr(doc_api, ANBI)(*args), "control: seeded ANBI row must be reported")
        self.assertTrue(getattr(svc_api, ANBI)(*args)["data"])

    def test_bad_dates_fail_as_operation_result_on_the_wrapped_path(self):
        for name in PAIRS:
            for from_date, to_date in (("bad", "2025-01-01"), ("2025-01-01", "bad"), ("bad", "worse")):
                result = getattr(svc_api, name)(*self._args(name, from_date, to_date))
                self.assertFalse(result["success"], f"{name} {from_date!r},{to_date!r}")
                self.assertIn("Invalid date format", result["error"]["message"])

    def test_bad_dates_raise_validation_error_on_the_raw_path(self):
        for name in PAIRS:
            for from_date, to_date in (("bad", "2025-01-01"), ("2025-01-01", "bad"), ("bad", "worse")):
                with self.assertRaises(frappe.ValidationError, msg=f"{name} {from_date!r},{to_date!r}"):
                    getattr(doc_api, name)(*self._args(name, from_date, to_date))

    def test_a_lone_bad_date_is_refused_on_the_raw_path_too(self):
        """The service ignores a date unless BOTH are given, so a lone bad one used
        to be silently dropped and the report came back unfiltered."""
        for name in PAIRS:
            if name == ANBI:
                continue
            with self.assertRaises(frappe.ValidationError, msg=name):
                getattr(doc_api, name)(*self._args(name, "bad", None))

    def test_bad_date_leaves_no_echo_of_the_input_in_message_log_on_the_raw_path(self):
        """getdate() frappe.throws "<input> is not a valid date string." which lands in
        message_log BEFORE it raises; the client must only see our own refusal."""
        for name in PAIRS:
            raw_input = "<strong>bad</strong>"
            before = len(frappe.local.message_log)
            with self.assertRaises(frappe.ValidationError, msg=name):
                getattr(doc_api, name)(*self._args(name, raw_input, "2025-01-01"))
            leaked = [m for m in frappe.local.message_log[before:] if "bad" in str(m)]
            self.assertEqual(leaked, [], f"{name}: raw input echoed in message_log")

    def test_wrapped_path_pins_message_context_and_failure_text(self):
        from unittest import mock

        from verenigingen.services.donation.reporting_service import DonationReportingService

        args = (str(add_days(getdate(), -1)), str(add_days(getdate(), 1)))
        ok = svc_api.get_anbi_donations_for_reporting(*args)
        self.assertEqual(ok["meta"]["message"], f"Retrieved {len(ok['data'])} ANBI donations")

        bad = svc_api.get_anbi_donations_for_reporting("bad", "2025-01-01")
        self.assertEqual(bad["error"]["message"], "Invalid date format. Please use YYYY-MM-DD format.")
        self.assertEqual(bad["meta"]["context"]["operation"], "anbi_reporting")
        self.assertEqual(bad["meta"]["context"]["params"], {"from_date": "bad", "to_date": "2025-01-01"})

        # Fault injected at the service seam (not a DB state) to reach the except branch.
        with mock.patch.object(
            DonationReportingService, "get_anbi_donations_for_reporting", side_effect=RuntimeError("boom")
        ):
            failed = svc_api.get_anbi_donations_for_reporting(*args)
        self.assertFalse(failed["success"])
        self.assertEqual(
            failed["error"]["message"], "Unable to retrieve ANBI donations. Please contact support."
        )
        self.assertEqual(failed["meta"]["context"]["operation"], "anbi_reporting")
