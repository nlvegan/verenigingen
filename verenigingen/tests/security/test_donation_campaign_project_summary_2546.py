"""#2546: ``DonationCampaign.get_project_summary`` read Expense Claims (and the Project row and its
Tasks) with ``get_all``, so any reader of a campaign (Donation Campaign grants read to ``All``) got
other chapters' submitted claims: name, amount, date.

Driven through the real doc-method dispatch (``frappe.handler.run_doc_method``, which is what
``/api/method/run_doc_method`` calls) as a seated, non-admin Chapter Board Member of chapter A. The
claim under test belongs to chapter B. Fixture-built, no shortcuts besides: the claim's ``project``
is set by a real ``save`` before it is approved and submitted.
"""

import json
from types import SimpleNamespace

import frappe
from frappe.utils import flt

from verenigingen.tests.security.test_staff_expense_approval_1606 import StaffExpenseBase


class TestCampaignProjectSummaryClaimLeak(StaffExpenseBase):
    def setUp(self):
        super().setUp()
        self.project = self._project_2546()
        self.campaign = self._campaign_2546(self.project)
        self.accounts_seats = set()
        self.board_a = self._seat_with_accounts_user(self.chapter_a, "Financial")
        self.claim_b = self._submitted_claim_2546(self.volunteer_emp, self.chapter_b)

    # ---------------------------------------------------------------- fixtures
    def _seat_with_accounts_user(self, chapter, level):
        """A board seat that ALSO holds Accounts User. The board profile used to carry that role and it
        is what let a seat past the campaign check; it no longer does (a seat without it is refused, which
        is narrower). What this module guards is the holder of that role who is also a seat of one chapter,
        so the persona keeps the role, as a Has Role row (a User save would drop it, the profile not
        supplying it), added when the summary is requested."""
        board = self.create_test_board_member(chapter.name, permissions_level=level)
        self.accounts_seats.add(board.user)
        return board

    def _project_2546(self):
        doc = frappe.get_doc(
            {
                "doctype": "Project",
                "project_name": f"P2546 {self.token}",
                "company": self.company,
                "status": "Open",
            }
        ).insert()
        self._track_test_document("Project", doc.name, priority=7)
        return doc

    def _campaign_2546(self, project):
        doc = frappe.get_doc(
            {
                "doctype": "Donation Campaign",
                "campaign_name": f"C2546 {project.name} {self.token}",
                "campaign_type": "Project Funding",
                "status": "Active",
                "start_date": frappe.utils.today(),
                "project": project.name,
            }
        ).insert()
        self._track_test_document("Donation Campaign", doc.name, priority=8)
        return doc

    def _submitted_claim_2546(self, employee, chapter):
        claim = self.claim(employee, chapter=chapter)
        claim.project = self.project.name
        claim.save()
        claim.approval_status = "Approved"
        claim.submit()
        return claim

    def _summary_as_2546(self, user, campaign=None, own_campaign=False):
        """The browser's call: run_doc_method builds the doc from the client's dict, as `user`.

        own_campaign makes `user` the campaign's REAL owner (stored row), the only way left for a
        caller without an Accounts User/Administrator role to reach the method: posting
        owner=themselves was the route here until #2562 closed it (see
        test_run_doc_method_forged_owner_2562.py for the refusal).
        """
        from frappe.handler import run_doc_method

        if own_campaign:
            frappe.db.set_value(
                "Donation Campaign",
                (campaign or self.campaign).name,
                "owner",
                user if isinstance(user, str) else user.name,
                update_modified=False,
            )
        caller = user if isinstance(user, str) else user.name
        if caller != "Guest":
            # Since #2563 the summary needs Project read; these tests are about the claims, so every
            # caller gets it: the role (doctype level) plus a share on THIS project, because project
            # access here is otherwise team/chapter based (utils/project_permissions.py).
            frappe.get_doc("User", caller).add_roles("Projects Manager")
            for project_name in {frappe.db.get_value("Donation Campaign", (campaign or self.campaign).name, "project")}:
                frappe.share.add("Project", project_name, caller, read=1, flags={"ignore_share_permission": True})
        if caller in self.accounts_seats and "Accounts User" not in frappe.get_roles(caller):
            frappe.get_doc(
                {
                    "doctype": "Has Role",
                    "parent": caller,
                    "parenttype": "User",
                    "parentfield": "roles",
                    "role": "Accounts User",
                }
            ).insert()
            frappe.clear_cache(user=caller)
        doc = frappe.get_doc("Donation Campaign", (campaign or self.campaign).name).as_dict()
        request = SimpleNamespace(  # Mock justified: Infrastructure (security decorator reads it)
            method="POST", path="/api/method/run_doc_method", headers={}, remote_addr="127.0.0.1",
            environ={}, args={}, form={}, get_data=lambda *a, **k: b"{}", content_length=2,
        )
        previous_user, previous_request = frappe.session.user, getattr(frappe.local, "request", None)
        previous_response = frappe.local.response
        frappe.set_user(user if isinstance(user, str) else user.name)
        frappe.local.request = request  # Mock justified: Infrastructure
        frappe.local.response = frappe._dict(docs=[])  # Mock justified: Infrastructure - request-local response
        try:
            run_doc_method(method="get_project_summary", docs=json.dumps(doc, default=str))
            # serialised as the HTTP layer does, so the test sees the wire shape
            return json.loads(frappe.as_json(frappe.local.response.get("message")))
        finally:
            frappe.set_user(previous_user)
            frappe.local.request = previous_request  # Mock justified: Infrastructure (restore)
            frappe.local.response = previous_response  # Mock justified: Infrastructure (restore)

    def _claim_names_2546(self, summary):
        return [e.get("name") for e in (summary or {}).get("expenses", [])]

    # ---------------------------------------------------------------- tests
    def test_precondition_board_member_of_a_cannot_read_the_claim_of_b(self):
        self.assertFalse(
            frappe.has_permission("Expense Claim", "read", doc=self.claim_b.name, user=self.board_a.user),
            "control: the premise of the issue",
        )

    def test_a_board_member_of_a_sees_no_claim_of_chapter_b(self):
        summary = self._summary_as_2546(self.board_a.user)
        self.assertNotIn(self.claim_b.name, self._claim_names_2546(summary))
        self.assertNotIn(self.claim_b.name, json.dumps(summary, default=str))
        self.assertEqual(flt(summary["total_expenses"]), 0)

    def test_a_seat_without_accounts_user_is_refused_the_summary(self):
        """The board profile no longer carries Accounts User, which is what let a seat open a campaign's
        project summary. Now the campaign check refuses it, so it sees nothing at all."""
        board = self.create_test_board_member(self.chapter_a.name, permissions_level="Financial")
        self.assertNotIn("Accounts User", frappe.get_roles(board.user), "setup: seat still holds the role")
        with self.assertRaises(frappe.PermissionError):
            self._summary_as_2546(board.user)

    def test_a_caller_with_read_on_the_claim_still_sees_it(self):
        # control: Verenigingen Administrator (reads every claim and the campaign) must still list it
        summary = self._summary_as_2546(self.admin)
        self.assertIn(self.claim_b.name, self._claim_names_2546(summary))
        self.assertEqual(flt(summary["total_expenses"]), flt(self.claim_b.total_claimed_amount))

    def test_a_board_member_of_b_sees_the_claim_of_b(self):
        # control with a real row for the wrong fix (hide-everything) to find
        board_b = self._seat_with_accounts_user(self.chapter_b, "Financial")
        self.assertTrue(
            frappe.has_permission("Expense Claim", "read", doc=self.claim_b.name, user=board_b.user),
            "precondition",
        )
        self.assertIn(self.claim_b.name, self._claim_names_2546(self._summary_as_2546(board_b.user)))

    def test_a_volunteer_owning_the_campaign_sees_no_claim_of_chapter_b(self):
        """Donation Campaign grants read to All with if_owner, so the campaign's own creator passes
        the doc check without the Accounts User role. Before #2562 any volunteer got there by posting
        owner=themselves (measured on develop: they got the claim); that route is now refused, so the
        caller here really owns the row."""
        caller = self._staffexp_user("Verenigingen Volunteer", "forger")
        self.assertFalse(
            frappe.has_permission("Expense Claim", "read", doc=self.claim_b.name, user=caller.name),
            "precondition: the caller cannot read the claim",
        )
        summary = self._summary_as_2546(caller.name, own_campaign=True)
        self.assertNotIn(self.claim_b.name, json.dumps(summary, default=str))
        self.assertEqual(flt(summary["total_expenses"]), 0)

    def test_a_caller_without_expense_claim_read_gets_an_empty_list_not_an_error(self):
        """The doctype-level pre-check: get_list would raise for a caller with no Expense Claim role,
        which would also tell them apart from a project without claims. Only roles that pass the
        security tier and the campaign check (via owning the campaign) are in play here."""
        caller = self.create_test_user(
            email=f"x2546-noread-{self.token}@test.com", roles=["Verenigingen Volunteer"]
        )
        self.assertFalse(
            self.act_as(caller, lambda: frappe.has_permission("Expense Claim", "read")),
            "precondition: no doctype-level Expense Claim read",
        )
        summary = self._summary_as_2546(caller.name, own_campaign=True)
        self.assertEqual(summary["expenses"], [])
        self.assertEqual(flt(summary["total_expenses"]), 0)

    def test_guest_cannot_reach_the_method_even_owning_the_campaign(self):
        with self.assertRaises(frappe.PermissionError):
            self._summary_as_2546("Guest", own_campaign=True)

    def test_the_project_row_does_not_carry_the_claim_rollup(self):
        """Project.total_expense_claim is the sum of EVERY submitted claim on the project, and
        gross_margin / per_gross_margin are derived from it (HRMS EmployeeProject)."""
        stored = frappe.db.get_value("Project", self.project.name, "total_expense_claim")
        self.assertEqual(flt(stored), flt(self.claim_b.total_sanctioned_amount), "precondition: it is rolled up")
        project = self._summary_as_2546(self.board_a.user)["project"]
        for fieldname in ("total_expense_claim", "gross_margin", "per_gross_margin"):
            self.assertNotIn(fieldname, project, fieldname)
        self.assertEqual(project.get("name"), self.project.name, "control: the project is still described")

    def test_summary_does_not_differ_by_whether_foreign_claims_exist(self):
        """Existence oracle, on every channel: a second campaign whose project has NO claim."""
        other_project = frappe.get_doc(
            {"doctype": "Project", "project_name": f"P2546b {self.token}", "company": self.company,
             "status": "Open"}
        ).insert()
        self._track_test_document("Project", other_project.name, priority=7)
        other_campaign = self._campaign_2546(other_project)

        def observe(campaign):
            log_before = len(frappe.local.message_log)
            errors_before = frappe.db.count("Error Log")
            summary = self._summary_as_2546(self.board_a.user, campaign=campaign)
            return {
                "expenses": summary["expenses"],
                "total_expenses": summary["total_expenses"],
                "tasks": summary["tasks"],
                "project_keys": sorted(summary["project"]),
                "rollup": [flt(summary["project"].get(k)) for k in ("gross_margin", "per_gross_margin")],
                "message_log": len(frappe.local.message_log) - log_before,
                "error_logs": frappe.db.count("Error Log") - errors_before,
            }

        self.assertEqual(observe(self.campaign), observe(other_campaign))
