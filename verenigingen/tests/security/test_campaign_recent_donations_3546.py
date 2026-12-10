"""#3546: the public campaign page's "Recent Donations" block rendered ``donation.donor_name``,
``donation.date`` and ``donation.donation_message``, none of which the data carried, so every row read
"Anonymous" with a broken date. Maintainer ruling (2026-12-03): show the donor's NAME unless the donation
is marked anonymous, plus date and amount; never the message; an anonymous donation stays in the list as
"Anonymous".

Driven through the real page: ``templates.pages.campaign.get_context`` then the real ``campaign.html``
rendered by Frappe's website renderer, with real Donation / Donor rows. The page is rendered as
a Verenigingen Administrator: Guests are refused by the whitelisted methods the page calls (#3554, a separate open
decision this change does not touch), so Guest reachability is NOT exercised here.
"""

import json
import time
from types import SimpleNamespace

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase, shared_fixture
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.tests.utils.force_delete import delete_role_and_grants


class TestCampaignRecentDonations3546(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.token = f"{int(time.time() * 1000)}{frappe.generate_hash(length=4)}"
        self.company_3546 = get_eur_test_company()
        self.campaign = self._doc_3546(
            {"doctype": "Donation Campaign", "campaign_name": f"C3546 {self.token}",
             "campaign_type": "Project Funding", "status": "Active", "start_date": frappe.utils.today(),
             "is_public": 1, "show_on_website": 1, "show_donor_list": 0, "show_recent_donations": 1}, 8)
        # Markup in the name proves the page escapes what it renders.
        self.named = self._donor_3546(f"Named <b>{self.token}</b>")
        self.anon = self._donor_3546(f"Secret {self.token}")
        self.named_donation = self._donation_3546(
            self.named, 111, "2026-11-05", notes=f"MSG-{self.token}")
        self.anon_donation = self._donation_3546(self.anon, 222, "2026-11-06", anonymous=1)
        self.staff_3546 = self.create_test_user(
            email=f"x3546-staff-{self.token}@test.com", roles=["Verenigingen Administrator"])

    def _doc_3546(self, values, priority):
        doc = frappe.get_doc(values).insert()
        self._track_test_document(values["doctype"], doc.name, priority=priority)
        return doc

    def _donor_3546(self, donor_name):
        slug = frappe.generate_hash(length=6)
        return self._doc_3546(
            {"doctype": "Donor", "donor_name": donor_name, "donor_type": "Individual",
             "donor_email": f"d3546-{slug}@example.com"}, 5)

    @shared_fixture
    def _mode_of_payment_3546(self, name="Test Payment"):
        if not frappe.db.exists("Mode of Payment", name):
            frappe.get_doc({"doctype": "Mode of Payment", "mode_of_payment": name}).insert()
        return name

    def _donation_3546(self, donor, amount, date, anonymous=0, notes=None):
        values = {"doctype": "Donation", "donor": donor.name, "amount": amount, "donation_date": date,
                  "company": self.company_3546, "mode_of_payment": self._mode_of_payment_3546(),
                  "campaign": self.campaign.name, "paid": 1, "anonymous": anonymous}
        if notes:
            values["donation_notes"] = notes
        return self._doc_3546(values, 4)

    def _page_3546(self):
        """get_context + the real template, as a staff user; returns (context, html)."""
        from frappe.website.serve import get_response_content

        from verenigingen.templates.pages.campaign import get_context

        previous_user = frappe.session.user
        frappe.set_user(self.staff_3546.name)
        frappe.form_dict["campaign"] = self.campaign.name
        try:
            context = get_context(frappe._dict())
            html = get_response_content("campaign")
            return context, html
        finally:
            frappe.set_user(previous_user)
            frappe.form_dict.pop("campaign", None)

    def _recent_block_3546(self, html):
        self.assertIn("Recent Donations", html, html[html.find("page_content"):][:600])
        start = html.index("Recent Donations")
        return html[start: html.index("<script>", start)]

    # ------------------------------------------------------------------ rendered page
    def test_named_donor_shows_name_escaped_with_date_and_amount(self):
        _, html = self._page_3546()
        block = self._recent_block_3546(html)
        self.assertIn(f"Named &lt;b&gt;{self.token}&lt;/b&gt;", block, "name rendered, escaped")
        self.assertNotIn(f"<b>{self.token}</b>", block)
        self.assertIn("111", block)
        # pretty_date of a past date is relative ("... ago"), never the "Invalid"/empty a missing date gives
        self.assertRegex(block, r"(ago|month|week|day|year)")

    def test_anonymous_donor_is_listed_as_anonymous_never_by_name(self):
        _, html = self._page_3546()
        block = self._recent_block_3546(html)
        self.assertIn("Anonymous", block)
        self.assertIn("222", block, "an anonymous donation stays in the list")
        self.assertNotIn(f"Secret {self.token}", html)
        self.assertNotIn(self.anon.name, html)

    def test_no_message_and_no_ids_reach_the_page(self):
        context, html = self._page_3546()
        self.assertNotIn(f"MSG-{self.token}", html)
        self.assertNotIn(self.named.name, html)
        self.assertNotIn(self.named.donor_email, html)
        for row in context.recent_donations:
            self.assertEqual(set(row.keys()), {"display_name", "donation_date", "amount"})

    # ------------------------------------------------------------------ the whitelisted endpoint
    def test_whitelisted_endpoint_returns_only_display_fields(self):
        from frappe.handler import run_doc_method

        doc = frappe.get_doc("Donation Campaign", self.campaign.name).as_dict()
        request = SimpleNamespace(  # Mock justified: Infrastructure (security decorator reads it)
            method="POST", path="/api/method/run_doc_method", headers={}, remote_addr="127.0.0.1",
            environ={}, args={}, form={}, get_data=lambda *a, **k: b"{}", content_length=2)
        previous_request = getattr(frappe.local, "request", None)
        previous_response = frappe.local.response
        previous_user = frappe.session.user
        frappe.set_user(self.staff_3546.name)
        frappe.local.request = request  # Mock justified: Infrastructure
        frappe.local.response = frappe._dict(docs=[])  # Mock justified: Infrastructure
        try:
            run_doc_method(method="get_recent_donations", docs=json.dumps(doc, default=str), args="{}")
            rows = json.loads(frappe.as_json(frappe.local.response.get("message")))
        finally:
            frappe.set_user(previous_user)
            frappe.local.request = previous_request  # Mock justified: Infrastructure (restore)
            frappe.local.response = previous_response  # Mock justified: Infrastructure (restore)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(set(row), {"display_name", "donation_date", "amount"})
        self.assertNotIn(f"Secret {self.token}", json.dumps(rows))

    # ------------------------------------------------------------------ round 2
    def test_a_null_donation_date_renders_the_page_with_no_date_on_that_row(self):
        """Probe shortcut: the date is NULLed with db.set_value (no UI flow clears it); it stands in
        for a legacy / imported row. ``pretty_date("None")`` raised and took the page down."""
        frappe.db.set_value("Donation", self.anon_donation.name, "donation_date", None)
        _, html = self._page_3546()
        block = self._recent_block_3546(html)
        self.assertIn("222", block, "the row with no date is still listed")
        self.assertIn("111", block)
        self.assertNotIn("None", block)

    def test_a_caller_who_reads_donation_but_not_donor_gets_no_names(self):
        """A real permission row, not a mock: a test role with a Custom DocPerm on Donation only.
        NOTE a Custom DocPerm replaces Donation's whole permission set while it exists; it is
        deleted again in the cleanup."""
        role = f"Reader3546 {self.token}"
        frappe.get_doc({"doctype": "Role", "role_name": role}).insert()
        perm = frappe.get_doc(
            {"doctype": "Custom DocPerm", "parent": "Donation", "parenttype": "DocType",
             "parentfield": "permissions", "role": role, "permlevel": 0, "read": 1}
        ).insert()

        def drop_rows():
            frappe.delete_doc("Custom DocPerm", perm.name, force=True)
            delete_role_and_grants(role)  # #1665: also drops the Has Role rows
            frappe.clear_cache(doctype="Donation")

        self.addCleanup(drop_rows)
        frappe.clear_cache(doctype="Donation")
        reader = self.create_test_user(email=f"x3546-reader-{self.token}@test.com", roles=[role])
        previous_user = frappe.session.user
        frappe.set_user(reader.name)
        try:
            self.assertTrue(frappe.has_permission("Donation", "read"), "precondition")
            self.assertFalse(frappe.has_permission("Donor", "read"), "precondition")
            # The security-tier decorators need a role profile this test role lacks; call the
            # method body (what the decorators wrap) so the Donation/Donor checks are what is tested.
            method = type(self.campaign).get_recent_donations
            while hasattr(method, "__wrapped__"):
                method = method.__wrapped__
            rows = method(self.campaign)
        finally:
            frappe.set_user(previous_user)
        self.assertEqual(sorted(r["amount"] for r in rows), [111, 222], "control: donations are listed")
        self.assertEqual([r["display_name"] for r in rows], [None, None])
