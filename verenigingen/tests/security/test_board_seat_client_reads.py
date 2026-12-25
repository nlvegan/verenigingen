# -*- coding: utf-8 -*-
"""Reads a chapter board seat's own screens make while the seat does not hold the ERPNext accounting roles.

The Expense Claim form asks the server for the Mode of Payment's type when a seat picks one; every call
goes through the real dispatch (`frappe.handler.execute_cmd`) as a Financial and an Admin seat. The seat
gets that one read, without export, and no write: a read right for the form's call, not a master-data right.
"""

import json

import frappe
from frappe.handler import execute_cmd

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

ERPNEXT_ROLES = ("Accounts User", "Sales User", "Purchase User")


class TestBoardSeatClientReads(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.chapter = self.create_test_chapter()
        self.seats = {level: self._bare_seat_for_client_reads(level) for level in ("Financial", "Admin")}
        self.mode_of_payment = self._own_mode_of_payment()

    def _own_mode_of_payment(self):
        doc = frappe.get_doc(
            {
                "doctype": "Mode of Payment",
                "mode_of_payment": f"Seat read {frappe.generate_hash(length=8)}",
                "type": "Bank",
            }
        )
        doc.insert()
        return doc.name

    def _bare_seat_for_client_reads(self, level):
        user = self.create_test_board_member(self.chapter.name, permissions_level=level).user
        frappe.db.delete("Has Role", {"parent": user, "role": ["in", ERPNEXT_ROLES]})
        frappe.clear_cache(user=user)
        self.assertFalse(set(frappe.get_roles(user)) & set(ERPNEXT_ROLES), "setup: roles still held")
        return user

    def _dispatch(self, user, cmd, **kwargs):
        self.addCleanup(frappe.local.form_dict.clear)
        with self.as_user(user):
            frappe.local.form_dict.clear()
            frappe.local.form_dict.update(cmd=cmd, **kwargs)
            return execute_cmd(cmd)

    def test_the_expense_claim_form_can_read_a_mode_of_payment_type(self):
        for level, user in self.seats.items():
            with self.subTest(level=level):
                value = self._dispatch(
                    user,
                    "frappe.client.get_value",
                    doctype="Mode of Payment",
                    filters=json.dumps({"name": self.mode_of_payment}),
                    fieldname="type",
                )
                self.assertEqual(value.get("type"), "Bank")

    def test_the_row_given_to_the_board_role_carries_read_alone(self):
        row = frappe.db.get_value(
            "Custom DocPerm",
            {"parent": "Mode of Payment", "role": "Verenigingen Chapter Board Member", "permlevel": 0},
            ["read", "write", "create", "delete", "export", "print", "email", "report"],
            as_dict=True,
        )
        self.assertTrue(row, "the grant row is missing")
        self.assertEqual({k for k, v in row.items() if v}, {"read"})

    def test_the_read_is_read_only(self):
        for level, user in self.seats.items():
            for ptype in ("write", "create", "delete"):
                with self.subTest(level=level, ptype=ptype), self.as_user(user):
                    self.assertFalse(
                        frappe.has_permission("Mode of Payment", ptype, doc=self.mode_of_payment, user=user)
                    )
