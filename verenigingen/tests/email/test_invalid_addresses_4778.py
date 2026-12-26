"""#4778: one invalid address must not keep a mail from everybody else.

``frappe.sendmail`` refuses the whole mail when any address in it is invalid. EmailService leaves such an
address out, mails the rest, and shows the omission in the result and in one Error Log row per day.

Real sends and real Email Queue rows, never committed; the addresses are in the reserved ``.test`` TLD.
"""

import hashlib

import frappe

from verenigingen.services.communication.email_configuration_service import get_email_configuration_service
from verenigingen.services.communication.email_service import INVALID_ADDRESS_LOG_TITLE, get_email_service
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.notification_state import own_notification_keys, queued_mail_count
from verenigingen.tests.utils.reminder_mail_state import configure_notification_key, ensure_outgoing_email_account

KEY = "payment_reminder_urgent"


class TestInvalidAddresses4778(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self._addresses_4778 = []
        self.addCleanup(self._clear_cooldowns_4778)
        self.expectErrorLog(INVALID_ADDRESS_LOG_TITLE)
        ensure_outgoing_email_account(self)
        self.addCleanup(frappe.db.rollback)  # before the account cleanup, which commits
        own_notification_keys(self, KEY)
        configure_notification_key(KEY, enabled=1, cooldown_minutes=60)
        self.valid = self._address_4778()
        self.invalid = f"no-at-sign-4778-{frappe.generate_hash(length=10)}"

    def _address_4778(self):
        address = f"valid.4778.{frappe.generate_hash(length=10)}@invalid-4778.test"
        self._addresses_4778.append(address)
        return address

    def _clear_cooldowns_4778(self):
        for address in self._addresses_4778:
            get_email_configuration_service().clear_cooldown(KEY, address)

    def _opted_out_4778(self):
        address = self._address_4778()
        frappe.get_doc({"doctype": "Email Unsubscribe", "email": address, "global_unsubscribe": 1}).insert()
        return address

    def _for_both_filters_4778(self, check):
        """``check()`` with our own filter dropping the opted-out address, and with that left to later."""
        for respect in (1, 0):
            with self.subTest(respect_user_preferences=respect):
                frappe.db.set_single_value(
                    "Verenigingen Email Configuration", "respect_user_preferences", respect
                )
                check()

    def _send_4778(self, *recipients, **options):
        options.setdefault("notification_key", KEY)
        return get_email_service().send_simple_email(
            recipients=list(recipients), subject="Invalid 4778", message="<p>body</p>", **options
        )

    def _log_rows_4778(self, address):
        return frappe.get_all(
            "Error Log", filters={"error": ["like", f"%{address}%"]}, fields=["method", "error", "reference_name"]
        )

    def _assert_mailed_4778(self, result, *addresses):
        self.assertTrue(result.success, result.error_message)
        self.assertTrue(result.data.get("queued"), result.data)
        for address in addresses:
            self.assertEqual(queued_mail_count(address), 1, address)

    # -- the rest is mailed, the omission is visible ------------------------------------------

    def test_valid_recipient_is_mailed_and_the_invalid_one_is_reported(self):
        result = self._send_4778(
            self.valid, self.invalid, reference_doctype="User", reference_name="Administrator"
        )
        self._assert_mailed_4778(result, self.valid)
        self.assertEqual(queued_mail_count(self.invalid), 0)
        self.assertEqual(result.data["recipients_count"], 1)
        self.assertIn("1 invalid address(es) left out", result.data["message"])
        self.assertEqual(result.metadata["invalid_recipients"], [self.invalid])

        rows = self._log_rows_4778(self.invalid)
        self.assertEqual([row.method for row in rows], [INVALID_ADDRESS_LOG_TITLE])
        for clue in (KEY, "User Administrator", "Verenigingen Email Configuration"):
            self.assertIn(clue, rows[0].error)
        self.assertNotIn(self.valid, rows[0].error, "the log names more people than it needs to")

    def test_cc_and_bcc_are_treated_the_same(self):
        for field in ("cc", "bcc"):
            for as_string in (False, True):
                with self.subTest(field, as_string=as_string):
                    to, copy, invalid = self._address_4778(), self._address_4778(), f"{self.invalid}-{field}{as_string}"
                    value = f"{copy}, {invalid}" if as_string else [copy, invalid]
                    result = self._send_4778(to, **{field: value})
                    self._assert_mailed_4778(result, to, copy)
                    self.assertEqual(result.metadata["invalid_recipients"], [invalid])
                    self.assertEqual(len(self._log_rows_4778(invalid)), 1)

    def test_addresses_in_one_comma_separated_string_are_judged_one_by_one(self):
        second = self._address_4778()
        named = f'"Jansen, Jan" <{self._address_4778()}>'
        result = self._send_4778(f"{self.valid}, {self.invalid},{second}", named)
        self._assert_mailed_4778(result, self.valid, second)
        self.assertEqual(result.data["recipients_count"], 3)
        self.assertEqual(result.metadata["invalid_recipients"], [self.invalid])

    def test_newlines_separate_addresses_too(self):
        for separator in ("\n", "\r\n", "\r"):
            with self.subTest(repr(separator)):
                first, second = self._address_4778(), self._address_4778()
                result = self._send_4778(separator.join([first, self.invalid, second]))
                self._assert_mailed_4778(result, first, second)
                self.assertEqual(result.metadata["invalid_recipients"], [self.invalid])

    def test_entry_frappe_refuses_in_part_does_not_block_the_rest(self):
        """Not split (the quote is open) and only partly valid, or nothing but a separator."""
        for entry in (f'{self._address_4778()},"', ",", "\n"):
            with self.subTest(repr(entry)):
                valid = self._address_4778()
                result = self._send_4778(valid, entry)
                self._assert_mailed_4778(result, valid)
                self.assertEqual(result.metadata["invalid_recipients"], [entry])

    def test_frappes_standard_users_are_not_reported(self):
        """Frappe does not refuse a mail over them, so there is nothing to correct."""
        result = self._send_4778("Administrator", self.valid)
        self._assert_mailed_4778(result, self.valid)
        self.assertNotIn("invalid_recipients", result.metadata)

    def test_templated_send_passes_the_omission_on(self):
        template = {"subject": "Invalid 4778", "content": "<p>body</p>"}
        service = get_email_service()
        service.template_cache.set("invalid-4778", template)
        self.addCleanup(service.template_cache.evict, "invalid-4778")
        for recipients, success in (([self.valid, self.invalid], True), ([self.invalid], False)):
            with self.subTest(success=success):
                result = service.send_templated_email("invalid-4778", recipients, notification_key=KEY)
                self.assertEqual(result.success, success)
                self.assertEqual(result.metadata["invalid_recipients"], [self.invalid])

    def test_nothing_is_reported_when_every_address_is_valid(self):
        result = self._send_4778(self.valid)
        self._assert_mailed_4778(result, self.valid)
        self.assertNotIn("invalid", result.data["message"])
        self.assertNotIn("invalid_recipients", result.metadata)

    # -- nobody left --------------------------------------------------------------------------

    def test_no_valid_recipient_is_a_failure_also_with_a_valid_cc(self):
        """A copy without the mail's own recipient is not the mail the caller asked for."""
        result = self._send_4778(self.invalid, cc=[self.valid])
        self.assertFalse(result.success, result.data)
        self.assertIn("invalid", result.error_message)
        self.assertNotIn(self.invalid, result.error_message, "callers write the message to other places")
        self.assertEqual(result.metadata["invalid_recipients"], [self.invalid])
        self.assertEqual(queued_mail_count(self.valid), 0)

    def test_invalid_address_next_to_an_opted_out_one_is_a_failure(self):
        frappe.get_doc({"doctype": "Email Unsubscribe", "email": self.valid, "global_unsubscribe": 1}).insert()
        for respect in (1, 0):  # our own filter drops the address, or Frappe does
            with self.subTest(respect_user_preferences=respect):
                frappe.db.set_single_value(
                    "Verenigingen Email Configuration", "respect_user_preferences", respect
                )
                result = self._send_4778(self.valid, self.invalid)
                self.assertFalse(result.success, result.data)
                self.assertEqual(queued_mail_count(self.valid), 0)

    def test_copy_is_not_sent_without_the_mails_own_recipient(self):
        def check():
            opted_out, copy = self._opted_out_4778(), self._address_4778()
            result = self._send_4778(opted_out, self.invalid, cc=[copy])
            self.assertFalse(result.success, result.data)
            self.assertEqual(result.metadata["invalid_recipients"], [self.invalid])
            self.assertTrue(self._send_4778(opted_out, bcc=[copy]).skip_reason, "nobody invalid: a skip")
            self.assertEqual(queued_mail_count(copy), 0)

        self._for_both_filters_4778(check)

    def test_invalid_copy_does_not_turn_an_opt_out_into_a_failure(self):
        def check():
            for field in ("cc", "bcc"):
                result = self._send_4778(self._opted_out_4778(), **{field: [self.invalid]})
                self.assertTrue(result.skip_reason, result.error_message)
                self.assertEqual(result.metadata["invalid_recipients"], [self.invalid])

        self._for_both_filters_4778(check)

    def test_repeat_within_the_cooldown_is_a_skip_not_a_failure(self):
        """The valid recipient has the mail already; an alert that fails on every repeat would flood."""
        self._assert_mailed_4778(self._send_4778(self.valid, self.invalid), self.valid)
        result = self._send_4778(self.valid, self.invalid)
        self.assertEqual(result.skip_reason, "All recipients in cooldown")
        self.assertEqual(result.metadata["invalid_recipients"], [self.invalid])
        self.assertEqual(queued_mail_count(self.valid), 1)

        opted_out = self._address_4778()
        frappe.get_doc({"doctype": "Email Unsubscribe", "email": opted_out, "global_unsubscribe": 1}).insert()
        for respect in (1, 0):
            with self.subTest("next to an opted-out one", respect_user_preferences=respect):
                frappe.db.set_single_value(
                    "Verenigingen Email Configuration", "respect_user_preferences", respect
                )
                self.assertTrue(self._send_4778(self.valid, self.invalid, opted_out).skip_reason)

    # -- no flood -----------------------------------------------------------------------------

    def test_repeats_report_an_address_once_per_notification(self):
        """The error rate alert counts Error Log rows and is itself sent through EmailService."""
        for _ in range(4):
            self._assert_mailed_4778(self._send_4778(self._address_4778(), self.invalid, bypass_cooldown=True))
            self.assertFalse(self._send_4778(self.invalid).success)
        self.assertEqual(len(self._log_rows_4778(self.invalid)), 1)

        # Another notification takes its recipients from elsewhere: a second place to correct.
        self._send_4778(self.valid, self.invalid, notification_key=None)
        self.assertEqual(len(self._log_rows_4778(self.invalid)), 2)

    def test_address_is_reported_again_after_a_day(self):
        self.assertFalse(self._send_4778(self.invalid).success)
        digest = hashlib.sha256(self.invalid.lower().encode()).hexdigest()[:12]
        ttl = frappe.cache.ttl(frappe.cache.make_key(f"invalid_email_address:{KEY}:{digest}"))
        self.assertTrue(86400 - 600 < ttl <= 86400, ttl)

    def test_disabled_notification_reports_nothing(self):
        configure_notification_key(KEY, enabled=0, cooldown_minutes=60)
        self.assertTrue(self._send_4778(self.valid, self.invalid).skip_reason)
        self.assertEqual(self._log_rows_4778(self.invalid), [])
