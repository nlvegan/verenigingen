"""#2529: every Expense Category gets a same-named Expense Claim Type (maintainer ruling 2026-12-01)."""

import json

import frappe
from frappe.utils import today

from verenigingen.templates.pages.volunteer import expenses
from verenigingen.tests.security.test_expense_approval_limits_1651 import LimitBase


class TestCategoryClaimType2529(LimitBase):
    def setUp(self):
        super().setUp()
        self.set_limits(self.chapter, 0, 0)
        frappe.db.set_single_value("Verenigingen Settings", "company", self.company)
        cat = frappe.new_doc("Expense Category")
        cat.category_name = f"Materials 2529 {self.token}"
        cat.is_active = 1
        cat.expense_account = self.expense_account
        cat.insert()
        self._track_test_document("Expense Category", cat.name, priority=0)
        self.category = cat.name
        # Simulate a category that predates the fix / lost its type, so the portal
        # submit must (re)create it. Real rows throughout; nothing is mocked.
        frappe.db.delete("Expense Claim Type", {"name": cat.name})
        frappe.db.delete("Expense Claim Account", {"parent": cat.name})
        self.user = self._staffexp_user("Verenigingen Volunteer", "portal")
        self.employee = self._staffexp_employee(self.user)
        member = self.create_test_member(first_name="Por", last_name="Tal", email=self.user.name, user=self.user.name)
        self.volunteer = self.create_test_volunteer(member.name)
        frappe.db.set_value(
            "Volunteer", self.volunteer.name, {"email": self.user.name, "employee_id": self.employee.name}
        )

    def _new_category(self, suffix, account=None):
        cat = frappe.new_doc("Expense Category")
        cat.category_name = f"Fresh 2529 {suffix} {self.token}"
        cat.is_active = 1
        cat.expense_account = account or self.expense_account
        cat.insert()
        self._track_test_document("Expense Category", cat.name, priority=0)
        return cat

    def _submit_as_portal_user(self, payload):
        frappe.set_user(self.user.name)
        try:
            return expenses.submit_expense(json.dumps(payload))
        finally:
            frappe.set_user("Administrator")

    def _type_accounts(self, name):
        return frappe.get_all(
            "Expense Claim Account",
            filters={"parent": name},
            fields=["company", "default_account"],
        )

    def test_creating_a_category_creates_its_claim_type(self):
        cat = self._new_category("insert")
        self.assertTrue(frappe.db.exists("Expense Claim Type", cat.name))
        account_company = frappe.db.get_value("Account", self.expense_account, "company")
        self.assertEqual(
            self._type_accounts(cat.name),
            [{"company": account_company, "default_account": self.expense_account}],
        )

    def test_resaving_a_category_does_not_duplicate_or_alter_its_type(self):
        cat = self._new_category("resave")
        cat.description = "changed"
        cat.save()
        self.assertEqual(frappe.db.count("Expense Claim Type", {"name": cat.name}), 1)
        self.assertEqual(len(self._type_accounts(cat.name)), 1)

    def test_existing_same_named_type_is_reused_not_overwritten(self):
        name = f"Preexisting 2529 {self.token}"
        ect = frappe.new_doc("Expense Claim Type")
        ect.expense_type = name
        ect.description = "hand made"
        ect.insert()
        self._track_test_document("Expense Claim Type", ect.name, priority=1)
        creation = frappe.db.get_value("Expense Claim Type", name, "creation")
        cat = frappe.new_doc("Expense Category")
        cat.category_name = name
        cat.is_active = 1
        cat.expense_account = self.expense_account
        cat.insert()
        self._track_test_document("Expense Category", cat.name, priority=0)
        row = frappe.db.get_value("Expense Claim Type", name, ["description", "creation"], as_dict=True)
        self.assertEqual(row.description, "hand made")
        self.assertEqual(row.creation, creation)
        self.assertEqual(self._type_accounts(name), [])

    def test_portal_submit_without_a_same_named_claim_type(self):
        self.assertFalse(frappe.db.exists("Expense Claim Type", self.category))
        team = self.create_test_team(chapter=self.chapter.name)
        self.create_test_team_member(team.name, self.volunteer.name)
        payload = {
            "description": "Paper",
            "amount": 12.5,
            "expense_date": today(),
            "category": self.category,
            "volunteer": self.volunteer.name,
            "organization_type": "Team",
            "team": team.name,
        }
        result = self._submit_as_portal_user(payload)
        self.assertTrue(result["success"], result)
        line = frappe.get_all(
            "Expense Claim Detail",
            filters={"parent": result["expense_claim_name"]},
            fields=["expense_type", "default_account"],
        )[0]
        self.assertEqual(line.expense_type, self.category)
        self.assertEqual(line.default_account, self.expense_account)
        self.assertTrue(frappe.db.exists("Expense Claim Type", self.category))
        self.assertEqual(frappe.db.count("Expense Claim Type", {"name": self.category}), 1)
        self.assertEqual(len(self._type_accounts(self.category)), 1)

    def test_losing_the_first_submit_race_returns_normally_without_error_log(self):
        from unittest.mock import patch

        from verenigingen.services.volunteer.volunteer_expense_setup import (
            ensure_expense_claim_type_for_category,
            get_or_create_expense_type,
        )

        cat = self._new_category("race")
        real_exists = frappe.db.exists
        calls = []

        def exists_once_stale(doctype, name=None, *args, **kwargs):
            # The concurrent winner committed its type after our check: report "missing" once.
            if doctype == "Expense Claim Type" and not calls:
                calls.append(1)
                return None
            return real_exists(doctype, name, *args, **kwargs)

        before = frappe.db.count("Error Log")
        # A message queued earlier in the request: trimming must keep it (control against
        # a "clear everything" fix) while dropping Frappe's "Duplicate Name" dialog (#3994).
        start = len(frappe.local.message_log)
        # Do not leak the planted message into later tests that read message_log.
        self.addCleanup(frappe.local.message_log.__delitem__, slice(start, None))
        frappe.local.message_log.append({"message": "queued before the race", "title": "Earlier"})
        logged = len(frappe.local.message_log)
        with patch.object(frappe.db, "exists", side_effect=exists_once_stale):
            self.assertEqual(ensure_expense_claim_type_for_category(cat.name), cat.name)
        self.assertEqual(calls, [1], "the stale check must actually have been served")
        self.assertEqual(
            [m.get("message") for m in frappe.local.message_log[logged - 1 :]],
            ["queued before the race"],
            "the recovered duplicate insert must not leave a red dialog in message_log",
        )
        calls.clear()
        with patch.object(frappe.db, "exists", side_effect=exists_once_stale):
            self.assertEqual(get_or_create_expense_type(cat.name), cat.name)
        self.assertEqual(frappe.db.count("Error Log"), before)
        self.assertEqual(frappe.db.count("Expense Claim Type", {"name": cat.name}), 1)
