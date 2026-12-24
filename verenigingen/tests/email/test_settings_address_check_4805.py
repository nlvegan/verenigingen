"""#4805: a typing error in a settings field with mail addresses was saved without a message.

Real saves of the three settings documents, never committed; the addresses are in the reserved ``.test`` TLD.
"""

from unittest.mock import patch

import frappe

from verenigingen.services.billing.dues_schedule_auto_creator import _send_summary_email
from verenigingen.services.communication.email_configuration_service import get_email_configuration_service
from verenigingen.services.communication.email_service import EmailService
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.notification_state import own_notification_keys
from verenigingen.utils.notification_helpers import get_notification_recipients
from verenigingen.verenigingen_payments.api.sepa_batch_notifications import _payments_settings_recipients
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import SEPAXMLAdapter
from verenigingen.verenigingen_payments.utils.sepa_config_manager import SEPAConfigManager

CONFIG = "Verenigingen Email Configuration"
SETTINGS = "Verenigingen Settings"
PAYMENTS = "Verenigingen Payments Settings"
KEY = "payment_reminder_urgent"

GOOD = "board@settings-4805.test"
OTHER = "treasurer@settings-4805.test"
TYPO = "typo-4805-without-at"

# doctype, field, label, another field of the same document to change
FIELDS = (
    (CONFIG, "admin_notification_emails", "Admin Notification Emails", ("pause_reason", "holiday 4805")),
    (CONFIG, "financial_admin_emails", "Financial Admin Emails", ("pause_reason", "holiday 4805")),
    (CONFIG, "system_alert_emails", "System Alert Emails", ("pause_reason", "holiday 4805")),
    (SETTINGS, "stuck_schedule_notification_emails", "Stuck Schedule Notification Emails", ("warn_below_age", 19)),
    (SETTINGS, "support_email", "Support Email", ("warn_below_age", 19)),
    (PAYMENTS, "financial_admin_emails", "Financial Admin Emails", ("default_due_date_days", 17)),
)


class _SettingsAddresses4805(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.db.rollback)
        # Mock justified: this part of the Settings save writes DocField options and commits, which would keep
        # the test's settings on the site.
        sync = patch("verenigingen.utils.document_categories.sync_category_options_to_doctypes")
        sync.start()
        self.addCleanup(sync.stop)
        own_notification_keys(self, KEY)
        for field, value in (("creation_user", "Administrator"), ("parental_consent_below_age", 16)):
            frappe.db.set_single_value(SETTINGS, field, value)

    def _row_4805(self, config):
        return next(row for row in config.notification_types if row.notification_key == KEY)

    def _store_row_4805(self, **values):
        """Write to the row past the check, as a record from before this check has it."""
        frappe.db.set_value("Email Notification Type", {"parent": CONFIG, "notification_key": KEY}, values)
        frappe.clear_document_cache(CONFIG, CONFIG)

    def _messages_4805(self):
        return " ".join(str(m.get("message")) for m in frappe.local.message_log)


