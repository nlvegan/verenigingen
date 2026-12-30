"""send_payment_link must not tell the user a skipped or failed mail was sent (#2178).

EmailService reports a disabled key as success=True with ``skip_reason`` and a missing outgoing
account as success=False. Each test drives the real EmailService (no stubbed result): a control
run with the key enabled queues a mail and shows the green "sent" message; the same call with the
key disabled, or with no usable outgoing account, queues nothing and must not show it.

Probe shortcut, stated: the link is only inserted (never submitted), so no Ponto API is involved;
``redirect_link`` is set directly so ``get_payment_url`` is not needed.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
from verenigingen.setup.notification_registry_setup import ensure_notification_registry_rows
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.notification_state import own_notification_keys, queued_mail_count
from verenigingen.tests.utils.reminder_mail_state import (
    clear_email_cooldowns,
    configure_notification_key,
    ensure_outgoing_email_account,
)
from verenigingen.tests.utils.stock_email_templates import ensure_stock_email_template

PONTO_LINK_KEY = "ponto_payment_link_request"
PONTO_LINK_NO_ACCOUNT = (
    "verenigingen.services.communication.email_service.EmailService._has_active_email_account"
)
PONTO_LINK_RECIPIENT = "pontolinkresult@example.com"
# Clears the method's security tier, reads only members of an own chapter (the test user has none).
PONTO_LINK_NO_MEMBER_ACCESS = "Verenigingen Chapter Board Member"


class TestPontoPaymentLinkMailResult(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        ensure_outgoing_email_account(self)
        ensure_notification_registry_rows()
        ensure_stock_email_template("payment_notification")
        clear_email_cooldowns()
        self.addCleanup(clear_email_cooldowns)
        own_notification_keys(self, PONTO_LINK_KEY)

    def _ponto_link_doc(self, member=None):
        link = frappe.new_doc("Ponto Payment Link")
        link.payment_type = "One-Time"
        link.amount = 25.0
        link.currency = "EUR"
        link.description = "Mail result"
        link.creditor_name = "Test Association"
        link.creditor_iban = "NL91ABNA0417164300"
        link.member = member
        link.insert()
        link.redirect_link = "https://myponto.example/authorize/abc"
        return link

    def _ponto_link_messages(self, link):
        before = len(frappe.local.message_log)
        link.send_payment_link(email=PONTO_LINK_RECIPIENT)
        return [str(m) for m in frappe.local.message_log[before:]]

    def _ponto_link_refusal(self, link):
        """The user-facing refusal text; it must not be the green "sent" message."""
        before = len(frappe.local.message_log)
        with self.assertRaises(frappe.ValidationError) as cm:
            link.send_payment_link(email=PONTO_LINK_RECIPIENT)
        logged = [str(m) for m in frappe.local.message_log[before:]]
        self.assertFalse(any("Payment link sent to" in m for m in logged), logged)
        return str(cm.exception)

    def test_queued_mail_is_reported_sent(self):
        link = self._ponto_link_doc()
        before = queued_mail_count(PONTO_LINK_RECIPIENT)
        messages = self._ponto_link_messages(link)
        self.assertEqual(queued_mail_count(PONTO_LINK_RECIPIENT), before + 1, "control: mail must go out")
        self.assertTrue(any("Payment link sent to" in m for m in messages), messages)

    def test_skipped_mail_is_not_reported_sent(self):
        link = self._ponto_link_doc()
        configure_notification_key(PONTO_LINK_KEY, 0, 0)
        before = queued_mail_count(PONTO_LINK_RECIPIENT)
        refusal = self._ponto_link_refusal(link)
        self.assertEqual(queued_mail_count(PONTO_LINK_RECIPIENT), before)
        self.assertIn("not sent", refusal)

    def test_failed_mail_is_not_reported_sent(self):
        link = self._ponto_link_doc()
        # Mock justified: infrastructure absence (no usable outgoing Email Account).
        with patch(PONTO_LINK_NO_ACCOUNT, return_value=False):
            refusal = self._ponto_link_refusal(link)
        self.assertIn("not sent", refusal)

    def test_link_without_address_goes_to_the_member(self):
        """No ``email`` argument: the mail goes to the address on the link's member (#4865)."""
        member = self.create_test_member()
        self.assertTrue(member.email, "control: the fixture member must carry an address")
        link = self._ponto_link_doc(member=member.name)
        before = queued_mail_count(member.email)
        mark = len(frappe.local.message_log)
        link.send_payment_link()
        self.assertEqual(queued_mail_count(member.email), before + 1)
        messages = [str(m) for m in frappe.local.message_log[mark:]]
        self.assertTrue(any(f"Payment link sent to {member.email}" in m for m in messages), messages)

    def _ponto_link_no_address_refusal(self, link):
        """Refusal text and the messages it logged, for a call without an address."""
        mark = len(frappe.local.message_log)
        with self.assertRaises(frappe.ValidationError) as cm:
            link.send_payment_link()
        # __frappe_exc_id is a per-message random id, not part of what the caller is told
        logged = [
            str({k: v for k, v in dict(m).items() if k != "__frappe_exc_id"})
            for m in frappe.local.message_log[mark:]
        ]
        return str(cm.exception), logged

    def _ponto_link_user(self, tag, profile):
        """A user holding the role profile ``profile`` (the method's tier is profile-granted)."""
        email = f"pontolink.{tag}.{frappe.generate_hash(length=6)}@example.com"
        self.create_test_user(email, [profile])
        grant_matching_role_profiles(email, [profile])
        return email

    def test_member_of_the_stored_link_is_the_one_used(self):
        """A member that is only on the in-memory document is not looked up."""
        member = self.create_test_member()
        before = queued_mail_count(member.email)

        stored_without = self._ponto_link_doc()
        stored_without.member = member.name
        refusal, _logged = self._ponto_link_no_address_refusal(stored_without)
        self.assertIn("No email address provided", refusal)

        # control row: the newest stored link does carry the member, for a nameless lookup to find
        self._ponto_link_doc(member=member.name)
        unsaved = frappe.new_doc("Ponto Payment Link")
        unsaved.member = member.name
        unsaved.redirect_link = "https://myponto.example/authorize/abc"
        refusal, _logged = self._ponto_link_no_address_refusal(unsaved)
        self.assertIn("No email address provided", refusal)
        self.assertEqual(queued_mail_count(member.email), before)

    def test_member_address_needs_read_access_to_the_member(self):
        """Without read access to the member the call is refused as if no address were known.

        Probe shortcut, stated: the "unknown member" row is written with ``db_set`` (a Link
        cannot be saved pointing at a missing row).
        """
        member = self.create_test_member()
        with_member = self._ponto_link_doc(member=member.name).name
        dangling = self._ponto_link_doc()
        dangling.db_set("member", "PONTO-LINK-NO-SUCH-MEMBER", update_modified=False)
        before = queued_mail_count(member.email)

        with self.as_user(self._ponto_link_user("board", PONTO_LINK_NO_MEMBER_ACCESS)):
            self.assertFalse(frappe.has_permission("Member", "read", doc=member.name))
            forbidden = self._ponto_link_no_address_refusal(frappe.get_doc("Ponto Payment Link", with_member))
            unknown = self._ponto_link_no_address_refusal(frappe.get_doc("Ponto Payment Link", dangling.name))

        self.assertIn("No email address provided", forbidden[0])
        self.assertEqual(forbidden, unknown)
        self.assertFalse(any(member.email in m for m in forbidden[1]), forbidden[1])
        self.assertEqual(queued_mail_count(member.email), before)

    def test_caller_without_member_access_can_still_name_an_address(self):
        member = self.create_test_member()
        link_name = self._ponto_link_doc(member=member.name).name
        before = queued_mail_count(PONTO_LINK_RECIPIENT)
        with self.as_user(self._ponto_link_user("explicit", PONTO_LINK_NO_MEMBER_ACCESS)):
            link = frappe.get_doc("Ponto Payment Link", link_name)
            link.redirect_link = "https://myponto.example/authorize/abc"
            messages = self._ponto_link_messages(link)
        self.assertEqual(queued_mail_count(PONTO_LINK_RECIPIENT), before + 1)
        self.assertTrue(any(f"Payment link sent to {PONTO_LINK_RECIPIENT}" in m for m in messages), messages)

    def test_caller_with_member_access_reaches_the_member(self):
        member = self.create_test_member()
        link_name = self._ponto_link_doc(member=member.name).name
        before = queued_mail_count(member.email)
        with self.as_user(self._ponto_link_user("staff", "Verenigingen Staff")):
            self.assertTrue(frappe.has_permission("Member", "read", doc=member.name))
            link = frappe.get_doc("Ponto Payment Link", link_name)
            link.redirect_link = "https://myponto.example/authorize/abc"
            mark = len(frappe.local.message_log)
            link.send_payment_link()
            messages = [str(m) for m in frappe.local.message_log[mark:]]
        self.assertEqual(queued_mail_count(member.email), before + 1)
        self.assertTrue(any(f"Payment link sent to {member.email}" in m for m in messages), messages)
