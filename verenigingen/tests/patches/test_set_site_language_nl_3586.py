# Copyright (c) 2026, Verenigingen
# License: MIT

"""#3586: a Guest on /word-lid must resolve to Dutch. Drives frappe.translate.get_language() as Guest
through a real werkzeug request (Accept-Language header), not by setting frappe.local.lang."""

import frappe
from frappe.translate import get_language
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.patches.v2_2 import set_site_language_nl_3586 as patch
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestSetSiteLanguageNl3586(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._saved_user = frappe.session.user
        self._saved_request = getattr(frappe.local, "request", None)
        self.addCleanup(self._put_site_back_3586)
        # Frappe's shipped state: nl disabled, System Settings.language en.
        frappe.db.set_value("Language", "nl", "enabled", 0, update_modified=False)
        frappe.db.set_single_value("System Settings", "language", "en")
        frappe.clear_cache()

    def _put_site_back_3586(self):
        frappe.set_user(self._saved_user)
        frappe.local.request = self._saved_request
        frappe.clear_cache()

    def _guest_language(self, accept_language):
        frappe.set_user("Guest")
        frappe.form_dict.pop("_lang", None)
        headers = {"Accept-Language": accept_language} if accept_language else {}
        frappe.local.request = Request(EnvironBuilder(headers=headers).get_environ())
        return get_language()

    def test_guest_resolves_to_english_before_the_patch(self):
        self.assertEqual(self._guest_language("nl-NL,nl;q=0.9,en;q=0.8"), "en")
        self.assertEqual(self._guest_language(None), "en")

    def test_guest_resolves_to_dutch_after_the_patch(self):
        patch.execute()
        self.assertEqual(self._guest_language("nl-NL,nl;q=0.9,en;q=0.8"), "nl")
        # A browser in an unsupported language and one with no header both land on the site default.
        self.assertEqual(self._guest_language("xx-YY"), "nl")
        self.assertEqual(self._guest_language(None), "nl")

    def test_the_after_install_hook_sets_dutch_on_a_fresh_en_site(self):
        from verenigingen.hooks import lifecycle

        entries = [e for e in lifecycle.after_install if e.endswith("site_language.set_site_language_nl")]
        self.assertEqual(len(entries), 1, "after_install must call the shared step")
        frappe.get_attr(entries[0])()
        self.assertEqual(frappe.db.get_single_value("System Settings", "language"), "nl")
        self.assertEqual(frappe.db.get_value("Language", "nl", "enabled"), 1)
        self.assertEqual(self._guest_language("nl-NL,nl;q=0.9,en;q=0.8"), "nl")

    def test_a_deliberately_set_site_language_is_kept(self):
        frappe.db.set_single_value("System Settings", "language", "de")
        patch.execute()
        self.assertEqual(frappe.db.get_single_value("System Settings", "language"), "de")
        self.assertEqual(frappe.db.get_value("Language", "nl", "enabled"), 1)

    def test_the_patch_is_idempotent(self):
        patch.execute()
        patch.execute()
        self.assertEqual(frappe.db.get_single_value("System Settings", "language"), "nl")

    def test_the_confirm_step_strings_have_dutch_rows(self):
        frappe.local.lang = "nl"
        self.addCleanup(setattr, frappe.local, "lang", "en")
        for source in (
            "This confirmation link is invalid or has expired.",
            "Thank you, your application is received and will be reviewed.",
            "The membership option you chose is no longer offered. Please apply again.",
            "The access code you used is no longer valid. Please apply again.",
        ):
            self.assertNotEqual(frappe._(source), source, source)
