"""A member's templated mail renders in the language of the member's linked User (#3757, language half).

Maintainer ruling 2026-12-05: ``User.language`` of the member's linked User, falling back to the site
default (System Settings language) when there is no User or no language. No new Member field.

Declared shortcuts: the render is checked through ``send_templated_email`` with
``_send_email_internal`` patched to capture subject/content (nothing is queued); the sender
(``_notify_subscription_status_change``) is checked for the ``language`` it passes, with
``send_templated_email`` captured. The seeded subscription templates carry no ``_()`` lines yet (the
wording half, #3768), so the render tests use their own template with ``{{ _("Cancelled") }}``,
which has an nl.csv entry (Geannuleerd).

Run:
    bench --site test_site_16 run-tests --app verenigingen --module verenigingen.tests.test_member_mail_language_3757
"""

from unittest.mock import patch

import frappe

from verenigingen.services.communication.email_service import (
    EmailService,
    get_email_service,
    get_member_mail_language,
)
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.mollie.api import sync

TEMPLATE = "test_3757_member_language"


class TestMemberMailLanguage(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.set_user, frappe.session.user)
        frappe.set_user("Administrator")
        if not frappe.db.exists("Email Template", TEMPLATE):
            frappe.get_doc(
                {
                    "doctype": "Email Template",
                    "name": TEMPLATE,
                    "subject": '{{ _("Cancelled") }}',
                    "response": '<p>{{ _("Cancelled") }}</p>',
                }
            ).insert()
        get_email_service().template_cache.clear()
        self.addCleanup(get_email_service().template_cache.clear)

    def _user(self, tag, language):
        email = f"t3757-{tag}-{frappe.generate_hash(length=6)}@example.com"
        doc = frappe.get_doc(
            {"doctype": "User", "email": email, "first_name": tag, "send_welcome_email": 0}
        )
        if language:
            doc.language = language
        doc.insert()
        if not language:
            # User.language is auto-filled on insert; blank it to model "no language set"
            frappe.db.set_value("User", doc.name, "language", None)
        return doc.name

    def _send(self, language=None):
        captured = {}

        def fake(self_, **kw):
            captured.update(kw)
            from verenigingen.utils.operation_result import OperationResult

            return OperationResult.ok({"queued": True})

        with patch.object(EmailService, "_send_email_internal", fake):
            kwargs = {"language": language} if language is not None else {}
            result = get_email_service().send_templated_email(
                template_name=TEMPLATE, recipients=["a@example.com"], context={}, **kwargs
            )
        self.assertTrue(result.success, result.error_message)
        return captured

    def test_dutch_language_renders_dutch(self):
        out = self._send("nl")
        self.assertEqual(out["subject"], "Geannuleerd")
        self.assertIn("Geannuleerd", out["content"])

    def test_english_language_renders_english(self):
        out = self._send("en")
        self.assertEqual(out["subject"], "Cancelled")

    def test_no_language_keeps_current_behaviour(self):
        frappe.local.lang = "en"
        out = self._send()
        self.assertEqual(out["subject"], "Cancelled")

    def test_dutch_render_inside_a_background_job_first_translation(self):
        # frappe's _() resolves the job user's language on the FIRST translation, which would
        # overwrite the requested one
        frappe.local.lang = "en"
        frappe.local.job = frappe._dict(user="Administrator", lang_resolved=False)
        # Delete, never set to None: is_valid_http_method skips its check on hasattr(local, "job") (#3980).
        self.addCleanup(lambda: delattr(frappe.local, "job"))
        out = self._send("nl")
        self.assertEqual(out["subject"], "Geannuleerd")
        self.assertEqual(frappe.local.lang, "en")

    def test_lang_restored_after_send(self):
        frappe.local.lang = "en"
        self._send("nl")
        self.assertEqual(frappe.local.lang, "en")

    def test_lang_restored_after_render_error(self):
        frappe.local.lang = "en"
        self.expectErrorLog("boom")
        with patch.object(EmailService, "_render_template", side_effect=RuntimeError("boom")):
            result = get_email_service().send_templated_email(
                template_name=TEMPLATE, recipients=["a@example.com"], context={}, language="nl"
            )
        self.assertFalse(result.success)
        self.assertEqual(frappe.local.lang, "en")

    def test_member_language_from_linked_user(self):
        nl_user = self._user("nl", "nl")
        en_user = self._user("en", "en")
        self.assertEqual(get_member_mail_language(frappe._dict(user=nl_user)), "nl")
        self.assertEqual(get_member_mail_language(frappe._dict(user=en_user)), "en")

    def test_member_without_user_or_language_gets_site_default(self):
        no_lang_user = self._user("nolang", None)
        with patch.object(frappe, "get_system_settings", return_value="nl"):
            self.assertEqual(get_member_mail_language(frappe._dict(user=None)), "nl")
            self.assertEqual(get_member_mail_language(frappe._dict(user=no_lang_user)), "nl")
        with patch.object(frappe, "get_system_settings", return_value=None):
            self.assertEqual(get_member_mail_language(frappe._dict(user=None)), "en")

    def test_sender_passes_the_members_language(self):
        nl_user = self._user("nl", "nl")
        member = frappe._dict(name="M-3757", email="m@example.com", user=nl_user, first_name="N")
        seen = {}

        def fake(self_, **kw):
            seen.update(kw)
            from verenigingen.utils.operation_result import OperationResult

            return OperationResult.ok({"queued": True})

        if not frappe.db.exists("Email Template", "subscription_cancelled"):
            frappe.get_doc(
                {
                    "doctype": "Email Template",
                    "name": "subscription_cancelled",
                    "subject": "s",
                    "response": "<p>r</p>",
                }
            ).insert()
        with patch.object(EmailService, "send_templated_email", fake):
            sync._notify_subscription_status_change(member, "active", "canceled", {"id": "sub_1"})
        self.assertEqual(seen.get("language"), "nl")
