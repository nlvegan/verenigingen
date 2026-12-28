"""#4779: an unsubscribe counts for the address, however it or the recipient is spelled.

MariaDB finds the Email Unsubscribe row whatever the capitals, but our filter and ``frappe.sendmail`` then
compared the stored spelling with the recipient's in Python, so the mail went out.

Real sends and real Email Queue rows, never committed; the addresses are in the reserved ``.test`` TLD.
"""

from unittest.mock import patch

import frappe

from verenigingen.services.communication.email_configuration_service import get_email_configuration_service
from verenigingen.services.communication.email_service import get_email_service
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.notification_state import own_notification_keys, queued_mail_count
from verenigingen.tests.utils.reminder_mail_state import configure_notification_key, ensure_outgoing_email_account

KEY = "payment_reminder_urgent"
REFERENCE = {"reference_doctype": "User", "reference_name": "Administrator"}


class TestUnsubscribeSpelling4779(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self._addresses_4779 = []
        self.addCleanup(self._clear_cooldowns_4779)
        ensure_outgoing_email_account(self)
        self.addCleanup(frappe.db.rollback)  # before the account cleanup, which commits
        own_notification_keys(self, KEY)
        configure_notification_key(KEY, enabled=1, cooldown_minutes=60)
        self.other = self._spellings_4779()[0]

    def _spellings_4779(self):
        """The same address in lower case and as a member may have typed it."""
        lower = f"name.4779.{frappe.generate_hash(length=10).lower()}@spelling-4779.test"
        self._addresses_4779.append(lower)
        return lower, lower.replace("name", "Name").replace("spelling", "Spelling")

    def _clear_cooldowns_4779(self):
        for address in self._addresses_4779:
            get_email_configuration_service().clear_cooldown(KEY, address)

    def _respect_preferences_4779(self, value):
        frappe.db.set_single_value("Verenigingen Email Configuration", "respect_user_preferences", value)

    def _unsubscribe_4779(self, address, **scope):
        frappe.get_doc(
            {"doctype": "Email Unsubscribe", "email": address, **(scope or {"global_unsubscribe": 1})}
        ).insert()

    def _send_4779(self, *recipients, **options):
        return get_email_service().send_simple_email(
            recipients=list(recipients), subject="Spelling 4779", message="<p>body</p>", **options
        )

    def _for_each_case_4779(self, check):
        """``check(unsubscribed spelling, mailed spelling)`` both ways, with our own filter on and off."""
        for respect in (1, 0):
            for lower_is_stored in (True, False):
                lower, typed = self._spellings_4779()
                stored, mailed = (lower, typed) if lower_is_stored else (typed, lower)
                with self.subTest(respect_user_preferences=respect, stored=stored, mailed=mailed):
                    self._respect_preferences_4779(respect)
                    check(stored, mailed)

    def test_unsubscribe_stops_mail_to_another_spelling(self):
        def check(stored, mailed):
            self._unsubscribe_4779(stored)
            result = self._send_4779(mailed, notification_key=KEY)
            self.assertTrue(result.success, "an opt-out is a skip, not a failure")
            self.assertTrue(result.skip_reason, f"claims a mail: {result.data}")
            self.assertEqual(queued_mail_count(mailed), 0)  # the count ignores case as well
            self.assertTrue(get_email_configuration_service().check_cooldown(KEY, mailed))

        self._for_each_case_4779(check)

    def test_unsubscribe_for_one_reference_stops_only_that_mail(self):
        def check(stored, mailed):
            self._unsubscribe_4779(stored, **REFERENCE)
            self.assertTrue(self._send_4779(mailed, **REFERENCE).skip_reason)
            self.assertEqual(queued_mail_count(mailed), 0)
            self.assertTrue(self._send_4779(mailed).data.get("queued"), "control: another mail")

        self._for_each_case_4779(check)

    def test_others_are_mailed_and_only_they_get_the_cooldown(self):
        def check(stored, mailed):
            other = self._spellings_4779()[1]
            self._unsubscribe_4779(stored)
            result = self._send_4779(mailed, other, notification_key=KEY)
            self.assertEqual(result.data.get("recipients_count"), 1, result.data)
            self.assertEqual(queued_mail_count(mailed), 0)
            self.assertEqual(queued_mail_count(other), 1)
            may_send = get_email_configuration_service().check_cooldown
            self.assertTrue(may_send(KEY, mailed))
            self.assertFalse(may_send(KEY, other))
            self.assertFalse(may_send(KEY, other.lower()), "the cooldown key is lower case")

        self._for_each_case_4779(check)

    def test_unsubscribed_copy_is_dropped(self):
        def check(stored, mailed):
            for field in ("cc", "bcc"):
                to = self._spellings_4779()[0]
                if field == "cc":
                    self._unsubscribe_4779(stored)
                self.assertTrue(self._send_4779(to, **{field: [mailed]}).data.get("queued"))
                self.assertEqual(queued_mail_count(to), 1)
                self.assertEqual(queued_mail_count(mailed), 0, field)

        self._for_each_case_4779(check)

    def test_recipient_with_a_display_name(self):
        def check(stored, mailed):
            self._unsubscribe_4779(stored)
            self.assertTrue(self._send_4779(f"Jan Jansen <{mailed}>").skip_reason)
            self.assertFalse(
                frappe.db.count("Email Queue Recipient", {"recipient": ["like", f"%{mailed}%"]}), mailed
            )

        self._for_each_case_4779(check)

    def test_large_list_queued_by_a_job_leaves_out_another_spelling(self):
        def check(stored, mailed):
            self._unsubscribe_4779(stored)
            many = [self._spellings_4779()[1] for _ in range(101)]
            with patch("frappe.enqueue") as enqueue:
                result = self._send_4779(*many, mailed)
            self.assertEqual(sorted(enqueue.call_args.kwargs["final_recipients"]), sorted(many))
            self.assertEqual(result.data.get("recipients_count"), 101)

        self._for_each_case_4779(check)

    def test_user_flag_stops_mail_to_another_spelling(self):
        """Frappe stores a User's address in lower case; the Member keeps what was typed."""
        lower, typed = self._spellings_4779()
        user = self.create_test_user(lower)
        frappe.db.set_value("User", user.name, "unsubscribed", 1)
        keep = get_email_configuration_service().filter_recipients_by_preferences
        self._respect_preferences_4779(1)
        self.assertEqual(keep([typed, f"Jan <{typed}>", self.other]), [self.other])
        self.assertTrue(self._send_4779(f"Jan <{typed}>").skip_reason)

    def test_own_filter_matches_another_spelling_by_itself(self):
        """The sends above would pass on the step before ``frappe.sendmail`` alone."""
        self._respect_preferences_4779(1)
        keep = get_email_configuration_service().filter_recipients_by_preferences
        for scope in ({}, REFERENCE):
            lower, typed = self._spellings_4779()
            self._unsubscribe_4779(typed, **scope)
            with self.subTest(scope=scope):
                self.assertEqual(keep([lower, f"Jan <{lower}>", self.other], **scope), [self.other])

    def test_only_case_is_ignored(self):
        """The database finds e for é too; that is someone else's address."""
        lower, _typed = self._spellings_4779()
        accented = lower.replace("name", "námé")
        self._unsubscribe_4779(accented)
        self.assertTrue(
            frappe.db.exists("Email Unsubscribe", {"email": lower}), "control: the collation does merge them"
        )
        for respect in (1, 0):
            with self.subTest(respect_user_preferences=respect):
                self._respect_preferences_4779(respect)
                self.assertTrue(self._send_4779(lower).data.get("queued"))
