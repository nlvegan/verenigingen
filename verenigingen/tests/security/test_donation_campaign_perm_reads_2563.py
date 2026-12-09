"""#2563: ``DonationCampaign.get_recent_donations`` / ``get_top_donors`` / ``get_project_summary``
read Donation, Donor, Project and Task with ``get_all`` / raw SQL, so any caller who passes the
campaign doc check (role Accounts User, or owning the row) got donors, amounts and tasks without read rights on them.

Driven through the real doc-method dispatch (``frappe.handler.run_doc_method``). The weak caller is
a real Verenigingen Volunteer who owns the campaign row (passes the campaign doc check, nothing else under test); the
permitted caller is a Verenigingen Administrator who also holds the Project roles. The PUBLIC
campaign page (templates/pages/campaign.py) is unchanged: it the whitelisted methods exactly as on develop, so Guests are refused (403) while either donor flag is on.
"""

import json
import time
from types import SimpleNamespace

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase, shared_fixture
from verenigingen.tests.support.sepa_test_company import get_eur_test_company


class TestCampaignPermissionedReads2563(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.token = f"{int(time.time() * 1000)}{frappe.generate_hash(length=4)}"
        self.company_2563 = get_eur_test_company()
        self.project = self._doc_2563(
            {"doctype": "Project", "project_name": f"P2563 {self.token}", "company": self.company_2563,
             "status": "Open"}, 7)
        self.task = self._doc_2563(
            {"doctype": "Task", "subject": f"T2563 {self.token}", "project": self.project.name}, 6)
        self.campaign = self._doc_2563(
            {"doctype": "Donation Campaign", "campaign_name": f"C2563 {self.token}",
             "campaign_type": "Project Funding", "status": "Active", "start_date": frappe.utils.today(),
             "project": self.project.name, "is_public": 1, "show_on_website": 1,
             "show_donor_list": 1, "show_recent_donations": 1}, 8)
        self.donor = self._doc_2563(
            {"doctype": "Donor", "donor_name": f"D2563 {self.token}", "donor_type": "Individual",
             "donor_email": f"d2563-{self.token}@example.com"}, 5)
        self.donation = self._donation_2563(self.donor, 100)
        self.anon_donor = self._doc_2563(
            {"doctype": "Donor", "donor_name": f"A2563 {self.token}", "donor_type": "Individual",
             "donor_email": f"a2563-{self.token}@example.com"}, 5)
        self._donation_2563(self.anon_donor, 70, anonymous=1)
        self.weak = self.create_test_user(email=f"x2563-weak-{self.token}@test.com", roles=["Verenigingen Volunteer"])
        self.strong = self.create_test_user(
            email=f"x2563-strong-{self.token}@test.com",
            roles=["Verenigingen Administrator", "Accounts User", "Projects User", "Projects Manager"],
        )

    # ---------------------------------------------------------------- fixtures
    def _doc_2563(self, values, priority):
        doc = frappe.get_doc(values).insert()
        self._track_test_document(values["doctype"], doc.name, priority=priority)
        return doc

    @shared_fixture
    def _mode_of_payment_2563(self, name="Test Payment"):
        if not frappe.db.exists("Mode of Payment", name):
            frappe.get_doc({"doctype": "Mode of Payment", "mode_of_payment": name}).insert()
        return name

    def _donation_2563(self, donor, amount, anonymous=0):
        return self._doc_2563(
            {"doctype": "Donation", "donor": donor.name, "amount": amount,
             "donation_date": frappe.utils.today(), "company": self.company_2563,
             "mode_of_payment": self._mode_of_payment_2563(), "campaign": self.campaign.name,
             "paid": 1, "anonymous": anonymous}, 4)

    def _dispatch_2563(self, user, method, **kwargs):
        """The browser's call: run_doc_method builds the doc from the client's dict, as `user`."""
        from frappe.handler import run_doc_method

        if user.name == self.weak.name:
            # The weak caller passes the campaign doc check only as the row's REAL owner (read to All
            # if_owner); posting owner=self was closed by #2562.
            frappe.db.set_value("Donation Campaign", self.campaign.name, "owner", user.name,
                                update_modified=False)
        doc = frappe.get_doc("Donation Campaign", self.campaign.name).as_dict()
        request = SimpleNamespace(  # Mock justified: Infrastructure (security decorator reads it)
            method="POST", path="/api/method/run_doc_method", headers={}, remote_addr="127.0.0.1",
            environ={}, args={}, form={}, get_data=lambda *a, **k: b"{}", content_length=2,
        )
        previous_user, previous_request = frappe.session.user, getattr(frappe.local, "request", None)
        previous_response = frappe.local.response
        frappe.set_user(user.name)
        frappe.local.request = request  # Mock justified: Infrastructure
        frappe.local.response = frappe._dict(docs=[])  # Mock justified: Infrastructure
        try:
            run_doc_method(method=method, docs=json.dumps(doc, default=str), args=json.dumps(kwargs))
            return json.loads(frappe.as_json(frappe.local.response.get("message")))
        finally:
            frappe.set_user(previous_user)
            frappe.local.request = previous_request  # Mock justified: Infrastructure (restore)
            frappe.local.response = previous_response  # Mock justified: Infrastructure (restore)

    def _observe_2563(self, user, method):
        log_before = len(frappe.local.message_log)
        errors_before = frappe.db.count("Error Log")
        result = self._dispatch_2563(user, method)
        return result, {
            "message_log": len(frappe.local.message_log) - log_before,
            "error_logs": frappe.db.count("Error Log") - errors_before,
        }

    def _guest_page_2563(self):
        from verenigingen.templates.pages.campaign import get_context

        previous_user = frappe.session.user
        frappe.set_user("Guest")
        frappe.form_dict["campaign"] = self.campaign.name
        try:
            return get_context(frappe._dict())
        finally:
            frappe.set_user(previous_user)
            frappe.form_dict.pop("campaign", None)

    def _has_2563(self, user, doctype):
        previous_user = frappe.session.user
        frappe.set_user(user.name)
        try:
            return frappe.has_permission(doctype, "read")
        finally:
            frappe.set_user(previous_user)

    # ---------------------------------------------------------------- preconditions
    def test_preconditions_the_weak_caller_reads_only_the_campaign(self):
        for doctype in ("Donation", "Donor", "Project", "Task"):
            self.assertFalse(self._has_2563(self.weak, doctype), f"weak caller must not read {doctype}")
            self.assertTrue(self._has_2563(self.strong, doctype), f"strong caller must read {doctype}")


    # ---------------------------------------------------------------- the public page (control)
    def test_guest_page_is_unchanged_refused_while_a_donor_section_is_on(self):
        """Same on develop and here: the page calls the whitelisted methods, which refuse Guests
        (measured over WSGI by the reviewer: 403 for the default flags, 200 only for (0, 0))."""
        for recent, donors in ((1, 1), (1, 0), (0, 1)):
            frappe.db.set_value(
                "Donation Campaign",
                self.campaign.name,
                {"show_recent_donations": recent, "show_donor_list": donors},
            )
            with self.assertRaises(frappe.PermissionError, msg=f"flags {(recent, donors)}"):
                self._guest_page_2563()

    def test_guest_page_renders_when_both_donor_sections_are_off(self):
        frappe.db.set_value(
            "Donation Campaign", self.campaign.name, {"show_recent_donations": 0, "show_donor_list": 0}
        )
        context = self._guest_page_2563()
        self.assertEqual(context.campaign.name, self.campaign.name)

    # ---------------------------------------------------------------- whitelisted methods
    def test_weak_caller_gets_no_donations_donors_or_project(self):
        self.assertEqual(self._dispatch_2563(self.weak, "get_recent_donations"), [])
        self.assertEqual(self._dispatch_2563(self.weak, "get_top_donors"), [])
        self.assertIsNone(self._dispatch_2563(self.weak, "get_project_summary"))

    def test_weak_caller_with_project_read_but_not_task_read_sees_no_tasks(self):
        frappe.get_doc({"doctype": "Has Role", "parent": self.weak.name, "parenttype": "User",
                        "parentfield": "roles", "role": "Projects Manager"}).insert(ignore_permissions=True)
        frappe.clear_cache(user=self.weak.name)
        self.assertTrue(self._has_2563(self.weak, "Project"), "precondition")
        self.assertFalse(self._has_2563(self.weak, "Task"), "precondition: Projects Manager has no Task read")
        summary = self._dispatch_2563(self.weak, "get_project_summary")
        self.assertIsNotNone(summary)
        self.assertNotIn(self.task.name, json.dumps(summary, default=str))

    def test_permitted_caller_still_gets_everything(self):
        recent = self._dispatch_2563(self.strong, "get_recent_donations")
        # #3546: rows carry display fields only (no Donation id), so the live donation is found by amount/name
        self.assertEqual([d["display_name"] for d in recent if d["amount"] == 100], [self.donor.donor_name])
        top = self._dispatch_2563(self.strong, "get_top_donors")
        self.assertEqual([d["donor"] for d in top], [self.donor.name], "anonymous donor excluded")
        self.assertEqual(float(top[0]["total_amount"]), 100.0)
        self.assertEqual(top[0]["donor_name"], self.donor.donor_name)
        summary = self._dispatch_2563(self.strong, "get_project_summary")
        self.assertEqual(summary["project"]["name"], self.project.name)
        self.assertEqual([t["name"] for t in summary["tasks"]], [self.task.name])

    def test_top_donors_hidden_when_list_flag_off_even_for_permitted(self):
        frappe.db.set_value("Donation Campaign", self.campaign.name, "show_donor_list", 0)
        self.assertEqual(self._dispatch_2563(self.strong, "get_top_donors"), [])

    def test_weak_caller_cannot_tell_data_exists(self):
        """Same shape and side channels as a campaign with no donations/project at all."""
        empty = self._doc_2563(
            {"doctype": "Donation Campaign", "campaign_name": f"E2563 {self.token}",
             "campaign_type": "Project Funding", "status": "Active", "start_date": frappe.utils.today(),
             "show_donor_list": 1, "show_recent_donations": 1}, 8)
        for method in ("get_recent_donations", "get_top_donors", "get_project_summary"):
            with_data = self._observe_2563(self.weak, method)
            original = self.campaign
            self.campaign = empty
            try:
                without_data = self._observe_2563(self.weak, method)
            finally:
                self.campaign = original
            self.assertEqual(with_data, without_data, method)

    def test_row_level_user_permission_is_respected(self):
        """get_list applies User Permissions; the old get_all did not (pins the switch)."""
        other_donor = self._doc_2563(
            {"doctype": "Donor", "donor_name": f"O2563 {self.token}", "donor_type": "Individual",
             "donor_email": f"o2563-{self.token}@example.com"}, 5)
        self._donation_2563(other_donor, 50)
        self.assertIn(other_donor.donor_name, [d["display_name"] for d in self._dispatch_2563(self.strong, "get_recent_donations")],
                      "control: unrestricted, the other donation is visible")
        self._doc_2563({"doctype": "User Permission", "user": self.strong.name, "allow": "Donor",
                        "for_value": self.donor.name}, 3)
        frappe.clear_cache(user=self.strong.name)
        recent = [d["display_name"] for d in self._dispatch_2563(self.strong, "get_recent_donations")]
        self.assertEqual(recent, [self.donor.donor_name])
        self.assertEqual([d["donor"] for d in self._dispatch_2563(self.strong, "get_top_donors")], [self.donor.name])

    def test_top_donors_ties_are_ordered_by_name_and_bad_limit_gives_empty(self):
        twin = self._doc_2563(
            {"doctype": "Donor", "donor_name": f"AAA2563 {self.token}", "donor_type": "Individual",
             "donor_email": f"t2563-{self.token}@example.com"}, 5)
        self._donation_2563(twin, 100)
        top = self._dispatch_2563(self.strong, "get_top_donors")
        self.assertEqual([d["donor"] for d in top], [twin.name, self.donor.name], "equal totals: by donor_name")
        self.assertEqual(self._dispatch_2563(self.strong, "get_top_donors", limit=1)[0]["donor"], twin.name)
        for bad in (0, -1):
            self.assertEqual(self._dispatch_2563(self.strong, "get_top_donors", limit=bad), [])
