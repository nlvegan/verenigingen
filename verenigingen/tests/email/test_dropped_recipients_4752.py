"""#4752: EmailService must not claim a mail, or start a cooldown, for an address Frappe dropped.

``frappe.sendmail`` leaves out unsubscribed and ``.invalid`` addresses without raising. With nobody left it
returns ``[]`` and queues nothing. It returns the same ``[]`` when any address of the mail is invalid, then
also for the valid recipients (EmailService leaves those out first, #4778; not an invalid sender). ``None``
is different: more than 100 recipients, a job queues the mails.

Real sends and real Email Queue rows, never committed; the addresses are in the reserved ``.test`` TLD.
"""

from unittest.mock import patch

import frappe
from frappe.email.doctype.email_queue.email_queue import QueueBuilder

from verenigingen.services.communication.email_configuration_service import get_email_configuration_service
from verenigingen.services.communication.email_service import get_email_service
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.notification_state import own_notification_keys, queued_mail_count
from verenigingen.tests.utils.reminder_mail_state import configure_notification_key, ensure_outgoing_email_account

KEY = "payment_reminder_urgent"


class TestDroppedRecipients4752(VereningingenTestCase):
    @classmethod
    def setUpClass(cls):
        # The harness lets ``.invalid`` addresses through (#3823); these tests need Frappe's own rule back.
        frappes_own = QueueBuilder.get_unsubscribed_user_emails
        super().setUpClass()
        cls.enterClassContext(patch.object(QueueBuilder, "get_unsubscribed_user_emails", frappes_own))

    def setUp(self):
        super().setUp()
        self._addresses_4752 = []
        self.addCleanup(self._clear_cooldowns_4752)
        ensure_outgoing_email_account(self)
        self.addCleanup(frappe.db.rollback)  # before the account cleanup, which commits
        own_notification_keys(self, KEY)
        configure_notification_key(KEY, enabled=1, cooldown_minutes=60)
        self.valid = self._address_4752()

    def _address_4752(self, domain="dropped-4752.test"):
        address = f"dropped.4752.{frappe.generate_hash(length=10)}@{domain}"
        self._addresses_4752.append(address)
        return address

    def _unsubscribed_4752(self):
        address = self._address_4752()
        frappe.get_doc({"doctype": "Email Unsubscribe", "email": address, "global_unsubscribe": 1}).insert()
        return address

    def _clear_cooldowns_4752(self):
        for address in self._addresses_4752:
            get_email_configuration_service().clear_cooldown(KEY, address)

    def _send_4752(self, *recipients, **options):
        return get_email_service().send_simple_email(
            recipients=list(recipients),
            subject="Dropped 4752",
            message="<p>body</p>",
            notification_key=KEY,
            **options,
        )

    def _send_template_4752(self, *recipients):
        template = {"subject": "Dropped 4752", "content": "<p>body</p>"}
        with patch.object(get_email_service(), "_get_template", return_value=template):
            return get_email_service().send_templated_email(
                template_name="dropped-4752", recipients=list(recipients), notification_key=KEY
            )

    def _in_cooldown_4752(self, address):
        return not get_email_configuration_service().check_cooldown(KEY, address)

    def _assert_skipped_4752(self, result, address):
        self.assertTrue(result.success, "an address Frappe drops on purpose is a skip, like our own opt-out")
        self.assertTrue(result.skip_reason, f"claims a mail: {result.data}")
        self.assertFalse(result.data.get("queued"))
        # alert_manager takes a reason with "cooldown" for the normal rate limit and stays silent.
        self.assertNotIn("cooldown", result.skip_reason)
        self.assertEqual(queued_mail_count(address), 0)
        self.assertFalse(self._in_cooldown_4752(address))

    # -- nobody left -------------------------------------------------------------------------

    def test_reserved_invalid_address_is_skipped_without_a_cooldown(self):
        address = self._address_4752("dropped-4752.invalid")
        self._assert_skipped_4752(self._send_4752(address), address)

    def test_address_unsubscribed_in_frappe_is_skipped_without_a_cooldown(self):
        """With "respect user preferences" off our own filter lets it through; Frappe still drops it."""
        frappe.db.set_single_value("Verenigingen Email Configuration", "respect_user_preferences", 0)
        address = self._unsubscribed_4752()
        self._assert_skipped_4752(self._send_4752(address), address)

        frappe.db.delete("Email Unsubscribe", {"email": address})
        self.assertTrue(self._send_4752(address).data.get("queued"), "the next mail was held back")
        self.assertEqual(queued_mail_count(address), 1)

    def test_address_unsubscribed_for_the_reference_only_is_skipped(self):
        """Frappe matches the mail's own reference; without it the skip would look like an invalid address."""
        frappe.db.set_single_value("Verenigingen Email Configuration", "respect_user_preferences", 0)
        reference = {"reference_doctype": "User", "reference_name": "Administrator"}
        address = self._address_4752()
        frappe.get_doc({"doctype": "Email Unsubscribe", "email": address, **reference}).insert()
        self._assert_skipped_4752(self._send_4752(address, **reference), address)
        self.assertTrue(self._send_4752(address).data.get("queued"), "control: only for that reference")

    def test_templated_send_passes_the_skip_on(self):
        address = self._address_4752("dropped-4752.invalid")
        self._assert_skipped_4752(self._send_template_4752(address), address)

    def test_reason_does_not_speak_for_a_recipient_in_cooldown(self):
        """That one is held back by the cooldown and is mailed again later."""
        dropped = self._address_4752("dropped-4752.invalid")
        self.assertTrue(self._send_4752(self.valid).data.get("queued"))
        result = self._send_4752(self.valid, dropped)
        self._assert_skipped_4752(result, dropped)
        self.assertIn("remaining recipients", result.skip_reason)

    # -- an invalid address: Frappe refuses the whole mail ------------------------------------

    def test_invalid_address_is_a_failure_without_a_cooldown(self):
        """Also as the sender: nobody opted out, a mail was lost. Next to a valid recipient: see #4778."""
        for name, recipients, options in (
            ("sole recipient", ["not-an-address-4752"], {}),
            ("next to a dropped one", ["not-an-address-4752", "x@dropped-4752.invalid"], {}),
            ("and a valid cc", ["not-an-address-4752", "x@dropped-4752.invalid"], {"cc": [self.valid]}),
            ("sender", [self.valid], {"sender": "not-a-sender-4752"}),
        ):
            with self.subTest(name):
                self.expectErrorLog("Invalid email address")  # Frappe's own
                result = self._send_4752(*recipients, **options)
                self.assertFalse(result.success, result.data)
                self.assertIn("invalid", result.error_message.lower())
                self.assertEqual(queued_mail_count(self.valid), 0)
                for recipient in recipients:
                    self.assertFalse(self._in_cooldown_4752(recipient), recipient)
        self.assertTrue(self._send_4752(self.valid).data.get("queued"), "control: the address itself works")

    def test_invalid_copy_does_not_turn_a_skip_into_a_failure(self):
        """The mail's own recipient is dropped on purpose; nobody lost a mail over the copy (#4778)."""
        for field in ("cc", "bcc"):
            with self.subTest(field):
                self.expectErrorLog("Invalid email address")
                address = self._address_4752("dropped-4752.invalid")
                self._assert_skipped_4752(self._send_4752(address, **{field: ["not-an-address-4752"]}), address)

    # -- some dropped ------------------------------------------------------------------------

    def test_only_recipients_with_a_queue_row_get_a_cooldown(self):
        dropped = self._address_4752("dropped-4752.invalid")
        padded = f" {self._address_4752()} "  # Frappe strips it in the row
        mixed_case = self._address_4752().replace("dropped", "Dropped")  # the row keeps the case
        result = self._send_4752(self.valid, dropped, padded, mixed_case)
        self.assertTrue(result.data.get("queued"))
        self.assertIn("3 recipient(s)", result.data["message"])
        self.assertTrue(self._in_cooldown_4752(self.valid))
        self.assertTrue(self._in_cooldown_4752(padded))
        self.assertTrue(self._in_cooldown_4752(mixed_case))
        self.assertFalse(self._in_cooldown_4752(dropped))

    def test_templated_send_counts_only_the_recipients_really_queued(self):
        result = self._send_template_4752(self.valid, self._address_4752("dropped-4752.invalid"))
        self.assertTrue(result.data.get("queued"))
        self.assertEqual(result.data["recipients_count"], 1)

    def test_empty_entry_in_the_list_does_not_turn_a_queued_mail_into_a_failure(self):
        frappe.db.set_single_value("Verenigingen Email Configuration", "respect_user_preferences", 0)
        with patch.object(get_email_configuration_service(), "check_cooldown", return_value=True):
            result = self._send_4752(None, self.valid)
        self.assertTrue(result.success, result.error_message)
        self.assertEqual(queued_mail_count(self.valid), 1)
        self.assertTrue(self._in_cooldown_4752(self.valid))

    def test_large_list_queued_by_a_job_is_not_a_failure(self):
        """Over 100 recipients sendmail returns None: the job (not run here) makes the rows."""
        dropped = self._address_4752("dropped-4752.invalid")
        many = [self._address_4752() for _ in range(101)]
        with patch("frappe.enqueue") as enqueue:
            result = self._send_4752(*many, dropped)
        self.assertEqual(sorted(enqueue.call_args.kwargs["final_recipients"]), sorted(many))
        self.assertTrue(result.data.get("queued"), result.error_message or result.data)
        self.assertTrue(self._in_cooldown_4752(many[0]))
        self.assertTrue(self._in_cooldown_4752(many[-1]))
        self.assertFalse(self._in_cooldown_4752(dropped))

    def test_muted_emails_are_still_queued(self):
        """Muting stops the sending, not the queueing, so the result must stay a success."""
        with patch.dict(frappe.flags, {"mute_emails": True}):
            result = self._send_4752(self.valid)
        self.assertTrue(result.data.get("queued"), result.error_message or result.data)
        self.assertTrue(self._in_cooldown_4752(self.valid))
