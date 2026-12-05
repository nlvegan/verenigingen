"""#2287: the campaign page points to the periodic donation agreement form.

The old `create_periodic_agreement` checkbox was accepted but ignored by the
server. It is replaced by a notice linking to the (sign-in required) agreement
form, shown only when ANBI functionality is enabled
(Verenigingen Settings.enable_anbi_functionality).

These render the real page through the website router (`get_response_content`),
as a guest would receive it.
"""

import frappe
from frappe.website.serve import get_response_content

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

NOTICE_ID = 'id="periodic-agreement-notice"'
FORM_NAME = "periodic-donation-agreement-form"
FORM_LINK = 'href="/periodic-donation"'


class TestCampaignPeriodicAgreementNotice2287(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._form_dict_before = frappe.form_dict
        self._anbi_before = frappe.db.get_single_value("Verenigingen Settings", "enable_anbi_functionality")
        self._form_published_before = frappe.db.get_value("Web Form", FORM_NAME, "published")
        doc = frappe.get_doc(
            {
                "doctype": "Donation Campaign",
                "campaign_name": f"TEST Notice {frappe.generate_hash()[:8]}",
                "campaign_type": "Project Funding",
                "status": "Active",
                "start_date": frappe.utils.today(),
                "is_public": 1,
                "show_on_website": 1,
            }
        )
        doc.insert(ignore_permissions=True)
        self._track_test_document("Donation Campaign", doc.name)
        self.campaign_2287 = doc

    def tearDown(self):
        frappe.db.set_single_value("Verenigingen Settings", "enable_anbi_functionality", self._anbi_before)
        frappe.db.set_value("Web Form", FORM_NAME, "published", self._form_published_before)
        frappe.form_dict = self._form_dict_before
        super().tearDown()

    def _render_campaign_page_2287(self, anbi_enabled, form_published=1):
        # Probe shortcut: published is set directly on the Web Form row (rolled back/restored).
        frappe.db.set_value("Web Form", FORM_NAME, "published", form_published)
        frappe.db.set_single_value("Verenigingen Settings", "enable_anbi_functionality", anbi_enabled)
        frappe.form_dict = frappe._dict({"name": self.campaign_2287.name})
        return get_response_content("campaign")

    def test_anbi_enabled_shows_notice_with_form_link_and_no_checkbox(self):
        html = self._render_campaign_page_2287(1)
        self.assertTrue(NOTICE_ID in html, f"missing: {NOTICE_ID}")
        self.assertTrue(FORM_LINK in html, f"missing: {FORM_LINK}")
        self.assertFalse("create_periodic_agreement" in html, "the dead checkbox/param is still rendered")

    def test_anbi_disabled_shows_no_notice(self):
        html = self._render_campaign_page_2287(0)
        self.assertFalse(NOTICE_ID in html, f"unexpected: {NOTICE_ID}")
        self.assertFalse(FORM_LINK in html, f"unexpected: {FORM_LINK}")
        self.assertFalse("create_periodic_agreement" in html, "the dead checkbox/param is still rendered")

    def test_anbi_enabled_but_form_unpublished_shows_no_notice(self):
        # The link would 404 (Web Form.raise_if_unpublished), so no notice.
        html = self._render_campaign_page_2287(1, form_published=0)
        self.assertFalse(NOTICE_ID in html, "notice shown although the form is unpublished")
        self.assertFalse(FORM_LINK in html, "link shown although the form is unpublished")

    def test_control_page_still_renders_the_donation_form_either_way(self):
        # Control: the assertions above are not satisfied by an empty/error page.
        for flag in (0, 1):
            html = self._render_campaign_page_2287(flag)
            self.assertTrue('id="campaign-donation-form"' in html, "donation form missing")
            self.assertTrue(self.campaign_2287.campaign_name in html, "campaign name missing")