class TestSettingsRefuseInvalidAddress4805(_SettingsAddresses4805):
    def test_a_new_typo_is_refused_and_named(self):
        for doctype, field, label, _other in FIELDS:
            with self.subTest(doctype=doctype, field=field):
                doc = frappe.get_single(doctype)
                doc.set(field, f"{GOOD}, {TYPO}")
                with self.assertRaises(frappe.ValidationError) as refused:
                    doc.save()
                self.assertIn(TYPO, str(refused.exception))
                self.assertIn(label, str(refused.exception))
                self.assertNotIn(GOOD, str(refused.exception))

    def test_a_record_that_already_has_a_typo_stays_savable_with_a_warning(self):
        for doctype, field, label, (other, value) in FIELDS:
            with self.subTest(doctype=doctype, field=field):
                frappe.db.set_single_value(doctype, field, f"{GOOD}, {TYPO}")
                doc = frappe.get_single(doctype)
                doc.set(other, value)
                frappe.clear_messages()
                doc.save()
                self.assertEqual(str(frappe.db.get_single_value(doctype, other)), str(value))
                self.assertEqual(frappe.db.get_single_value(doctype, field), f"{GOOD}, {TYPO}")
                self.assertIn(TYPO, self._messages_4805())
                self.assertIn(label, self._messages_4805())
                frappe.db.set_single_value(doctype, field, "")

    def test_an_edit_that_leaves_the_typo_in_is_refused(self):
        frappe.db.set_single_value(PAYMENTS, "financial_admin_emails", f"{GOOD}, {TYPO}")
        doc = frappe.get_single(PAYMENTS)
        doc.financial_admin_emails = f"{GOOD}, {OTHER}, {TYPO}"
        with self.assertRaisesRegex(frappe.ValidationError, TYPO):
            doc.save()

    def test_valid_lists_are_stored_as_typed_without_a_message(self):
        for typed in (
            "",
            GOOD,
            f"{GOOD}, {OTHER}",
            f"{GOOD}\n{OTHER}",
            f"{GOOD}\r\n{OTHER}\r\n",
            "jan+bestuur@sub.settings-4805.test, o'neil_x@xn--bcher-kva.test",
            f" {GOOD.upper()} ,, {GOOD},\n\n, {GOOD},",
        ):
            with self.subTest(typed=typed):
                doc = frappe.get_single(CONFIG)
                doc.system_alert_emails = typed
                self._row_4805(doc).fixed_recipients = typed
                frappe.clear_messages()
                doc.save()
                stored = frappe.get_doc(CONFIG)
                self.assertEqual(stored.system_alert_emails, typed)
                self.assertEqual(self._row_4805(stored).fixed_recipients, typed)
                self.assertNotIn("address", self._messages_4805())

    def test_what_the_sender_or_the_save_would_lose_is_refused(self):
        """Frappe removes ``<...>`` from these fields on save: ``Name <a@b>`` was stored as ``Name``."""
        for typed, part in (
            (f'{GOOD}, "{OTHER}', f'"{OTHER}'),
            (f'"Jansen, P." <{GOOD}>', f'"Jansen, P." <{GOOD}>'),
            *((part, part) for part in self._bad_parts_4805()),
        ):
            with self.subTest(typed=typed):
                doc = frappe.get_single(CONFIG)
                doc.system_alert_emails = f"{OTHER}\n{typed}"
                with self.assertRaises(frappe.ValidationError) as refused:
                    doc.save()
                self.assertIn(f": {frappe.utils.escape_html(part)}<br>", str(refused.exception))

    def _bad_parts_4805(self):
        return (
            f"{GOOD}; {OTHER}",
            f"{GOOD} {OTHER}",
            f"Board <{GOOD}>",
            f"<{GOOD}>",
            f"{GOOD}.",
            f"mailto:{GOOD}",
            f"{GOOD}\\",
            f"{GOOD} (Jan)",
            "Administrator",
            "board@settings-4805",
        )

    def test_every_invalid_address_is_named(self):
        doc = frappe.get_single(CONFIG)
        doc.system_alert_emails = f"{TYPO}-1, {GOOD}, {TYPO}-2"
        with self.assertRaisesRegex(frappe.ValidationError, f": {TYPO}-1, {TYPO}-2<br>"):
            doc.save()

    def test_install_and_migrate_warn_instead_of_stopping(self):
        for flag in ("in_install", "in_migrate", "in_patch"):
            with self.subTest(flag=flag):
                doc = frappe.get_single(CONFIG)
                doc.system_alert_emails = f"{TYPO}-{flag}"
                frappe.clear_messages()
                with patch.dict(frappe.flags, {flag: True}):
                    doc.save()
                self.assertIn(f"{TYPO}-{flag}", self._messages_4805())


