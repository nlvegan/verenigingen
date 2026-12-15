"""#2350 follow-ups (maintainer rulings, 2026-12-02).

(1) Call sites escape typed text into a Notification Log subject, because Frappe renders that subject
unescaped (bell, mail body). Frappe's ``send_notification_email`` then builds the plain-text Subject HEADER
with ``strip_html(doc.subject)``, which does not decode entities, so staff read ``Jong &amp; Student``.
The header is plain text, so ``make_email_body_message`` (Frappe's hook for editing the message before it
is sent) decodes the entities there and nowhere else: the stored log subject and the HTML body stay escaped.

(2) ``AnalyticsAlertRule.send_notifications`` puts ``rule_name`` (staff-typed) in a Notification Log
subject, so it is escaped at that call site like the others.

Probe shortcut, stated: this bench's Frappe (16.55.2) lists ``Alert`` in ``notification_skip_email_types``, so
an Alert-type log sends NO mail here and the real senders (all Alert) never reach the Subject path. The Subject
tests therefore insert the log with type ``Mention`` through the real ``create_system_notification``; every
other step (Notification Log insert, ``send_notification_email``, ``frappe.sendmail``, message build) is
Frappe's own, and the built message is read back from the Email Queue row. A Frappe without the
skip list mails Alert logs through the same code.
"""

import email
from email import policy

import frappe
from frappe.utils import escape_html

from verenigingen.tests.utils.base import VereningingenUnitTestCase
from verenigingen.utils.notification_helpers import create_system_notification

MARKUP = 'Zz <b>bold</b> & "q"'


class _MailCase(VereningingenUnitTestCase):
    def setUp(self):
        super().setUp()
        self.staff = self.create_test_user(
            f"subj.decode.{frappe.generate_hash(length=8).lower()}@example.org", roles=["System Manager"]
        )

    def create_test_user(self, email_address, roles=None, password="test123"):
        super().create_test_user(email_address, roles=roles, password=password)
        return email_address

    def _sent_message(self):
        """The message Frappe queued for the staff user (Email Queue holds the built MIME message)."""
        parents = frappe.get_all("Email Queue Recipient", {"recipient": self.staff}, pluck="parent")
        self.assertEqual(len(parents), 1, "control: exactly one notification email was queued")
        raw = frappe.db.get_value("Email Queue", parents[0], "message")
        return email.message_from_string(raw, policy=policy.default)

    def _html_body(self, message):
        return message.get_body(preferencelist=("html",)).get_content()

    def _log_subject(self):
        [subject] = frappe.get_all("Notification Log", {"for_user": self.staff}, pluck="subject")
        return subject

    def _notify(self, subject):
        result = create_system_notification(
            [self.staff],
            subject,
            "<p>x</p>",
            notification_type="Mention",
            document_type="User",
            document_name=self.staff,
        )
        self.assertEqual(result["notifications_created"], 1, result)


class TestSubjectHeaderIsDecoded(_MailCase):
    def test_the_header_reads_the_typed_characters(self):
        self._notify(f"Application form {escape_html(MARKUP)} cannot be used")
        self.assertEqual(
            self._sent_message()["Subject"], 'Application form Zz <b>bold</b> & "q" cannot be used'
        )

    def test_the_decoded_text_appears_only_in_the_header(self):
        subject = f"Application form {escape_html(MARKUP)} cannot be used"
        self._notify(subject)
        self.assertEqual(self._log_subject(), subject, "the stored log subject stays escaped")
        html = self._html_body(self._sent_message())
        self.assertNotIn("<b>bold</b>", html, "no live markup in the mail HTML body")
        self.assertIn("&lt;b&gt;bold&lt;/b&gt;", html, "control: the body still shows the text, escaped")

    def test_an_ordinary_subject_is_unchanged(self):
        self._notify("Gewoon onderwerp")
        self.assertEqual(self._sent_message()["Subject"], "Gewoon onderwerp")

    def test_a_literal_entity_is_decoded_once_not_twice(self):
        """The typed text ``&amp;`` is escaped to ``&amp;amp;`` and must read ``&amp;`` again."""
        self._notify(f"Form {escape_html('&amp;')}")
        self.assertEqual(self._sent_message()["Subject"], "Form &amp;")

    def test_a_subject_with_a_bare_ampersand_word_is_untouched(self):
        """Not an entity: ``AT&T`` and ``&copy`` (no semicolon) are left as typed."""
        self._notify("AT&T &copy R&D")
        self.assertEqual(self._sent_message()["Subject"], "AT&T &copy R&D")


class TestAnalyticsRuleNameIsEscapedInTheSubject(_MailCase):
    def _rule(self, rule_name):
        rule = frappe.get_doc(
            {
                "doctype": "Analytics Alert Rule",
                "rule_name": rule_name,
                "alert_type": "Threshold",
                "metric": "Total Members",
                "condition": "Greater Than",
                "threshold_value": 0,
                "check_frequency": "Daily",
                "is_active": 1,
                "send_email": 0,
                "send_system_notification": 1,
            }
        )
        rule.append("alert_recipients", {"recipient": self.staff, "recipient_type": "User"})
        rule.insert()
        self.track_doc("Analytics Alert Rule", rule.name)
        return rule

    def _fire(self, rule):
        rule.send_notifications({"metric": "Total Members", "value": 5, "threshold": 0})
        return frappe.get_all(
            "Notification Log",
            {"for_user": self.staff, "document_name": rule.name},
            ["subject", "email_content"],
        )

    def test_special_characters_in_the_rule_name_are_escaped_in_the_subject(self):
        """The rule's name is its document name, which Frappe refuses if it holds ``<`` or ``>``, so the
        typed characters that can reach the subject are ``&`` and quotes; the escape is the same call."""
        name = f"Jong & Student {frappe.generate_hash(length=6)} \"q\""
        [log] = self._fire(self._rule(name))
        self.assertEqual(log.subject, f"Analytics Alert: {escape_html(name)}")
        self.assertIn("&amp;", log.subject, "control: the fixture really holds a character that escapes")

    def test_an_ordinary_rule_name_is_unchanged(self):
        name = f"Ledenaantal {frappe.generate_hash(length=6)}"
        [log] = self._fire(self._rule(name))
        self.assertEqual(log.subject, f"Analytics Alert: {name}")
