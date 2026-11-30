"""Readers of Donation exclude a payment-failed row (#3479).

The failed row is made by the REAL public submit (Bank Transfer with no company IBAN, so
PaymentHook refuses it). The control is a REAL unpaid row from the same donor: a pending
Cash donation, which is accepted and must still be counted wherever unpaid rows count.
Neither is created with a direct ``set_value``.
"""

import json
from unittest.mock import patch

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_failed_donation_row_3479 import FAILED_FIELDS, DonationSubmitMixin3479
from verenigingen.tests.support.mollie_settings import pin_payments_settings

ANBI_NUMBER = "ANBI-3479-001"


class TestFailedDonationReaders3479(DonationSubmitMixin3479, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        pin_payments_settings(self, company_iban="")
        self.email = f"readers3479.{frappe.generate_hash(length=8)}@example.com"
        self.chapter = self.create_test_chapter().name
        campaign = frappe.get_doc(
            {
                "doctype": "Donation Campaign",
                "campaign_name": f"Campaign 3479 {frappe.generate_hash(length=6)}",
                "campaign_type": "Annual Giving",
                "status": "Active",
                "start_date": today(),
            }
        ).insert(ignore_permissions=True)
        self.campaign = campaign.name
        self.extra = {
            "donor_email": self.email,
            "anbi_agreement_number": ANBI_NUMBER,
            "donation_purpose_type": "Campaign",
            "campaign_reference": self.campaign,
        }
        failed, _e = self.submit_donation_3479("Bank Transfer", **self.extra)
        control, _e = self.submit_donation_3479("Cash", **self.extra)
        self.assertFalse(failed["success"], failed)
        self.assertTrue(control["success"], control)
        self.failed_name = failed["donation_id"]
        self.control_name = control["donation_id"]
        self.assertEqual(frappe.db.get_value("Donation", self.failed_name, "payment_failed"), 1)
        self.assertEqual(frappe.db.get_value("Donation", self.control_name, "payment_failed"), 0)
        self.donor = frappe.db.get_value("Donation", self.control_name, "donor")
        self.assertEqual(frappe.db.get_value("Donation", self.failed_name, "donor"), self.donor)

    def names_of(self, rows):
        return {r["name"] if isinstance(r, dict) else r.name for r in rows}

    # ---- ANBI / Belastingdienst ----

    def test_anbi_statistics_do_not_count_a_failed_donation(self):
        from verenigingen.api.anbi_operations import get_anbi_statistics

        result = get_anbi_statistics(today(), today())
        stats = result["data"]["statistics"]
        control_amount = frappe.db.get_value("Donation", self.control_name, "amount")
        failed_amount = frappe.db.get_value("Donation", self.failed_name, "amount")
        expected = frappe.db.sql(
            "select count(*), sum(amount) from `tabDonation` where anbi_agreement_number is not null "
            "and anbi_agreement_number != '' and docstatus < 2 and donation_date between %s and %s "
            "and name != %s",
            (today(), today(), self.failed_name),
        )[0]
        self.assertEqual(stats["total_anbi_donations"], expected[0])
        self.assertEqual(float(stats["total_anbi_amount"]), float(expected[1]))
        self.assertEqual(control_amount, failed_amount)  # same amount: a miss would show in the sum

    def test_anbi_reporting_list_does_not_list_a_failed_donation(self):
        from verenigingen.services.donation.reporting_service import DonationReportingService

        rows = DonationReportingService().get_anbi_donations_for_reporting(today(), today())
        listed = json.dumps(rows, default=str)
        self.assertIn(self.control_name, listed)
        self.assertNotIn(self.failed_name, listed)

    # ---- reporting service ----

    def test_campaign_report_excludes_a_failed_donation(self):
        from verenigingen.services.donation.reporting_service import DonationReportingService

        report = DonationReportingService().get_donations_by_campaign(self.campaign)
        self.assertEqual(self.names_of(report["donations"]), {self.control_name})
        self.assertEqual(report["total_amount"], frappe.db.get_value("Donation", self.control_name, "amount"))

    def test_chapter_report_excludes_a_failed_donation(self):
        from verenigingen.services.donation.reporting_service import DonationReportingService

        extra = {"donation_purpose_type": "Chapter", "chapter_reference": self.chapter}
        failed, _e = self.submit_donation_3479("Bank Transfer", **extra)
        control, _e = self.submit_donation_3479("Cash", **extra)
        report = DonationReportingService().get_donations_by_chapter(self.chapter)
        names = self.names_of(report["donations"])
        self.assertIn(control["donation_id"], names)
        self.assertNotIn(failed["donation_id"], names)

    def test_purpose_summary_and_allocation_report_exclude_a_failed_donation(self):
        from verenigingen.services.donation.reporting_service import DonationReportingService

        service = DonationReportingService()
        report = service.create_donation_allocation_report(from_date=today(), to_date=today())
        listed = json.dumps(report, default=str)
        self.assertIn(self.control_name, listed)
        self.assertNotIn(self.failed_name, listed)
        expected_count = frappe.db.count(
            "Donation",
            {"donation_purpose_type": "Campaign", "docstatus": ["<", 2], "payment_failed": 0},
        )
        summary = service.get_donation_summary_by_purpose()
        self.assertEqual(summary["Campaign"]["count"], expected_count)

    # ---- donor totals ----

    def test_donor_summary_in_the_api_excludes_a_failed_donation(self):
        from verenigingen.api.donor_customer_management import get_donor_donation_summary

        summary = get_donor_donation_summary(self.donor)
        self.assertEqual(summary["statistics"]["total_donations"], 1)
        self.assertEqual(
            {r["name"] for r in summary["recent_donations"]}, {self.control_name}
        )

    def test_donor_service_summary_excludes_a_failed_donation(self):
        from verenigingen.services.donation.donor_service import get_donation_donor_service

        summary = get_donation_donor_service(None).get_donor_donation_summary(self.donor)
        self.assertEqual(summary["total_donations"], 1)

    def test_donor_reconciliation_count_excludes_a_failed_donation(self):
        from verenigingen.services.member.donor.donor_member_reconciliation import get_all_donors_for_email

        (donor,) = get_all_donors_for_email(self.email)
        self.assertEqual(donor["donation_count"], 1)

    def history_rows_3479(self):
        return {
            e.donation_reference: e
            for e in frappe.get_doc("Donor", self.donor).donor_history
        }

    def test_donor_history_shows_a_failed_donation_with_a_failed_status(self):
        """Maintainer ruling, item 5: staff see the refused row on the Donor form, flagged."""
        rows = self.history_rows_3479()
        self.assertEqual(set(rows), {self.failed_name, self.control_name})
        self.assertEqual(rows[self.failed_name].payment_failed, 1)
        self.assertEqual(rows[self.control_name].payment_failed, 0)
        grid = {f.fieldname: f for f in frappe.get_meta("Donation History").fields}
        self.assertEqual(grid["payment_failed"].in_list_view, 1)

    def test_donor_history_totals_leave_a_failed_donation_out(self):
        from verenigingen.utils.donation_history_manager import DonationHistoryManager

        control_amount = frappe.db.get_value("Donation", self.control_name, "amount")
        summary = DonationHistoryManager.get_donation_summary(self.donor)
        self.assertEqual(summary["total_donations"], 1)
        self.assertEqual(float(summary["total_amount"]), float(control_amount))
        self.assertEqual(sum(summary["payment_methods"].values()), 1)

    def test_the_integrity_sweep_neither_drops_nor_double_counts_a_failed_row(self):
        from verenigingen.utils.donation_history_manager import DonationHistoryManager
        from verenigingen.utils.financial_history_batch_processor import validate_donor_history_integrity

        self.assertTrue(DonationHistoryManager.donor_history_is_consistent(self.donor))
        validate_donor_history_integrity([self.donor])
        refs = [e.donation_reference for e in frappe.get_doc("Donor", self.donor).donor_history]
        self.assertEqual(sorted(refs), sorted([self.failed_name, self.control_name]))
        self.assertEqual(self.history_rows_3479()[self.failed_name].payment_failed, 1)
        DonationHistoryManager.sync_donation_history(self.donor)
        self.assertEqual(len(frappe.get_doc("Donor", self.donor).donor_history), 2)
        self.assertEqual(DonationHistoryManager.get_donation_summary(self.donor)["total_donations"], 1)
        self.assertTrue(DonationHistoryManager.donor_history_is_consistent(self.donor))

    def test_a_history_row_missing_its_failed_flag_is_inconsistent(self):
        """Control for the check: a row that lost the flag must read as drift, not as consistent."""
        from verenigingen.utils.donation_history_manager import DonationHistoryManager

        frappe.db.set_value(  # probe shortcut: forges drift that the sweep must see
            "Donation History",
            {"parent": self.donor, "donation_reference": self.failed_name},
            "payment_failed",
            0,
        )
        self.assertFalse(DonationHistoryManager.donor_history_is_consistent(self.donor))

    # ---- donor portal ----

    def test_portal_summary_and_recent_list_exclude_a_failed_donation(self):
        from verenigingen.templates.pages.manage_donations import get_donation_summary, get_recent_donations

        member = self.create_test_member(email=self.email)
        self.assertEqual(get_donation_summary(member.name)["total_donations"], 1)
        self.assertEqual(self.names_of(get_recent_donations(member.name)), {self.control_name})

    def test_portal_recurring_list_and_counter_exclude_a_failed_recurring_donation(self):
        from verenigingen.templates.pages.manage_donations import (
            get_donation_summary,
            get_recurring_donations,
        )

        # Recurring Bank Transfer is refused by PaymentHook, so this is a real failed Recurring row.
        failed, _e = self.submit_donation_3479("Bank Transfer", donor_email=self.email, donation_status="Recurring")
        self.assertFalse(failed["success"], failed)
        self.assertEqual(frappe.db.get_value("Donation", failed["donation_id"], "payment_failed"), 1)
        member = self.create_test_member(email=self.email)
        self.assertNotIn(failed["donation_id"], self.names_of(get_recurring_donations(member.name)))
        self.assertEqual(get_donation_summary(member.name)["active_recurring"], 0)

    # ---- dashboards ----

    def test_the_donations_dashboard_chart_filters_out_failed_donations(self):
        filters = json.loads(frappe.db.get_value("Dashboard Chart", "DONATIONS", "filters_json") or "[]")
        names = set(frappe.get_all("Donation", filters=filters, pluck="name"))
        self.assertIn(self.control_name, names)
        self.assertNotIn(self.failed_name, names)

    # ---- triggers ----

    def test_no_thank_you_email_for_a_failed_donation(self):
        from verenigingen.verenigingen.doctype.donation.donation import send_donation_confirmation_email

        target = "verenigingen.services.communication.email_service.get_email_service"
        with patch(target) as get_service:
            self.assertFalse(send_donation_confirmation_email(self.failed_name))
            get_service.return_value.send_templated_email.assert_not_called()
            send_donation_confirmation_email(self.control_name)
            get_service.return_value.send_templated_email.assert_called_once()

    def test_the_belastingdienst_report_excludes_a_failed_donation(self):
        from verenigingen.api.anbi_operations import generate_anbi_report

        result = generate_anbi_report(today(), today())
        data = result["data"]
        listed = json.dumps(data["donations"], default=str)
        self.assertIn(self.control_name, listed)
        self.assertNotIn(self.failed_name, listed)
        expected = frappe.db.sql(
            "select count(*), sum(amount) from `tabDonation` where anbi_agreement_number is not null "
            "and anbi_agreement_number != '' and docstatus < 2 and donation_date between %s and %s "
            "and name != %s",
            (today(), today(), self.failed_name),
        )[0]
        self.assertEqual(data["summary"]["total_donations"], expected[0])
        self.assertEqual(float(data["summary"]["total_amount"]), float(expected[1]))

    def test_staff_confirming_payment_on_a_failed_donation_makes_it_count_as_paid(self):
        from verenigingen.api.donor_customer_management import get_donor_donation_summary
        from verenigingen.verenigingen_payments.utils.payment_gateways import manual_payment_confirmation

        # Precondition: the history row shows the failure, so the (1, 0) below tests the clear
        # (review of fa2d0d36c: without it this test passed before confirmation ran).
        before = self.history_rows_3479()[self.failed_name]
        self.assertEqual((before.paid, before.payment_failed), (0, 1), before)

        manual_payment_confirmation(self.failed_name, f"REF-3479-{frappe.generate_hash(length=6)}")
        # No hand-made add_donation_entry here: the history row must come back through the
        # confirmation itself (db_set fires no hooks).
        row = frappe.db.get_value("Donation", self.failed_name, FAILED_FIELDS, as_dict=True)
        self.assertEqual((row.paid, row.payment_failed), (1, 0), row)
        self.assertFalse(row.payment_failure_reason)
        amount = frappe.db.get_value("Donation", self.failed_name, "amount")
        stats = get_donor_donation_summary(self.donor)["statistics"]
        self.assertEqual(stats["total_donations"], 2)
        self.assertEqual(float(stats["paid_amount"]), float(amount))
        rows = self.history_rows_3479()
        self.assertEqual((rows[self.failed_name].paid, rows[self.failed_name].payment_failed), (1, 0))
        self.assertEqual(len([e for e in rows.values()]), 2)  # the same row, updated: not a second one
        from verenigingen.utils.donation_history_manager import DonationHistoryManager

        summary = DonationHistoryManager.get_donation_summary(self.donor)
        self.assertEqual(summary["total_donations"], 2)
        self.assertEqual(float(summary["paid_amount"]), float(amount))

    def confirm_and_collect_jobs_3479(self, donation_name):
        from verenigingen.verenigingen_payments.utils.payment_gateways import manual_payment_confirmation

        with patch("frappe.enqueue") as enqueue:
            result = manual_payment_confirmation(donation_name, f"REF-3479-{frappe.generate_hash(length=6)}")
        self.assertTrue(result["success"], result)
        return [
            c
            for c in enqueue.call_args_list
            if str(c.args[0] if c.args else c.kwargs.get("method", "")).endswith("send_donation_confirmation_email")
        ]

    def test_confirming_a_failed_donation_queues_the_thank_you_mail(self):
        jobs = self.confirm_and_collect_jobs_3479(self.failed_name)
        self.assertEqual(len(jobs), 1, jobs)
        self.assertEqual(jobs[0].kwargs["donation_id"], self.failed_name)

    def test_control_confirming_a_never_failed_donation_queues_no_second_mail(self):
        """The control row was accepted at submit (its mail went then); confirming it adds none."""
        self.assertEqual(frappe.db.get_value("Donation", self.control_name, "payment_failed"), 0)
        self.assertEqual(self.confirm_and_collect_jobs_3479(self.control_name), [])
