"""#4130: SEPA/payment notices printed "None" when Verenigingen Settings.company_name is empty.

The builders put `settings.company_name` straight into the context and the six shipped
templates print it, so an empty field rendered "None" in the header, signature and footer.
Now the manager resolves the association name once: Settings.company_name, then the
Company named by Settings.company (or the global default company), else "" and the
templates drop the name lines.

Real notifier, real mandate, real shipped html. Only `frappe.sendmail` is replaced, by the
harness's own per-test capture. Probe shortcuts, stated per the brief: Settings.company_name,
Settings.company and the global default company are written with set_single_value /
set_global_default (the real fields; no settings mock); all restored in tearDown. The
Failed-retry record is persisted directly with status Failed (that state is written by a
worker flow not exercised here).
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account
from verenigingen.verenigingen_payments.utils.sepa_notifications import SEPAMandateNotificationManager

SETTINGS = "Verenigingen Settings"
SETTING_NAME = "Setting Association 4130"


class TestSepaNotificationsCompanyName4130(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        ensure_outgoing_email_account(self)
        self._orig_name = frappe.db.get_single_value(SETTINGS, "company_name")
        self._orig_company = frappe.db.get_single_value(SETTINGS, "company")
        self._orig_default_company = frappe.defaults.get_global_default("company")
        self.company = self._get_test_company()
        self.company_display_name = frappe.db.get_value("Company", self.company, "company_name")
        self.member = self.create_test_member()
        self.mandate = self.create_test_sepa_mandate(member=self.member.name, status="Active")
        self.mandate.expiry_date = add_days(today(), 10)

    def tearDown(self):
        # No Singles delete here: EnhancedTestCase.tearDown rolls the test's writes back (#1276).
        if self._orig_name is not None:
            frappe.db.set_single_value(SETTINGS, "company_name", self._orig_name, update_modified=False)
        frappe.db.set_single_value(SETTINGS, "company", self._orig_company or "", update_modified=False)
        if self._orig_default_company:
            frappe.defaults.set_global_default("company", self._orig_default_company)
        else:
            frappe.defaults.clear_default("company")
        frappe.clear_document_cache(SETTINGS, SETTINGS)
        super().tearDown()

    def _configure_4130(self, name=None, settings_company=None, default_company=None, blank=False):
        """`name` falsy: leave the field with NO Singles row (get_single gives None, the #4130 shape)
        or, with blank=True, an empty-string row (renders as an empty name)."""
        frappe.db.delete("Singles", {"doctype": SETTINGS, "field": "company_name"})
        if name or blank:
            frappe.db.set_single_value(SETTINGS, "company_name", name or "", update_modified=False)
        frappe.db.set_single_value(SETTINGS, "company", settings_company or "", update_modified=False)
        if default_company:
            frappe.defaults.set_global_default("company", default_company)
        else:
            frappe.defaults.clear_default("company")
        frappe.clear_document_cache(SETTINGS, SETTINGS)

    def _bodies_4130(self, subject_part, action):
        """Bodies of the mails `action` queued to the member with `subject_part`."""

        def matching():
            return [
                mail["message"]
                for mail in self.captured_emails
                if mail["method"] == "frappe.sendmail"
                and self.member.email in (mail["recipients"] or [])
                and subject_part in (mail["subject"] or "")
            ]

        before = len(matching())
        action()
        bodies = matching()[before:]
        self.assertEqual(len(bodies), 1, f"expected one new '{subject_part}' mail")
        return bodies[0]

    def _all_notices_4130(self):
        """{label: html} for every notice that prints company_name, via the real single path."""
        manager = SEPAMandateNotificationManager()
        notices = {
            "created": self._bodies_4130(
                "Mandate Activated", lambda: manager.send_mandate_created_notification(self.mandate)
            ),
            "cancelled": self._bodies_4130(
                "Mandate Cancelled", lambda: manager.send_mandate_cancelled_notification(self.mandate, "why")
            ),
            "expiring": self._bodies_4130(
                "Expiring Soon", lambda: manager.send_mandate_expiring_notification(self.mandate, 10)
            ),
        }
        notices["payment_success"] = self._bodies_4130(
            "Payment Received", lambda: manager.send_payment_success_notification(self._payment_entry_4130())
        )
        notices["retry_failed"] = self._bodies_4130(
            "Payment Failed", lambda: manager.send_payment_retry_notification(self._failed_retry_4130())
        )
        return notices

    def _batch_notices_4130(self):
        """{label: html} for the three mandate notices via the real batch builders + templates."""
        manager = SEPAMandateNotificationManager()
        notices = {}
        for kind, extra in (
            ("created", {}),
            ("cancelled", {"reason": "why"}),
            ("expiring", {"days_until_expiry": 10}),
        ):
            with patch.object(manager, "_send_email_batch") as batch:
                manager.send_mandate_notifications_batch(
                    [{"mandate": self.mandate, "notification_type": kind, "extra_data": extra}]
                )
            email = batch.call_args[0][0][0]
            notices[f"batch_{kind}"] = frappe.render_template(
                manager._get_template(email["template"]), email["context"]
            )
        return notices

    def _payment_entry_4130(self):
        customer = self._member_customer_4130()
        return frappe._dict(
            name="ACC-PAY-4130",
            party_type="Customer",
            party=customer,
            paid_amount=25.0,
            paid_to_account_currency="EUR",
            posting_date=today(),
            mode_of_payment="SEPA Direct Debit",
        )

    def _member_customer_4130(self):
        sepa = SEPATestDataFactory(seed=frappe.generate_hash(length=4).__hash__() & 0xFFFF, use_faker=True)
        customer = self.member.customer
        if not customer:
            customer = sepa.create_test_customer(customer_name=f"Cust {self.member.full_name}").name
            self.member.db_set("customer", customer)
            frappe.db.set_value("Customer", customer, "member", self.member.name)
        return customer

    def _failed_retry_4130(self):
        sepa = SEPATestDataFactory(seed=frappe.generate_hash(length=4).__hash__() & 0xFFFF, use_faker=True)
        invoice = sepa.create_test_sales_invoice(
            customer=self._member_customer_4130(),
            member=self.member.name,
            grand_total=25.0,
            status="Unpaid",
            company=get_eur_test_company(),
            submit=True,
        )
        doc = frappe.new_doc("SEPA Payment Retry")
        doc.update(
            {
                "invoice": invoice.name,
                "member": self.member.name,
                "original_amount": 25.0,
                "retry_count": 1,
                "status": "Failed",
                "next_retry_date": add_days(today(), 3),
                "last_failure_reason": "Insufficient funds",
            }
        )
        doc.insert()
        return doc

    def _assert_no_none_4130(self, notices):
        for label, html in notices.items():
            self.assertNotIn("None", html, f"{label} prints None")

    def test_empty_setting_falls_back_to_the_company_name_on_every_notice(self):
        """Red before: the header, signature and footer of every notice read "None"."""
        self._configure_4130(name=None, settings_company=self.company)
        notices = {**self._all_notices_4130(), **self._batch_notices_4130()}
        self.assertEqual(len(notices), 8)
        self._assert_no_none_4130(notices)
        for label, html in notices.items():
            self.assertIn(f"{self.company_display_name} Membership Team", html, label)

    def test_a_blank_string_setting_is_treated_like_an_unset_one(self):
        """An empty-string row rendered "" (empty name lines); it now falls back like None does."""
        self._configure_4130(blank=True, settings_company=self.company)
        notices = self._batch_notices_4130()
        for label, html in notices.items():
            self.assertIn(f"{self.company_display_name} Membership Team", html, label)

    def test_empty_setting_uses_the_global_default_company_when_settings_company_is_empty(self):
        self._configure_4130(name=None, settings_company=None, default_company=self.company)
        notices = self._batch_notices_4130()
        self._assert_no_none_4130(notices)
        for label, html in notices.items():
            self.assertIn(f"{self.company_display_name} Membership Team", html, label)

    def test_no_name_anywhere_omits_the_name_lines_instead_of_printing_none(self):
        """Red before: "None". The fallback is no name, not an invented literal."""
        self._configure_4130()
        notices = {**self._all_notices_4130(), **self._batch_notices_4130()}
        self._assert_no_none_4130(notices)
        for label, html in notices.items():
            self.assertNotIn("Verenigingen", html, label)
            self.assertIn("Membership Team", html, label)
            self.assertNotIn("automated message from", html, label)
            self.assertIn("All rights reserved", html, label)

    def test_control_the_setting_wins_over_the_company_name(self):
        self._configure_4130(name=SETTING_NAME, settings_company=self.company)
        self.assertNotEqual(SETTING_NAME, self.company_display_name)
        notices = {**self._all_notices_4130(), **self._batch_notices_4130()}
        for label, html in notices.items():
            self.assertIn(f"{SETTING_NAME} Membership Team", html, label)
            self.assertIn(f"automated message from {SETTING_NAME}.", html, label)
            self.assertNotIn(self.company_display_name, html, label)
