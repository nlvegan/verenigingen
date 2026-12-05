"""#2350 (ruling 2026-12-01, option B): typed text is escaped at the CALL SITE that puts it in a
Notification Log subject, never inside ``create_system_notification``.

Frappe renders the subject unescaped (bell dropdown, ``<p>{{ body_content }}</p>`` in the mail), so a
Door title of ``<a href=...>`` would reach staff as a live link. The tests drive the real senders and read
the stored Notification Log back; nothing is injected. Controls: an ordinary value is stored unchanged, and
``create_system_notification`` itself does not escape (``membership_adjustment`` already escapes
``Member.full_name`` and a second escape there would show ``&amp;amp;``).
"""

import json

import frappe
from frappe.utils import escape_html

from verenigingen.mijnrood_sync.services.event_application import application_sync_service as svc
from verenigingen.tests.backend.unit.services.test_door_unavailable_alert import DOOR, DoorAlertCase
from verenigingen.utils.notification_helpers import create_system_notification

MARKUP = 'Zz <img src=x> <a href="https://evil.example/login">Re-login</a>'


class TestDoorTitleIsEscapedInTheSubject(DoorAlertCase):
    def _subject_of_alert_for(self, title):
        door, _template = self._broken_door(title=title)
        self._render_door(door)
        [alert] = self._alerts(door)
        return alert.subject

    def test_markup_in_a_door_title_is_not_live_in_the_subject_or_the_mail_body(self):
        subject = self._subject_of_alert_for(MARKUP)
        self.assertNotIn("<img", subject)
        self.assertNotIn("<a ", subject)
        self.assertIn("&lt;a", subject, "control: the text is still shown, as text")
        mail_body = frappe.render_template(
            "frappe/templates/emails/new_notification.html", {"body_content": subject}
        )
        self.assertNotIn("<img", mail_body)
        self.assertNotIn('href="https://evil.example', mail_body)

    def test_an_ordinary_title_is_unchanged(self):
        self.assertEqual(
            self._subject_of_alert_for("Studentendeur"),
            "Application form Studentendeur cannot be used right now",
        )


class TestCreateSystemNotificationDoesNotEscape(DoorAlertCase):
    def test_a_subject_that_is_already_escaped_is_stored_as_given(self):
        """The wrong-layer fix (escape inside the helper) would turn this into ``&amp;amp;``."""
        subject = f"Membership Type Change Request - {escape_html('Van der Berg & Zn')}"
        result = create_system_notification([self.staff], subject, "<p>x</p>", document_type="User", document_name=self.staff)
        self.assertEqual(result["notifications_created"], 1)
        stored = frappe.get_all(
            "Notification Log", {"for_user": self.staff, "document_name": self.staff}, pluck="subject"
        )
        self.assertEqual(stored, [subject])
        self.assertNotIn("&amp;amp;", stored[0])


class TestSepaContextIsEscapedInTheSubject(DoorAlertCase):
    def _send(self, notification_type, context):
        from verenigingen.verenigingen_payments.utils.sepa_notification_manager import send_sepa_notification

        result = send_sepa_notification(notification_type, json.dumps(context))
        self.assertTrue(result.get("success"), result)
        return frappe.get_all(
            "Notification Log", {"for_user": self.staff}, ["subject", "email_content"], order_by="creation desc"
        )

    def test_markup_in_batch_name_is_not_live_in_the_subject(self):
        context = {
            "batch_name": MARKUP,
            "collection_date": "2026-12-01",
            "total_amount": 10,
            "transaction_count": 1,
            "processing_time": "1s",
        }
        [log, *_] = self._send("batch_success", context)
        self.assertNotIn("<img", log.subject)
        self.assertNotIn("<a ", log.subject)
        self.assertIn("&lt;img", log.subject, "control: the value is shown, as text, not dropped")
        self.assertIn("&lt;a", log.subject)

    def test_markup_in_alert_type_is_not_live_in_the_subject(self):
        context = {
            "alert_type": MARKUP,
            "threshold_exceeded": "80%",
            "current_value": 95,
            "recommended_action": "look",
            "performance_metrics": "none",
        }
        frappe.get_doc("User", self.staff).add_roles("System Manager")  # this rule goes to system managers
        logs = self._send("performance_alert", context)
        self.assertTrue(logs, "control: a performance alert reached the staff user")
        self.assertNotIn("<img", logs[0].subject)
        self.assertNotIn("<a ", logs[0].subject)
        self.assertIn("&lt;img", logs[0].subject, "control: the value is shown, as text, not dropped")

    def test_markup_in_expiring_count_is_not_live_in_the_subject(self):
        """The fifth subject template interpolates a caller-typed value too."""
        context = {"expiring_count": MARKUP, "days_ahead": 30, "mandate_list": "none"}
        [log, *_] = self._send("mandate_expiry", context)
        self.assertNotIn("<img", log.subject)
        self.assertNotIn("<a ", log.subject)
        self.assertIn("&lt;img", log.subject, "control: the value is shown, as text, not dropped")

    def _batch_context(self, batch_name):
        return {
            "batch_name": batch_name,
            "collection_date": "2026-12-01",
            "total_amount": 10,
            "transaction_count": 1,
            "processing_time": "1s",
        }

    def test_a_list_or_dict_batch_name_is_not_live_in_the_subject(self):
        """The API takes JSON, so the value need not be a string; str() of a list is still markup."""
        for value in ([MARKUP], {"k": MARKUP}):
            with self.subTest(type=type(value).__name__):
                frappe.db.delete("Notification Log", {"for_user": self.staff})
                [log, *_] = self._send("batch_success", self._batch_context(value))
                self.assertNotIn("<img", log.subject)
                self.assertNotIn("<a ", log.subject)
                self.assertIn("&lt;img", log.subject, "control: the value is shown, as text, not dropped")

    def test_an_ordinary_batch_name_is_unchanged(self):
        context = {
            "batch_name": "DD-BATCH-2026-0001",
            "collection_date": "2026-12-01",
            "total_amount": 10,
            "transaction_count": 1,
            "processing_time": "1s",
        }
        [log, *_] = self._send("batch_success", context)
        self.assertEqual(log.subject, "SEPA Batch DD-BATCH-2026-0001 Processed Successfully")


class TestDisabledTypeAlertEscapesTheTypeName(DoorAlertCase):
    """A Membership Type name cannot hold ``<`` or ``>`` (Frappe's name check) but can hold ``&``."""

    def _staff_alert_subjects(self, type_name):
        frappe.db.delete("Staff Alert Event", {"notification_key": "mijnrood_disabled_default_type"})
        self.addCleanup(frappe.db.delete, "Staff Alert Event", {"notification_key": "mijnrood_disabled_default_type"})
        svc._send_disabled_type_alert(type_name, "APP-2350")
        return frappe.get_all("Notification Log", {"for_user": self.staff}, pluck="subject")

    def test_an_ampersand_in_the_type_name_is_escaped(self):
        [subject] = self._staff_alert_subjects("Jong & Student")
        self.assertTrue(subject.endswith("Jong &amp; Student"), subject)

    def test_an_ordinary_type_name_is_unchanged(self):
        [subject] = self._staff_alert_subjects("Gewoon lid")
        self.assertTrue(subject.endswith(": Gewoon lid"), subject)
