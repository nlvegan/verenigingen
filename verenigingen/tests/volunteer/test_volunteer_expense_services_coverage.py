"""
Coverage-focused tests for the three volunteer-expense service modules:

1. services/volunteer/expense_submission_service.py
   - VolunteerExpenseSubmissionService organization-access / cost-center /
     receipt-attach / grouped-submission branches against real DB fixtures.
2. services/volunteer/volunteer_expense_portal_utils.py
   - statistics, organizations, validation, status mapping, context building.
3. services/volunteer/native_expense_helpers.py
   - approver lookup / employee-approver sync / setup validation / readiness,
     including the literal-format-string prod bugs fixed in this sweep.

All tests use real Volunteer/Member/Chapter/Team/Expense Category fixtures
created via the canonical EnhancedTestCase factories. Expected values are
derived from the data each test creates. No business-logic mocking.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.cost_center_test_helpers import (
    create_isolated_test_company,
    delete_all_cost_centers,
)


# ---------------------------------------------------------------------------
# Shared fixture helpers
# ---------------------------------------------------------------------------
class _ExpenseFixtureMixin:
    """Helpers shared across the expense-service test classes."""

    def _company(self):
        return frappe.db.get_single_value("Verenigingen Settings", "company") or "_Test Company"

    def _expense_account(self):
        """Return a leaf account with ``account_type == "Expense Account"`` for the
        configured company, creating one if the company's CoA has none.

        ExpenseCategory.validate_expense_account requires exactly
        ``account_type == "Expense Account"`` -- NOT the broader
        ``root_type == "Expense"`` superset (which also covers Cost of Goods Sold,
        Depreciation, Stock Adjustment, ... whose account_type is blank/other).
        Querying root_type with no order_by returned an arbitrary, often invalid,
        row under the shared-DB CI shard. But filtering on account_type alone is
        also fragile: the CI company's CoA may contain NO leaf typed
        "Expense Account" at all, so the lookup returns None. We therefore
        get-or-create: reuse an existing valid account when present, otherwise
        create a deterministic leaf under the company's Expense group. This is
        order-independent and CoA-independent.
        """
        company = self._company()
        acct = frappe.db.get_value(
            "Account",
            {"company": company, "account_type": "Expense Account", "is_group": 0},
            "name",
        )
        if acct:
            return acct

        parent = frappe.db.get_value(
            "Account",
            {"company": company, "root_type": "Expense", "is_group": 1},
            "name",
        )
        self.assertIsNotNone(parent, "Test company must have an Expense group account")
        account = frappe.new_doc("Account")
        account.account_name = f"Test Expense {frappe.generate_hash(length=6)}"
        account.company = company
        account.parent_account = parent
        account.root_type = "Expense"
        account.account_type = "Expense Account"
        account.is_group = 0
        account.insert()
        self.factory.track_document("Account", account.name, priority=0)
        return account.name

    def _make_expense_category(self, *, with_account=True, policy_covered=0, is_active=1, name_hint="Cat"):
        """Create a real Expense Category and track it for cleanup.

        expense_account is a mandatory field on Expense Category, so even the
        ``with_account=False`` variant must be inserted WITH an account and then
        have it cleared via db.set_value to exercise the missing-account branch.
        """
        cat = frappe.new_doc("Expense Category")
        # category_name carries the descriptive label; use a keyword-bearing hint
        # so the policy keyword-matching fallback can be exercised deterministically.
        cat.category_name = f"{name_hint} {frappe.generate_hash(length=6)}"
        cat.is_active = is_active
        cat.policy_covered = policy_covered
        cat.expense_account = self._expense_account()
        cat.insert(ignore_permissions=True)
        self.factory.track_document("Expense Category", cat.name, priority=0)
        if not with_account:
            frappe.db.set_value("Expense Category", cat.name, "expense_account", "")
            cat.reload()
        return cat

    def _add_chapter_member(self, chapter_name, member_name):
        """Attach a member to a chapter via the Chapter Member child table.

        Runs as the default test user (Administrator), so no permission bypass
        is needed.
        """
        chapter = frappe.get_doc("Chapter", chapter_name)
        chapter.append("members", {"member": member_name, "enabled": 1})
        chapter.save()
        return chapter

    def _make_employee(self, *, expense_approver=None, name_hint="EmpApr"):
        """Create a minimal real Employee (no expense_approver by default)."""
        gender = frappe.db.get_value("Gender", {}, "name") or "Other"
        emp = frappe.new_doc("Employee")
        emp.first_name = f"{name_hint}{frappe.generate_hash(length=5)}"
        emp.gender = gender
        emp.date_of_birth = "1990-01-01"
        emp.date_of_joining = "2020-01-01"
        emp.status = "Active"
        emp.company = self._company()
        if expense_approver:
            emp.expense_approver = expense_approver
        emp.insert(ignore_permissions=True)
        self.factory.track_document("Employee", emp.name, priority=0)
        return emp


# ---------------------------------------------------------------------------
# 1. VolunteerExpenseSubmissionService — access / cost-center / receipts
# ---------------------------------------------------------------------------
class TestExpenseSubmissionServiceDeep(_ExpenseFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="ExpDeep", last_name="Test")
        self.volunteer = self.create_test_volunteer(member_name=self.member.name)

    def _svc(self):
        from verenigingen.services.volunteer.expense_submission_service import (
            get_expense_submission_service,
        )

        return get_expense_submission_service(self.volunteer.name)

    # -- volunteer_name property resolution --

    def test_volunteer_name_returns_explicit(self):
        svc = self._svc()
        self.assertEqual(svc.volunteer_name, self.volunteer.name)

    def test_volunteer_doc_lazy_load(self):
        svc = self._svc()
        self.assertEqual(svc.volunteer_doc.name, self.volunteer.name)

    def test_settings_and_company_properties(self):
        svc = self._svc()
        self.assertIsNotNone(svc.settings)
        self.assertEqual(svc.company, self._company())

    # -- _validate_request: additional expense line validation --

    def test_validate_request_bad_additional_line(self):
        from verenigingen.services.volunteer.expense_submission_service import (
            ExpenseSubmissionRequest,
        )

        cat = self._make_expense_category()
        svc = self._svc()
        req = ExpenseSubmissionRequest(
            description="Primary",
            amount=10.0,
            expense_date="2025-01-01",
            organization_type="National",
            category=cat.name,
            additional_expenses=[{"description": "", "amount": 0, "category": cat.name}],
        )
        errors = svc._validate_request(req)
        # additional line is line 2, missing description -> error referencing "Line 2"
        self.assertTrue(any("Line 2" in e for e in errors), errors)

    def test_validate_expense_line_missing_account(self):
        svc = self._svc()
        cat = self._make_expense_category(with_account=False)
        err = svc._validate_expense_line({"description": "x", "amount": 5, "category": cat.name}, 3)
        self.assertIsNotNone(err)
        self.assertIn("expense account", err.lower())

    def test_validate_expense_line_valid(self):
        svc = self._svc()
        cat = self._make_expense_category()
        err = svc._validate_expense_line({"description": "x", "amount": 5, "category": cat.name}, 2)
        self.assertIsNone(err)

    # -- _validate_organization_access: chapter --

    def test_chapter_access_denied_without_membership(self):
        chapter = self.ensure_test_chapter("ExpAccessChap")
        svc = self._svc()
        err = svc._validate_chapter_access(chapter.name)
        self.assertIsNotNone(err)
        self.assertIn("Chapter membership required", err)

    def test_chapter_access_allowed_with_membership(self):
        chapter = self.ensure_test_chapter("ExpAccessChap2")
        self._add_chapter_member(chapter.name, self.member.name)
        svc = self._svc()
        self.assertIsNone(svc._validate_chapter_access(chapter.name))

    # -- #2601: the chapter pre-check applies the Expense Claim hook's rule (#2528) --

    def _row(self, chapter_name):
        return frappe.db.get_value(
            "Chapter Member",
            {"parent": chapter_name, "member": self.member.name},
            ["enabled", "status"],
            as_dict=True,
        )

    def test_chapter_access_refuses_pending_request_with_specific_message(self):
        """Pending row written by the REAL request_to_join flow."""
        chapter = self.ensure_test_chapter("ExpAccessPending")
        frappe.get_doc("Chapter", chapter.name).member_manager.request_to_join(self.member.name, notify=False)
        row = self._row(chapter.name)
        self.assertEqual(row.status, "Pending", "fixture: request_to_join did not leave a Pending row")
        err = self._svc()._validate_chapter_access(chapter.name)
        self.assertIsNotNone(err)
        self.assertIn("not active", err)
        self.assertIn(chapter.name, err)

    def test_chapter_access_refuses_disabled_row_with_specific_message(self):
        """enabled=0 row written by the REAL remove_member(permanent=False) flow."""
        chapter = self.ensure_test_chapter("ExpAccessDisabled")
        self._add_chapter_member(chapter.name, self.member.name)
        frappe.get_doc("Chapter", chapter.name).member_manager.remove_member(
            self.member.name, leave_reason="left", notify=False
        )
        self.assertEqual(self._row(chapter.name).enabled, 0, "fixture: remove_member left the row enabled")
        err = self._svc()._validate_chapter_access(chapter.name)
        self.assertIsNotNone(err)
        self.assertIn("not active", err)

    def test_chapter_access_refuses_inactive_status_row(self):
        """PROBE SHORTCUT: status='Inactive' is set with db.set_value, standing in for the
        termination writer (enabled=0/status=Inactive); the enabled=1 variant isolates `status`."""
        chapter = self.ensure_test_chapter("ExpAccessInactive")
        self._add_chapter_member(chapter.name, self.member.name)
        frappe.db.set_value(
            "Chapter Member",
            {"parent": chapter.name, "member": self.member.name},
            "status",
            "Inactive",
        )
        self.assertEqual(self._row(chapter.name).enabled, 1)
        err = self._svc()._validate_chapter_access(chapter.name)
        self.assertIsNotNone(err)
        self.assertIn("not active", err)

    def test_chapter_access_active_row_control_and_no_membership_wording_kept(self):
        """Control: a real Active enabled row passes; no row keeps the original message."""
        chapter = self.ensure_test_chapter("ExpAccessControl")
        self.assertIn("Chapter membership required", self._svc()._validate_chapter_access(chapter.name))
        self._add_chapter_member(chapter.name, self.member.name)
        row = self._row(chapter.name)
        self.assertEqual((row.enabled, row.status), (1, "Active"))
        self.assertIsNone(self._svc()._validate_chapter_access(chapter.name))

    # -- _validate_organization_access: team --

    def test_team_access_denied_without_membership(self):
        team = self.create_test_team(team_name="ExpAccessTeam")
        svc = self._svc()
        err = svc._validate_team_access(team.name)
        self.assertIsNotNone(err)
        self.assertIn("Team membership required", err)

    def test_team_access_allowed_with_membership(self):
        team = self.create_test_team(team_name="ExpAccessTeam2")
        self.create_test_team_member(team.name, self.volunteer.name)
        svc = self._svc()
        self.assertIsNone(svc._validate_team_access(team.name))

    # -- _validate_national_access --

    def test_national_access_policy_covered_allowed(self):
        cat = self._make_expense_category(policy_covered=1, name_hint="Travel")
        svc = self._svc()
        # policy_covered=1 -> allowed regardless of board membership
        self.assertIsNone(svc._validate_national_access(cat.name))

    def test_national_access_no_board_chapter_configured(self):
        # When national_board_chapter is not set, non-policy national expense is allowed.
        if frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter"):
            self.skipTest("national_board_chapter configured on this site")
        cat = self._make_expense_category(policy_covered=0, name_hint="Luxury")
        svc = self._svc()
        self.assertIsNone(svc._validate_national_access(cat.name))

    # -- #2704: the national-board pre-check applies the #2528 rule (enabled AND Active) --

    def _seat_on_national_board_2704(self, state):
        """Point national_board_chapter at a fresh chapter and leave the filer's row in ``state``,
        written by the real flow: request_to_join (Pending), the Member suspend writer
        (enabled=1, Inactive), remove_member(permanent=False) (enabled=0), or add (Active)."""
        from verenigingen.events.subscribers.member_subscribers import _update_chapter_membership_status

        chapter = self.ensure_test_chapter(f"Nat2704{state}")
        previous = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", chapter.name)
        self.addCleanup(
            frappe.db.set_single_value, "Verenigingen Settings", "national_board_chapter", previous
        )
        if state == "pending":
            frappe.get_doc("Chapter", chapter.name).member_manager.request_to_join(
                self.member.name, notify=False
            )
        else:
            self._add_chapter_member(chapter.name, self.member.name)
        if state == "suspended":
            _update_chapter_membership_status(self.member, "Suspended")
        elif state == "removed":
            frappe.get_doc("Chapter", chapter.name).member_manager.remove_member(
                self.member.name, leave_reason="left", notify=False
            )
        row = frappe.db.get_value(
            "Chapter Member",
            {"parent": chapter.name, "member": self.member.name},
            ["enabled", "status"],
            as_dict=True,
        )
        expected = {
            "pending": (1, "Pending"),
            "suspended": (1, "Inactive"),
            "removed": (0, None),
            "active": (1, "Active"),
        }[state]
        self.assertEqual(row.enabled, expected[0], f"fixture: {state} row {row}")
        if expected[1]:
            self.assertEqual(row.status, expected[1], f"fixture: {state} row {row}")
        return chapter

    def _national_error_2704(self, state):
        self._seat_on_national_board_2704(state)
        cat = self._make_expense_category(policy_covered=0, name_hint="Luxury")
        return self._svc()._validate_national_access(cat.name)

    def test_national_access_active_board_row_control_passes(self):
        self.assertIsNone(self._national_error_2704("active"))

    def test_national_access_refuses_pending_board_row(self):
        err = self._national_error_2704("pending")
        self.assertIsNotNone(err)
        self.assertIn("National board membership required", err)

    def test_national_access_refuses_suspended_board_row(self):
        """enabled=1, status=Inactive: what the Member suspend writer really leaves."""
        err = self._national_error_2704("suspended")
        self.assertIsNotNone(err)
        self.assertIn("National board membership required", err)

    def test_national_access_refuses_removed_board_row(self):
        err = self._national_error_2704("removed")
        self.assertIsNotNone(err)
        self.assertIn("National board membership required", err)

    # -- _is_policy_covered_expense database vs keyword --

    def test_is_policy_covered_db_field(self):
        cat = self._make_expense_category(policy_covered=1, name_hint="Luxury")
        svc = self._svc()
        self.assertTrue(svc._is_policy_covered_expense(cat.name))

    def test_is_policy_covered_keyword_only(self):
        svc = self._svc()
        # category that does not exist as a doctype -> falls to keyword matching
        self.assertTrue(svc._is_policy_covered_expense("Phone bill"))
        self.assertFalse(svc._is_policy_covered_expense("Gala tickets"))

    # -- _validate_organization_access dispatch --

    def test_validate_org_access_dispatch_chapter(self):
        from verenigingen.services.volunteer.expense_submission_service import (
            ExpenseSubmissionRequest,
        )

        chapter = self.ensure_test_chapter("ExpDispatchChap")
        svc = self._svc()
        req = ExpenseSubmissionRequest(
            description="x",
            amount=1,
            expense_date="2025-01-01",
            organization_type="Chapter",
            category="y",
            chapter=chapter.name,
        )
        # no membership -> error returned
        self.assertIsNotNone(svc._validate_organization_access(req))

    # -- _resolve_organization national requires board chapter --

    def test_resolve_organization_national_no_board_raises(self):
        from verenigingen.services.volunteer.expense_submission_service import (
            ExpenseSubmissionRequest,
        )

        if frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter"):
            self.skipTest("national_board_chapter configured on this site")
        svc = self._svc()
        req = ExpenseSubmissionRequest(
            description="x",
            amount=1,
            expense_date="2025-01-01",
            organization_type="National",
            category="y",
        )
        with self.assertRaises(frappe.ValidationError):
            svc._resolve_organization(req)

    # -- _get_cost_center returns a real cost center --

    def test_get_cost_center_national(self):
        from verenigingen.services.volunteer.expense_submission_service import (
            ExpenseSubmissionRequest,
        )

        svc = self._svc()
        req = ExpenseSubmissionRequest(
            description="x",
            amount=1,
            expense_date="2025-01-01",
            organization_type="National",
            category="y",
        )
        cc = svc._get_cost_center(req)
        self.assertTrue(frappe.db.exists("Cost Center", cc))

    # -- _attach_receipt: real base64 attach success --

    def test_attach_base64_receipt_creates_file(self):
        """The base64 branch decodes content and inserts a real File attached to
        the expense claim name (File does not enforce attached_to_name existence)."""
        import base64

        svc = self._svc()
        claim_name = f"EC-RCPT-{frappe.generate_hash(length=8)}"
        content = base64.b64encode(b"hello-receipt").decode()

        with self.assertNoErrorLog():
            res = svc._attach_receipt(
                claim_name,
                {"file_content": content, "file_name": "receipt.png"},
            )

        self.assertTrue(res["success"], res)
        # A real File row exists attached to that claim name with the decoded content.
        file_name = frappe.db.get_value(
            "File",
            {"attached_to_doctype": "Expense Claim", "attached_to_name": claim_name},
            "name",
        )
        self.assertIsNotNone(file_name)
        self.factory.track_document("File", file_name, priority=0)

    def test_attach_frappe_file_format_dispatch(self):
        """The Frappe-upload branch (file_url + frappe_file_name) re-points an
        existing File at the expense claim."""
        svc = self._svc()
        # Create a real File first by attaching it (via the base64 helper) to a
        # throwaway claim name, then re-point it through the Frappe-upload branch.
        import base64

        seed_claim = f"EC-SEED-{frappe.generate_hash(length=8)}"
        # Use a .png name: Frappe validates PDF headers, so junk .pdf bytes are
        # rejected; .png content is not header-validated here.
        svc._attach_receipt(
            seed_claim,
            {"file_content": base64.b64encode(b"seed-bytes").decode(), "file_name": "upload.png"},
        )
        src_name = frappe.db.get_value(
            "File",
            {"attached_to_doctype": "Expense Claim", "attached_to_name": seed_claim},
            "name",
        )
        self.assertIsNotNone(src_name)
        self.factory.track_document("File", src_name, priority=0)
        src = frappe.get_doc("File", src_name)

        claim_name = f"EC-RCPT2-{frappe.generate_hash(length=8)}"
        with self.assertNoErrorLog():
            res = svc._attach_receipt(
                claim_name,
                {"file_url": src.file_url, "frappe_file_name": src.name},
            )
        self.assertTrue(res["success"], res)
        src.reload()
        self.assertEqual(src.attached_to_doctype, "Expense Claim")
        self.assertEqual(src.attached_to_name, claim_name)

    def test_attach_receipt_no_valid_format(self):
        svc = self._svc()
        res = svc._attach_receipt("EC-NONEXISTENT", {"unrelated": "data"})
        self.assertFalse(res["success"])
        self.assertIn("error", res)

    # -- submit_multiple_expenses_grouped: validation aggregation --

    def test_grouped_validation_errors(self):
        svc = self._svc()
        # missing required fields -> aggregated validation errors, no claims
        result = svc.submit_multiple_expenses_grouped(
            [{"description": "", "amount": 0, "expense_date": "", "organization_type": "", "category": ""}]
        )
        self.assertFalse(result.success)
        self.assertTrue(result.errors)

    def test_grouped_total_amount_limit(self):
        from frappe.utils import today

        cat = self._make_expense_category(name_hint="Travel")
        svc = self._svc()
        # Three per-line-valid lines (each <= 5,000, recent date) whose sum
        # exceeds 10,000 -> rejected by the aggregate total-amount guard.
        expenses = [
            {
                "description": f"Line{i}",
                "amount": 4000,
                "expense_date": today(),
                "organization_type": "National",
                "category": cat.name,
            }
            for i in range(3)
        ]
        result = svc.submit_multiple_expenses_grouped(expenses)
        self.assertFalse(result.success)
        self.assertIn("10,000", result.error_message)

    def test_grouped_invalid_input_type(self):
        svc = self._svc()
        result = svc.submit_multiple_expenses_grouped("not-a-list")
        self.assertFalse(result.success)

    # -- submit_expense: service-level volunteer parameter tampering (L167) --

    def test_submit_expense_volunteer_tampering_raises(self):
        """submit_expense raises PermissionError when expense_data.volunteer does
        not match the service's own volunteer (parameter tampering).

        This is the SERVICE-level guard. The @self_service_api decorator on the
        portal wrapper (templates/pages/volunteer/expenses.submit_expense) denies
        a mismatched caller EARLIER with a different message ("Self-service
        operations can only be performed on your own data"), so the service-level
        throw is only reachable via a direct service call like this one.
        organization_type="National" keeps _validate_request passing so control
        reaches the tampering check.
        """
        other_member = self.create_test_member(first_name="Tamper", last_name="Target")
        other_volunteer = self.create_test_volunteer(member_name=other_member.name)

        svc = self._svc()  # bound to self.volunteer
        expense_data = {
            "description": "Tampered submission",
            "amount": 25.0,
            "expense_date": "2025-01-01",
            "organization_type": "National",
            "category": "Whatever",
            "volunteer": other_volunteer.name,  # mismatch -> tampering
        }

        with self.assertRaises(frappe.PermissionError) as ctx:
            svc.submit_expense(expense_data)
        self.assertIn("tampering detected", str(ctx.exception))

    # -- get_or_create_expense_type: category exists but no expense account (L204) --

    def test_get_or_create_expense_type_no_account_raises(self):
        """get_or_create_expense_type raises ValidationError when the Expense
        Category exists but has no expense_account configured.

        expense_account is reqd=1 on Expense Category, so this defensive branch is
        only reached when the link is cleared after creation (e.g. the linked
        account was deleted). The existing sibling tests only cover the
        category-not-found branch (L195), not this missing-account branch (L204).
        """
        from verenigingen.services.volunteer.volunteer_expense_setup import (
            get_or_create_expense_type,
        )

        cat = self._make_expense_category(with_account=False, name_hint="NoAcct")
        with self.assertRaises(frappe.ValidationError) as ctx:
            get_or_create_expense_type(cat.name)
        self.assertIn("does not have an expense account", str(ctx.exception))


# ---------------------------------------------------------------------------
# 2. volunteer_expense_portal_utils
# ---------------------------------------------------------------------------
class TestVolunteerExpensePortalUtils(_ExpenseFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="PortalUtil", last_name="Test")
        self.volunteer = self.create_test_volunteer(member_name=self.member.name)

    # -- statistics --

    def test_get_empty_statistics_shape(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_empty_statistics,
        )

        stats = get_empty_statistics()
        for key in (
            "total_submitted",
            "total_approved",
            "pending_amount",
            "pending_count",
            "approved_count",
            "total_count",
        ):
            self.assertEqual(stats[key], 0)

    def test_statistics_no_employee_returns_empty(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_volunteer_expense_statistics,
        )

        # Fresh volunteer has no employee_id.
        self.assertFalse(self.volunteer.employee_id)
        stats, debug = get_volunteer_expense_statistics(self.volunteer.name)
        self.assertEqual(stats["total_count"], 0)
        self.assertIn("No employee_id", debug)

    def test_statistics_nonexistent_volunteer(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_volunteer_expense_statistics,
        )

        stats, debug = get_volunteer_expense_statistics("NONEXISTENT-VOL-XYZ")
        self.assertEqual(stats["total_count"], 0)
        self.assertIn("not found", debug)

    # -- organizations --

    def test_get_volunteer_organizations_chapter_and_team(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_volunteer_organizations,
        )

        chapter = self.ensure_test_chapter("PortalOrgChap")
        self._add_chapter_member(chapter.name, self.member.name)
        team = self.create_test_team(team_name="PortalOrgTeam")
        self.create_test_team_member(team.name, self.volunteer.name)

        orgs = get_volunteer_organizations(self.volunteer.name)
        chapter_names = [c["name"] for c in orgs["chapters"]]
        team_names = [t["name"] for t in orgs["teams"]]
        self.assertIn(chapter.name, chapter_names)
        self.assertIn(team.name, team_names)

    def test_get_volunteer_organizations_omits_pending_chapter_keeps_active(self):
        """#2601 sibling: a chapter the filer is only Pending in (REAL request_to_join) is not
        offered in the portal dropdown, since the expense hook would refuse it; an Active one is."""
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_volunteer_organizations,
        )

        active = self.ensure_test_chapter("PortalOrgActive")
        self._add_chapter_member(active.name, self.member.name)
        pending = self.ensure_test_chapter("PortalOrgPending")
        frappe.get_doc("Chapter", pending.name).member_manager.request_to_join(self.member.name, notify=False)
        status = frappe.db.get_value(
            "Chapter Member", {"parent": pending.name, "member": self.member.name}, "status"
        )
        self.assertEqual(status, "Pending", "fixture: request_to_join did not leave a Pending row")

        names = [c["name"] for c in get_volunteer_organizations(self.volunteer.name)["chapters"]]
        self.assertIn(active.name, names)
        self.assertNotIn(pending.name, names)

    def test_get_volunteer_organizations_nonexistent(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_volunteer_organizations,
        )

        orgs = get_volunteer_organizations("NONEXISTENT-VOL-ORG")
        self.assertEqual(orgs, {"chapters": [], "teams": []})

    # -- categories / thresholds / national --

    def test_get_expense_categories_active_only(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_expense_categories,
        )

        active = self._make_expense_category(is_active=1, name_hint="ActiveCat")
        inactive = self._make_expense_category(is_active=0, name_hint="InactiveCat")
        names = [c["name"] for c in get_expense_categories()]
        self.assertIn(active.name, names)
        self.assertNotIn(inactive.name, names)

    def test_get_approval_thresholds(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_approval_thresholds,
        )

        # #1651: the hardcoded 100/500 were a false premise (nothing enforced them); the
        # thresholds are now the per-chapter limits, keyed by chapter
        chapter = self.ensure_test_chapter("ExpThreshChap")
        frappe.db.set_value(
            "Chapter",
            chapter.name,
            {"board_member_approval_limit": 111, "financial_role_approval_limit": 222},
            update_modified=False,
        )
        t = get_approval_thresholds()
        self.assertNotIn("basic_limit", t)
        self.assertEqual(t[chapter.name], {"regular_limit": 111, "financial_limit": 222})

    def test_get_national_chapter_none_when_unset(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_national_chapter,
        )

        if frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter"):
            self.skipTest("national_board_chapter configured on this site")
        self.assertIsNone(get_national_chapter())

    # -- status mapping / status class --

    def test_map_status_combinations(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            map_erpnext_status_to_volunteer_status,
        )

        self.assertEqual(map_erpnext_status_to_volunteer_status("Draft"), "Draft")
        self.assertEqual(map_erpnext_status_to_volunteer_status("Submitted", "Approved"), "Approved")
        self.assertEqual(map_erpnext_status_to_volunteer_status("Submitted", "Rejected"), "Rejected")
        self.assertEqual(map_erpnext_status_to_volunteer_status("Submitted", None), "Submitted")
        self.assertEqual(map_erpnext_status_to_volunteer_status("Paid"), "Reimbursed")
        self.assertEqual(map_erpnext_status_to_volunteer_status("Cancelled"), "Rejected")
        self.assertEqual(map_erpnext_status_to_volunteer_status("Weird"), "Weird")

    def test_get_status_class(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_status_class,
        )

        self.assertEqual(get_status_class("Approved"), "badge-success")
        self.assertEqual(get_status_class("Rejected"), "badge-danger")
        self.assertEqual(get_status_class("Unknown"), "badge-secondary")

    # -- get_volunteer_expenses_from_claims --

    def test_expenses_from_claims_no_employee(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_volunteer_expenses_from_claims,
        )

        self.assertEqual(get_volunteer_expenses_from_claims(self.volunteer.name), [])

    def test_expenses_from_claims_nonexistent(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_volunteer_expenses_from_claims,
        )

        self.assertEqual(get_volunteer_expenses_from_claims("NONEXISTENT-VOL-CLM"), [])

    # -- is_policy_covered_expense (module-level) --

    def test_module_is_policy_covered_db_field(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            is_policy_covered_expense,
        )

        cat = self._make_expense_category(policy_covered=1, name_hint="Luxury")
        self.assertTrue(is_policy_covered_expense(cat.name))

    def test_module_is_policy_covered_keyword(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            is_policy_covered_expense,
        )

        cat = self._make_expense_category(policy_covered=0, name_hint="Travel")
        self.assertTrue(is_policy_covered_expense(cat.name))

    def test_module_is_policy_covered_nonexistent_category(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            is_policy_covered_expense,
        )

        # get_doc on a missing category -> exception path -> returns False.
        # The function logs a "Policy Coverage Check" error, which is the
        # documented behaviour; mark it expected so the tearDown guard ignores it.
        self.expectErrorLog("Policy Coverage Check")
        self.assertFalse(is_policy_covered_expense("NONEXISTENT-CATEGORY-XYZ"))

    # -- validate_expense_data (rich validator) --

    def test_validate_expense_data_all_good(self):
        from frappe.utils import today

        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            validate_expense_data,
        )

        cat = self._make_expense_category(name_hint="Travel")
        errors = validate_expense_data(
            {
                "description": "Train",
                "amount": 25,
                "expense_date": today(),
                "organization_type": "National",
                "category": cat.name,
            },
            1,
        )
        self.assertEqual(errors, [])

    def test_validate_expense_data_amount_too_high(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            validate_expense_data,
        )

        cat = self._make_expense_category(name_hint="Travel")
        errors = validate_expense_data(
            {
                "description": "Pricey",
                "amount": 6000,
                "expense_date": "2025-01-01",
                "organization_type": "National",
                "category": cat.name,
            },
            1,
        )
        self.assertTrue(any(e["field"] == "amount" for e in errors))

    def test_validate_expense_data_future_date(self):
        from frappe.utils import add_days, getdate, today

        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            validate_expense_data,
        )

        cat = self._make_expense_category(name_hint="Travel")
        future = add_days(getdate(today()), 5)
        errors = validate_expense_data(
            {
                "description": "Future",
                "amount": 10,
                "expense_date": str(future),
                "organization_type": "National",
                "category": cat.name,
            },
            1,
        )
        self.assertTrue(any("future" in e["error"].lower() for e in errors))

    def test_validate_expense_data_invalid_amount_format(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            validate_expense_data,
        )

        errors = validate_expense_data(
            {
                "description": "Bad",
                "amount": "not-a-number",
                "expense_date": "2025-01-01",
                "organization_type": "National",
                "category": None,
            },
            1,
        )
        self.assertTrue(any(e["field"] == "amount" for e in errors))

    def test_validate_expense_data_invalid_category(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            validate_expense_data,
        )

        errors = validate_expense_data(
            {
                "description": "x",
                "amount": 10,
                "expense_date": "2025-01-01",
                "organization_type": "National",
                "category": "NONEXISTENT-CATEGORY-ABC",
            },
            2,
        )
        self.assertTrue(any(e["field"] == "category" for e in errors))

    def test_validate_expense_data_chapter_required(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            validate_expense_data,
        )

        cat = self._make_expense_category(name_hint="Travel")
        errors = validate_expense_data(
            {
                "description": "x",
                "amount": 10,
                "expense_date": "2025-01-01",
                "organization_type": "Chapter",
                "category": cat.name,
            },
            1,
        )
        self.assertTrue(any(e["field"] == "chapter" for e in errors))

    def test_validate_expense_data_bad_receipt_type(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            validate_expense_data,
        )

        cat = self._make_expense_category(name_hint="Travel")
        errors = validate_expense_data(
            {
                "description": "x",
                "amount": 10,
                "expense_date": "2025-01-01",
                "organization_type": "National",
                "category": cat.name,
                "receipt_attachment": {"file_name": "virus.exe"},
            },
            1,
        )
        self.assertTrue(any(e["field"] == "receipt_attachment" for e in errors))

    # -- theme settings fallback --

    def test_get_theme_settings_returns_object(self):
        from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
            get_theme_settings,
        )

        theme = get_theme_settings()
        # Either an Owl Theme Settings single or the fallback _dict; both expose
        # the keys the templates read. hasattr is True for ANY name on a _dict, so
        # read the value through .get(), which is None for a key that is not there.
        self.assertIsNotNone(theme.get("background_color"))


# ---------------------------------------------------------------------------
# 3. native_expense_helpers
# ---------------------------------------------------------------------------
class TestNativeExpenseHelpersDeep(_ExpenseFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="NativeHelp", last_name="Test")
        self.volunteer = self.create_test_volunteer(member_name=self.member.name)

    # -- get_volunteer_expense_approver: real volunteer (no assignments) --

    def test_get_approver_real_volunteer(self):
        from verenigingen.services.volunteer.native_expense_helpers import (
            get_volunteer_expense_approver,
        )

        # No financial seat anywhere above this volunteer: unassigned (#1650).
        self._pin_national_board_empty()
        self.assertIsNone(get_volunteer_expense_approver(self.volunteer.name))

    def _pin_national_board_empty(self):
        """No national board for this test (a leaked one could supply an approver)."""
        previous = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", None)
        self.addCleanup(
            frappe.db.set_single_value, "Verenigingen Settings", "national_board_chapter", previous
        )

    def _seat_a_treasurer_for(self, volunteer):
        """A real chapter treasurer (Financial seat) above ``volunteer``; returns their email."""
        chapter = self.ensure_test_chapter(f"DeepTreas{frappe.generate_hash(length=6)}")
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        chapter_doc.append("members", {"member": volunteer.member, "enabled": 1})
        chapter_doc.save()
        user = self.factory.create_user_with_roles(roles=["Verenigingen Volunteer"])
        member = self.create_test_member(first_name="DeepTreas", last_name="Seat")
        treasurer = self.create_test_volunteer(member_name=member.name)
        frappe.db.set_value("Volunteer", treasurer.name, "email", user.email)
        role = self.factory.ensure_throwaway_chapter_role(
            f"DeepFin{frappe.generate_hash(length=6)}", {"permissions_level": "Financial"}
        )
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        chapter_doc.append(
            "board_members",
            {
                "volunteer": treasurer.name,
                "chapter_role": role.name,
                "from_date": frappe.utils.today(),
                "is_active": 1,
            },
        )
        chapter_doc.save()
        return user.email

    def test_update_employee_approver_keeps_a_manual_approver_when_no_financial_seat(self):
        """#1650 ruling: with no Financial seat the refresh leaves Employee.expense_approver
        alone, so an approver set by hand survives. (Control: a Financial seat IS written,
        see test_update_employee_approver_writes_a_financial_seat_approver.)"""
        from verenigingen.services.volunteer.native_expense_helpers import (
            update_employee_approver,
        )

        self._pin_national_board_empty()
        manual_user = self.factory.create_user_with_roles(roles=["Verenigingen Volunteer"])
        emp = self._make_employee(expense_approver=manual_user.email)
        frappe.db.set_value("Volunteer", self.volunteer.name, "employee_id", emp.name)

        self.assertIsNone(update_employee_approver(self.volunteer.name))
        self.assertEqual(frappe.db.get_value("Employee", emp.name, "expense_approver"), manual_user.email)

    def test_update_employee_approver_writes_a_financial_seat_approver(self):
        from verenigingen.services.volunteer.native_expense_helpers import (
            update_employee_approver,
        )

        manual_user = self.factory.create_user_with_roles(roles=["Verenigingen Volunteer"])
        emp = self._make_employee(expense_approver=manual_user.email)
        frappe.db.set_value("Volunteer", self.volunteer.name, "employee_id", emp.name)
        treasurer_email = self._seat_a_treasurer_for(self.volunteer)

        self.assertEqual(update_employee_approver(self.volunteer.name), treasurer_email)
        self.assertEqual(frappe.db.get_value("Employee", emp.name, "expense_approver"), treasurer_email)

    # -- update_employee_approver: volunteer without employee_id --

    def test_update_employee_approver_no_employee_id(self):
        from verenigingen.services.volunteer.native_expense_helpers import (
            update_employee_approver,
        )

        # Pass the real Volunteer doc; it has no employee_id -> returns None.
        self.assertFalse(self.volunteer.employee_id)
        self.assertIsNone(update_employee_approver(self.volunteer))

    def test_update_employee_approver_employee_missing(self):
        from verenigingen.services.volunteer.native_expense_helpers import (
            update_employee_approver,
        )

        # Point at a non-existent employee id -> the exists() guard returns None.
        self.volunteer.employee_id = "EMP-DOES-NOT-EXIST"
        self.assertIsNone(update_employee_approver(self.volunteer))

    # -- validate_expense_approver_setup: shape + literal-format bug --

    def test_validate_setup_shape(self):
        from verenigingen.services.volunteer.native_expense_helpers import (
            validate_expense_approver_setup,
        )

        result = validate_expense_approver_setup()
        self.assertIn("valid", result)
        self.assertIsInstance(result["issues"], list)
        self.assertIsInstance(result["employees_without_approvers"], list)

    def test_validate_setup_issue_strings_are_formatted(self):
        """Regression: issue strings must interpolate counts, not emit literal
        '{len(...)}'.  Prior to the fix these were plain strings missing the
        f-prefix.  Seed a real Employee with NO expense_approver linked to a
        Volunteer so the 'employees_without_approvers' branch actually runs and
        produces an issue string -- otherwise the assertion loop is vacuous."""
        from verenigingen.services.volunteer.native_expense_helpers import (
            validate_expense_approver_setup,
        )

        emp = self._make_employee(expense_approver=None)
        frappe.db.set_value("Volunteer", self.volunteer.name, "employee_id", emp.name)

        result = validate_expense_approver_setup()

        # The seeded employee-without-approver must surface a diagnostic issue.
        self.assertTrue(
            result["employees_without_approvers"],
            "Seeded approver-less employee should appear in the validation result",
        )
        self.assertTrue(result["issues"], "A non-empty issues list is expected")

        # Every issue string must have its counts interpolated (no placeholders),
        # and at least one must carry the real digit count.
        for issue in result["issues"]:
            self.assertNotIn("{len(", issue, f"Unformatted placeholder leaked: {issue!r}")
            self.assertNotIn("{", issue, f"Unformatted placeholder leaked: {issue!r}")
        self.assertTrue(
            any("employees without expense approvers" in i and i[0].isdigit() for i in result["issues"]),
            f"Expected an interpolated count in: {result['issues']!r}",
        )

    # -- is_native_expense_system_ready --

    def test_is_ready_returns_bool(self):
        from verenigingen.services.volunteer.native_expense_helpers import (
            is_native_expense_system_ready,
        )

        self.assertIsInstance(is_native_expense_system_ready(), bool)

    # -- refresh_all_expense_approvers: message must be formatted --

    def test_refresh_all_message_formatted(self):
        """Regression: the success message must interpolate counts, not return
        the literal '{updated_count}'/'{error_count}' placeholders."""
        from verenigingen.services.volunteer.native_expense_helpers import (
            refresh_all_expense_approvers,
        )

        result = refresh_all_expense_approvers()
        self.assertTrue(result["success"])
        self.assertNotIn("{updated_count}", result["message"])
        self.assertNotIn("{error_count}", result["message"])
        # The interpolated counts should appear as their integer values.
        self.assertIn(str(result["updated"]), result["message"])

    def test_refresh_all_counts_a_volunteer_without_a_financial_seat_as_unassigned(self):
        """#1650: no Financial seat is not an error. Compared as a delta against a refresh
        run before the fixture exists, since other volunteers on the site also count."""
        from verenigingen.services.volunteer.native_expense_helpers import (
            refresh_all_expense_approvers,
        )

        self._pin_national_board_empty()
        baseline = refresh_all_expense_approvers()
        emp = self._make_employee(expense_approver=None)
        frappe.db.set_value("Volunteer", self.volunteer.name, "employee_id", emp.name)

        result = refresh_all_expense_approvers()

        self.assertEqual(result["unassigned"] - baseline["unassigned"], 1)
        self.assertEqual(result["errors"] - baseline["errors"], 0)
        self.assertIn(f"{result['unassigned']} unassigned", result["message"])


# ---------------------------------------------------------------------------
# 4. volunteer_expense_setup.create_default_cost_center: zero-Cost-Center
#    fallback (#1441/#1477)
# ---------------------------------------------------------------------------
class TestCreateDefaultCostCenterZeroCostCenterFallback(EnhancedTestCase):
    """#1477: this is the 5th Cost Center creator missed by #1441's sweep
    (the sweep's single-line grep does not match this file's multi-line
    ``frappe.get_doc({\"doctype\": \"Cost Center\", ...})`` literal).

    When a company has no group Cost Center at all,
    create_default_cost_center() used to fall back to the literal company
    NAME string as parent_cost_center. ERPNext autonames a Cost Center as
    "<cost_center_name> - <company abbr>", so a Cost Center literally named
    `company` never exists, and the insert raised frappe.LinkValidationError
    (caught by this function's own `except Exception`, silently swallowed
    into get_fallback_cost_center()). The fix reuses ensure_root_cost_center(
    company), the same fallback #1478 gave the other two creators for the
    same precondition.

    Residual found by independent review of 0d97950b4: get_fallback_cost_
    center() itself ran an UNSCOPED `{"is_group": 0}` lookup across every
    company, so when ensure_root_cost_center() also failed (its own insert
    failing, e.g. a race or an ERPNext validation this module doesn't
    control), the leaf insert's MandatoryError fell through to that unscoped
    fallback and could return a completely unrelated company's Cost Center
    (reproduced: 'Sub - _TC' returned for a company that has none at all).
    get_fallback_cost_center() is now scoped by company and returns None
    instead of guessing -- see test_get_fallback_cost_center_never_returns_
    another_companys_cost_center and
    test_never_returns_another_companys_cost_center_when_root_creation_fails.

    self.company is a fresh, per-test Company -- deleting its Cost Centers
    here cannot strand any fixture another test in the shard depends on.
    """

    def setUp(self):
        super().setUp()
        self.company = create_isolated_test_company(self, "REPRO Volunteer Expense CC", "RVCC")
        self.addCleanup(frappe.delete_doc, "Company", self.company, force=True, ignore_permissions=True)

    def test_falls_back_to_root_cost_center_when_company_has_none(self):
        from verenigingen.services.volunteer.volunteer_expense_setup import (
            create_default_cost_center,
        )

        delete_all_cost_centers(self.company)
        self.assertEqual(frappe.db.count("Cost Center", {"company": self.company}), 0)

        result = create_default_cost_center(self.company)
        self.factory.track_document("Cost Center", result)

        root_name = frappe.db.get_value(
            "Cost Center",
            {"company": self.company, "is_group": 1, "parent_cost_center": ["in", ["", None]]},
            "name",
        )
        self.assertTrue(root_name, "ensure_root_cost_center() should have created a root")

        cc = frappe.get_doc("Cost Center", result)
        self.assertEqual(cc.company, self.company, "Fallback must not return another company's Cost Center")
        self.assertEqual(
            cc.parent_cost_center, root_name, "New cost center's parent should be the company root"
        )

    def test_does_not_call_ensure_root_cost_center_when_group_exists(self):
        """Opposite-harm control: ensure_root_cost_center() must NOT run when
        the company already has a group Cost Center (the default root
        Company.on_update() created) -- the zero-Cost-Center fallback must
        never override an already-found parent."""
        self.assertTrue(frappe.db.exists("Cost Center", {"company": self.company, "is_group": 1}))

        from verenigingen.services.volunteer.volunteer_expense_setup import (
            create_default_cost_center,
        )

        with patch(
            "verenigingen.e_boekhouden.utils.eboekhouden_cost_center_fix.ensure_root_cost_center"
        ) as mock_ensure_root:
            result = create_default_cost_center(self.company)

        self.factory.track_document("Cost Center", result)
        cc = frappe.get_doc("Cost Center", result)
        self.assertEqual(cc.company, self.company)
        mock_ensure_root.assert_not_called()

    def test_get_fallback_cost_center_never_returns_another_companys_cost_center(self):
        """#1477 residual: get_fallback_cost_center() used to run
        `frappe.db.get_value("Cost Center", {"is_group": 0}, "name")` with NO
        company filter at all -- any company, first match. Exercise it
        directly (no mocking; this is a real failure path) for a company with
        zero Cost Centers while a real, different company (the standard
        _Test Company fixture) genuinely has some: it must return None, not
        that other company's Cost Center."""
        delete_all_cost_centers(self.company)
        self.assertEqual(frappe.db.count("Cost Center", {"company": self.company}), 0)

        other_company = "_Test Company"
        self.assertTrue(
            frappe.db.exists("Company", other_company), "Fixture requires the standard _Test Company"
        )
        self.assertTrue(
            frappe.db.exists("Cost Center", {"company": other_company, "is_group": 0}),
            "Fixture requires _Test Company to have a real leaf Cost Center to leak",
        )

        from verenigingen.services.volunteer.volunteer_expense_setup import (
            get_fallback_cost_center,
        )

        result = get_fallback_cost_center(self.company)
        self.assertIsNone(
            result, f"Expected None for a company with zero Cost Centers, got {result!r} instead"
        )

    def test_never_returns_another_companys_cost_center_when_root_creation_fails(self):
        """#1477 residual: ensure_root_cost_center() can itself return None
        (its own insert failed and its last-resort duplicate-race search
        found nothing -- see #1359/#1441). Before this fix, that fell through
        to the unscoped get_fallback_cost_center(), which could return ANY
        company's leaf Cost Center. Reviewer reproduced this: with
        ensure_root_cost_center patched to return None,
        create_default_cost_center() returned 'Sub - _TC' -- a _Test Company
        Cost Center -- for a company that has none at all.
        create_default_cost_center() must never return a Cost Center
        belonging to a company other than the one it was asked to create one
        for, on ANY path.

        Mock justified: ensure_root_cost_center() failing (its own insert
        failing after passing every one of its own preconditions) is an
        infrastructure fault that cannot be reliably provoked through real
        fixtures without duplicating #1359's own race-condition test suite.
        Only the RETURN VALUE is faked -- create_default_cost_center()'s own
        fallback-scoping logic under test still runs for real, against a
        real, zero-Cost-Center company.
        """
        delete_all_cost_centers(self.company)
        self.assertEqual(frappe.db.count("Cost Center", {"company": self.company}), 0)

        other_company = "_Test Company"
        self.assertTrue(
            frappe.db.exists("Company", other_company), "Fixture requires the standard _Test Company"
        )
        self.assertTrue(frappe.db.exists("Cost Center", {"company": other_company, "is_group": 0}))

        from verenigingen.services.volunteer.volunteer_expense_setup import (
            create_default_cost_center,
        )

        with patch(
            "verenigingen.e_boekhouden.utils.eboekhouden_cost_center_fix.ensure_root_cost_center",
            return_value=None,
        ):
            result = create_default_cost_center(self.company)

        if result:
            self.factory.track_document("Cost Center", result)
            self.assertEqual(
                frappe.db.get_value("Cost Center", result, "company"),
                self.company,
                "create_default_cost_center() must never return another company's Cost Center",
            )
        else:
            self.assertIsNone(result)