class TestFixedRecipientsRefuseInvalidAddress4805(_SettingsAddresses4805):
    def test_a_new_typo_is_refused_and_names_the_notification(self):
        doc = frappe.get_single(CONFIG)
        row = self._row_4805(doc)
        row.fixed_recipients = f"{GOOD}, {TYPO}"
        with self.assertRaises(frappe.ValidationError) as refused:
            doc.save()
        for text in (TYPO, "Fixed Recipients", row.label):
            self.assertIn(text, str(refused.exception))

    def test_html_in_the_name_of_a_notification_is_escaped(self):
        doc = frappe.get_single(CONFIG)
        row = self._row_4805(doc)
        row.label, row.fixed_recipients = "<img src=x>4805", TYPO
        with self.assertRaises(frappe.ValidationError) as refused:
            doc.save()
        self.assertIn("&lt;img src=x&gt;4805", str(refused.exception))
        self.assertNotIn("<img", str(refused.exception))

    def test_a_typo_in_a_new_row_is_refused(self):
        doc = frappe.get_single(CONFIG)
        doc.append(
            "notification_types",
            {"notification_key": "new_4805", "label": "New 4805", "category": "Admin", "fixed_recipients": TYPO},
        )
        with self.assertRaisesRegex(frappe.ValidationError, TYPO):
            doc.save()

    def test_a_stored_typo_does_not_block_another_row_or_field(self):
        self._store_row_4805(fixed_recipients=TYPO)
        doc = frappe.get_single(CONFIG)
        doc.pause_reason = "holiday 4805"
        self._row_4805(doc).cooldown_minutes = 45
        other = next(row for row in doc.notification_types if row.notification_key != KEY)
        other.fixed_recipients = OTHER
        frappe.clear_messages()
        doc.save()
        stored = frappe.get_doc(CONFIG)
        self.assertEqual(self._row_4805(stored).cooldown_minutes, 45)
        self.assertEqual(self._row_4805(stored).fixed_recipients, TYPO)
        self.assertIn(TYPO, self._messages_4805())

    def test_roles_document_fields_and_user_names_are_not_checked(self):
        doc = frappe.get_single(CONFIG)
        doc.staff_alert_uncounted_users = "Administrator, shared-4805"
        row = self._row_4805(doc)
        # A recipient there may also be a user name (notification_helpers), and only these are no address.
        row.fixed_recipients = f"Administrator, {GOOD}"
        row.recipient_roles, row.recipient_field = "System Manager, Verenigingen Staff", "member.email"
        doc.save()
        stored = self._row_4805(frappe.get_doc(CONFIG))
        self.assertEqual(stored.fixed_recipients, f"Administrator, {GOOD}")
        self.assertEqual(stored.recipient_roles, "System Manager, Verenigingen Staff")
        self.assertEqual(stored.recipient_field, "member.email")


class TestEveryReaderTakesOneAddressPerLine4805(_SettingsAddresses4805):
    def test_readers(self):
        self._check_readers_4805(f"{GOOD}\n {OTHER} \r\n\n", [GOOD, OTHER])

    def test_a_stored_stray_quote_does_not_lose_the_others(self):
        self._check_readers_4805(f'{GOOD}, {OTHER}, "c', [GOOD, OTHER, '"c'])

    def _check_readers_4805(self, typed, expected):
        for doctype, field, _label, _other in FIELDS:
            frappe.db.set_single_value(doctype, field, typed)
        self._store_row_4805(recipient_policy="Fixed", fixed_recipients=typed)
        service, config = get_email_configuration_service(), frappe.get_single(CONFIG)
        readers = {
            "fixed recipients": lambda: service.get_recipients_for_notification(KEY),
            "admin": lambda: config.get_recipients_for_category("Admin"),
            "system": lambda: config.get_recipients_for_category("System"),
            "financial": lambda: config.get_recipients_for_category("Payment"),
            "direct debit alert": lambda: SEPAXMLAdapter()._get_financial_admin_emails(),
            "stuck schedules": lambda: get_notification_recipients("stuck_schedule_notification_emails"),
            "payments settings": _payments_settings_recipients,
            "sepa config": lambda: SEPAConfigManager().get_notification_config({"financial_admin_emails": typed})[
                "admin_emails"
            ],
        }
        for name, read in readers.items():
            with self.subTest(reader=name):
                recipients = read()
                self.assertEqual(recipients, expected)
                self.assertEqual(EmailService._split_invalid_addresses(recipients)[0], [GOOD, OTHER])

    def test_summary_of_manually_created_dues_schedules(self):
        """Reads the settings itself when nobody else is configured."""
        creator = "verenigingen.services.billing.dues_schedule_auto_creator"
        for doctype, field in (
            (SETTINGS, "stuck_schedule_notification_emails"),
            (PAYMENTS, "financial_admin_emails"),
        ):
            with self.subTest(field=field):
                frappe.db.set_single_value(doctype, field, f"{GOOD}\n{OTHER}")
                # Mock justified: "no role holder" is a state of the site, and the mail itself is not under test.
                with (
                    patch(f"{creator}.resolve_admin_recipients", return_value=[]),
                    patch.object(EmailService, "send_templated_email") as templated,
                    patch.object(EmailService, "send_simple_email") as simple,
                ):
                    _send_summary_email({"total_members": 1, "created_count": 1, "error_count": 0})
                (call,) = templated.call_args_list + simple.call_args_list
                self.assertEqual(call.kwargs["recipients"], [GOOD, OTHER])
                frappe.db.set_single_value(doctype, field, "")
