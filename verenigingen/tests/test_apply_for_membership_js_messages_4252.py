"""#4252: the /apply_for_membership panel text reaches a Dutch visitor.

On a website page ``__()`` returns its argument unless ``frappe._messages`` is seeded, so the
nl.csv rows do nothing by themselves. These tests render the real page as Guest with lang nl.
"""

import json
import re
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.utils.page_js_messages import page_js_messages

HEADING = "Check your email"
CONFIRM = "Check your email to confirm your application."


class TestApplyForMembershipJsMessages4252(IntegrationTestCase):
    def setUp(self):
        super().setUp()
        self._user = frappe.session.user
        self._lang = frappe.local.lang

    def tearDown(self):
        frappe.local.lang = self._lang
        frappe.set_user(self._user)
        super().tearDown()

    def _served_html(self):
        from frappe.website.serve import get_response

        frappe.local.request = Request(EnvironBuilder(path="/apply_for_membership").get_environ())
        frappe.set_user("Guest")
        frappe.local.lang = "nl"
        response = get_response("apply_for_membership")
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def _seeded_messages(self, html):
        match = re.search(r"frappe\._messages = Object\.assign\(frappe\._messages \|\| \{\}, (\{.*?\})\);", html)
        self.assertIsNotNone(match, "the page does not seed frappe._messages")
        return json.loads(match.group(1)), match.start()

    def test_served_page_seeds_the_dutch_panel_text_before_the_page_script_runs(self):
        html = self._served_html()
        messages, seed_at = self._seeded_messages(html)

        self.assertEqual(messages[HEADING], "Controleer je inbox")
        self.assertEqual(messages[CONFIRM], "Controleer je inbox om je aanmelding te bevestigen.")
        # #4961: every message about the plan or the amount; a key that nl.csv lacks comes back in English
        self.assertEqual(messages["The minimum amount is {0}."], "Het minimumbedrag is {0}.")
        self.assertEqual([key for key, text in messages.items() if key == text], [])
        self.assertLess(seed_at, html.index("'/assets/verenigingen/js/membership_application.js'"))

    def test_a_translation_cannot_close_the_script_block(self):
        hostile = '</script><b onload="x">& '
        # Mock justified: the translator is the input under test; a hostile translation is the case.
        with patch("verenigingen.utils.page_js_messages._", lambda msg: hostile):
            messages = page_js_messages(["k"])
        # the page prints the dict with the same filter
        out = frappe.get_jenv().from_string("{{ m | tojson }}").render(m=messages)
        for char in "<>&":
            self.assertNotIn(char, out)
        self.assertEqual(json.loads(out), {"k": hostile})
