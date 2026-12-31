# -*- coding: utf-8 -*-
"""Customer and Supplier lookups follow the member scope for users without a read right.

A user whose roles give `select` on Customer but no `read` (volunteer, team and chapter-board
profiles) looks up the Customer of a Member that the Member list rule shows them: their own, and
for a board seat those of the members of its chapter. A user with only `select` on Supplier looks
up no Supplier: no form these profiles can write links to one. A user whose role gives `read`
(staff, accounts, administrators) is not affected.

The check runs through every lookup route a client can use. Personas are built by the app's own
provisioning (role-profile sync, a real board seat). Probe shortcuts, stated up front: Customer
rows are inserted directly and attached with `Member.customer` set by `db_set`; the accounts
persona and the "one stock role" persona get their role assigned by hand. Every route is searched
by a per-run token, so only rows built here are counted.
"""

import json

import frappe
import frappe.client
import frappe.desk.reportview
import frappe.desk.search

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.sepa_test_company import create_test_supplier

# `get_value` asks for a read right before it looks anything up, so it answers a user who holds only
# `select` with a refusal for every row; the four list routes are the ones that follow the scope.
LIST_ROUTES_LS = ("get_list", "client.get_list", "reportview", "search_link")
ROUTES_LS = (*LIST_ROUTES_LS, "get_value")
# One stock role per doctype whose row gives `select` and nothing else.
SELECT_ONLY_ROLE_LS = {"Customer": "Projects User", "Supplier": "Delivery User"}


class TestCustomerSupplierLookupScope(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.token = f"ZqLs{self.uid}"
        self.chapter = self.create_test_chapter()
        self.other_chapter = self.create_test_chapter()
        self.in_member = self._chapter_member_ls("In", self.chapter)
        self.out_member = self._chapter_member_ls("Out", self.other_chapter)
        self.in_customer = self._customer_ls("InChapter", self.in_member)
        self.out_customer = self._customer_ls("OutChapter", self.out_member)
        self.plain_customer = self._customer_ls("NoMember")
        self.supplier = create_test_supplier("Lookup", prefix=self.token)
        self.factory.track_document("Supplier", self.supplier.name, priority=3)
        self.supplier = self.supplier.name

    # ------------------------------------------------------------------ builders

    def _chapter_member_ls(self, label, chapter):
        member = self.create_test_member(first_name=label, last_name=f"Ls{self.uid}")
        member.db_set("status", "Active")
        self.add_member_to_test_chapter(member.name, chapter.name)
        return member.name

    def _customer_ls(self, label, member=None):
        customer = self.factory.create_test_customer(
            customer_name=f"{self.token} {label}", mobile_no="+31600000000"
        )
        if member:
            frappe.db.set_value("Member", member, "customer", customer.name, update_modified=False)
        return customer.name

    def _new_user_ls(self, label, role="Verenigingen Member", email=None):
        email = email or f"ls-{label}-{self.uid}0@example.com"
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": f"Ls{label}",
                "send_welcome_email": 0,
                "enabled": 1,
                "roles": [{"role": role}],
            }
        )
        user.insert()
        self.factory.track_document("User", user.name, priority=2)
        return email

    def _volunteer_persona_ls(self, email=None):
        from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile

        email = self._new_user_ls("volunteer", email=email)
        member = self.create_test_member(
            first_name="Volunteer", last_name=f"Ls{self.uid}", email=email, birth_date="1990-01-01"
        )
        member.db_set("status", "Active")
        member.db_set("user", email)
        self.add_member_to_test_chapter(member.name, self.chapter.name)
        self.create_test_volunteer(member_name=member.name)
        sync_user_role_profile(email)
        return frappe._dict(user=email, own_customer=self._customer_ls("OwnVolunteer", member.name))

    def _board_persona_ls(self):
        seat = self.create_test_board_member(
            self.chapter.name, permissions_level="Basic", role_name=f"Test LS Seat {self.uid[:6]}"
        )
        member = seat.member if isinstance(seat.member, str) else seat.member.name
        return frappe._dict(user=seat.user, own_customer=self._customer_ls("OwnBoard", member))

    def _national_seat_ls(self):
        """A Basic seat on the national board chapter, profiled by the app's own sync. Probe shortcut:
        the national chapter is named in Verenigingen Settings by set_single_value (rolled back)."""
        from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile

        national = self.create_test_chapter()
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", national.name)
        frappe.clear_cache(doctype="Verenigingen Settings")
        seat = self.create_test_board_member(
            national.name, permissions_level="Basic", role_name=f"Test LS National {self.uid[:6]}"
        )
        sync_user_role_profile(seat.user)
        return seat.user

    def _user_with_extra_row_ls(self, doctype, label, permlevel=0, if_owner=0):
        """A user holding one stock role that gives `select`, plus a role made here whose only row on
        `doctype` is a read row at `permlevel`, optionally restricted to the owner. The row is a real
        Custom DocPerm; the cached meta is dropped again after the test's rollback."""
        from frappe.permissions import add_permission, update_permission_property

        role = frappe.get_doc({"doctype": "Role", "role_name": f"Zq LS {label} {self.uid}", "desk_access": 1})
        role.insert()
        self.factory.track_document("Role", role.name, priority=1)
        self.addCleanup(frappe.clear_cache, doctype=doctype)
        add_permission(doctype, role.name, permlevel)  # a read row
        if if_owner:
            update_permission_property(doctype, role.name, permlevel, "if_owner", 1, validate=False)
        frappe.clear_cache(doctype=doctype)
        rows = [row for row in frappe.get_meta(doctype).permissions if row.role == role.name]
        self.assertEqual(
            [(row.read, row.permlevel, row.if_owner) for row in rows], [(1, permlevel, if_owner)]
        )
        user = self._new_user_ls(label, role=SELECT_ONLY_ROLE_LS[doctype])
        frappe.get_doc("User", user).add_roles(role.name)
        with self.as_user(user):
            self.assertTrue(frappe.has_permission(doctype, "select", user=user))
        return user

    def _owned_by_ls(self, doctype, name, user):
        """Probe shortcut: ownership is written with set_value instead of an insert by that user."""
        frappe.db.set_value(doctype, name, "owner", user, update_modified=False)

    def _staff_persona_ls(self):
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        email = self._new_user_ls("staff")
        grant_matching_role_profiles(email, "Verenigingen Staff")
        return frappe._dict(user=email)

    # ------------------------------------------------------------------ routes

    def _lookup_ls(self, doctype, route):
        """Names of `doctype` rows carrying this run's token that `route` returns."""
        title = "customer_name" if doctype == "Customer" else "supplier_name"
        like = {title: ["like", f"{self.token}%"]}
        if route == "get_list":
            return set(frappe.get_list(doctype, filters=like, pluck="name"))
        if route == "client.get_list":
            return {row["name"] for row in frappe.client.get_list(doctype, filters=like, limit_page_length=0)}
        if route == "search_link":
            return {row["value"] for row in frappe.desk.search.search_link(doctype, self.token, page_length=100)}
        if route == "get_value":
            candidates = (
                [self.in_customer, self.out_customer, self.plain_customer, *self._own_customers]
                if doctype == "Customer"
                else [self.supplier]
            )
            found = (frappe.client.get_value(doctype, "name", {"name": name}) for name in candidates)
            return {row["name"] for row in found if row and row.get("name")}
        frappe.form_dict.clear()
        frappe.form_dict.update(
            doctype=doctype,
            fields=json.dumps([f"`tab{doctype}`.`name`"]),
            filters=json.dumps([[doctype, title, "like", f"{self.token}%"]]),
            start=0,
            page_length=100,
        )
        data = frappe.desk.reportview.get()
        return {row[0] for row in data["values"]} if isinstance(data, dict) else set()

    _own_customers = ()

    def _seen_ls(self, user, doctype, route):
        with self.as_user(user):
            frappe.clear_cache(user=user)
            try:
                return self._lookup_ls(doctype, route)
            except frappe.PermissionError:
                return set()

    def _may_select_ls(self, user, doctype, name):
        with self.as_user(user):
            frappe.clear_cache(user=user)
            return bool(frappe.has_permission(doctype, "select", doc=name, user=user))

    # ------------------------------------------------------------------ Customer

    def test_board_seat_looks_up_customers_of_its_chapter_members_only(self):
        board = self._board_persona_ls()
        self._own_customers = (board.own_customer,)
        with self.as_user(board.user):
            self.assertFalse(frappe.has_permission("Customer", "read", user=board.user))
            self.assertTrue(frappe.has_permission("Customer", "select", user=board.user))
            self.assertTrue(frappe.has_permission("Member", "read", doc=self.in_member, user=board.user))
        for route in LIST_ROUTES_LS:
            with self.subTest(route=route):
                self.assertEqual(
                    self._seen_ls(board.user, "Customer", route), {self.in_customer, board.own_customer}
                )
        self.assertEqual(self._seen_ls(board.user, "Customer", "get_value"), set())
        self.assertTrue(self._may_select_ls(board.user, "Customer", self.in_customer))
        self.assertTrue(self._may_select_ls(board.user, "Customer", board.own_customer))
        self.assertFalse(self._may_select_ls(board.user, "Customer", self.out_customer))
        self.assertFalse(self._may_select_ls(board.user, "Customer", self.plain_customer))

    def test_volunteer_looks_up_only_the_customer_of_their_own_member(self):
        volunteer = self._volunteer_persona_ls()
        self._own_customers = (volunteer.own_customer,)
        with self.as_user(volunteer.user):
            self.assertFalse(frappe.has_permission("Customer", "read", user=volunteer.user))
            self.assertTrue(frappe.has_permission("Customer", "select", user=volunteer.user))
        for route in LIST_ROUTES_LS:
            with self.subTest(route=route):
                self.assertEqual(self._seen_ls(volunteer.user, "Customer", route), {volunteer.own_customer})
        self.assertEqual(self._seen_ls(volunteer.user, "Customer", "get_value"), set())
        self.assertTrue(self._may_select_ls(volunteer.user, "Customer", volunteer.own_customer))
        self.assertFalse(self._may_select_ls(volunteer.user, "Customer", self.in_customer))

    def test_one_stock_role_with_select_alone_is_scoped_the_same_way(self):
        """The rule keys on the missing read right, not on a list of role names."""
        user = self._new_user_ls("projects", role="Projects User")
        with self.as_user(user):
            self.assertTrue(frappe.has_permission("Customer", "select", user=user))
        for route in ROUTES_LS:
            with self.subTest(route=route):
                self.assertEqual(self._seen_ls(user, "Customer", route), set())

    def test_lookup_returns_no_field_of_a_customer_out_of_scope(self):
        volunteer = self._volunteer_persona_ls()
        with self.as_user(volunteer.user):
            frappe.clear_cache(user=volunteer.user)
            rows = frappe.get_list(
                "Customer",
                filters={"name": ["in", [self.out_customer, volunteer.own_customer]]},
                fields=["name", "mobile_no"],
            )
        self.assertEqual(rows, [{"name": volunteer.own_customer, "mobile_no": "+31600000000"}])

    # ------------------------------------------------------------------ Supplier

    def test_select_only_profiles_look_up_no_supplier(self):
        for label, build in (("board", self._board_persona_ls), ("volunteer", self._volunteer_persona_ls)):
            persona = build()
            with self.as_user(persona.user):
                self.assertFalse(frappe.has_permission("Supplier", "read", user=persona.user))
                self.assertTrue(frappe.has_permission("Supplier", "select", user=persona.user))
            for route in ROUTES_LS:
                with self.subTest(persona=label, route=route):
                    self.assertEqual(self._seen_ls(persona.user, "Supplier", route), set())
            self.assertFalse(self._may_select_ls(persona.user, "Supplier", self.supplier))

    def test_national_seat_that_reads_purchase_invoices_still_looks_up_suppliers(self):
        """A user without a Supplier read row who reads Purchase Invoices keeps the Supplier lookup;
        the chapter seat in the test above is the control."""
        national = self._national_seat_ls()
        with self.as_user(national):
            self.assertFalse(frappe.has_permission("Supplier", "read", user=national))
            self.assertTrue(frappe.has_permission("Supplier", "select", user=national))
            self.assertTrue(frappe.has_permission("Purchase Invoice", "read", user=national))
        for route in LIST_ROUTES_LS:
            with self.subTest(route=route):
                self.assertEqual(self._seen_ls(national, "Supplier", route), {self.supplier})
        self.assertTrue(self._may_select_ls(national, "Supplier", self.supplier))

    def test_select_only_user_who_sees_every_member_looks_up_every_customer(self):
        """The member scope has nothing to narrow for a user the Member rule shows every member.
        Probe shortcut: the two roles are assigned by hand (no shipped profile is in this position)."""
        user = self._new_user_ls("sysmgr", role="Projects User")
        frappe.get_doc("User", user).add_roles("System Manager")
        with self.as_user(user):
            self.assertFalse(frappe.has_permission("Customer", "read", user=user))
            self.assertTrue(frappe.has_permission("Customer", "select", user=user))
        customers = {self.in_customer, self.out_customer, self.plain_customer}
        for route in LIST_ROUTES_LS:
            with self.subTest(route=route):
                self.assertEqual(self._seen_ls(user, "Customer", route), customers)
        self.assertTrue(self._may_select_ls(user, "Customer", self.plain_customer))

    def test_national_seat_still_looks_up_every_customer(self):
        national = self._national_seat_ls()
        with self.as_user(national):
            self.assertEqual(frappe.get_list("Member", filters={"name": self.out_member}, pluck="name"), [self.out_member])
        customers = {self.in_customer, self.out_customer, self.plain_customer}
        for route in LIST_ROUTES_LS:
            with self.subTest(route=route):
                self.assertEqual(self._seen_ls(national, "Customer", route), customers)
        self.assertTrue(self._may_select_ls(national, "Customer", self.plain_customer))

    # ------------------------------------------------------------------ other read rows

    def test_owner_restricted_read_row_keeps_own_rows_and_adds_nothing(self):
        for doctype, own, others in (
            ("Customer", self.plain_customer, {self.in_customer, self.out_customer}),
            ("Supplier", self.supplier, set()),
        ):
            user = self._user_with_extra_row_ls(doctype, f"own{doctype.lower()}", if_owner=1)
            for route in LIST_ROUTES_LS:
                with self.subTest(doctype=doctype, route=route, step="before owning a row"):
                    self.assertEqual(self._seen_ls(user, doctype, route), set())
            self._owned_by_ls(doctype, own, user)
            for route in LIST_ROUTES_LS:
                with self.subTest(doctype=doctype, route=route):
                    self.assertEqual(self._seen_ls(user, doctype, route), {own})
            self.assertTrue(self._may_select_ls(user, doctype, own))
            with self.as_user(user):
                self.assertTrue(frappe.has_permission(doctype, "read", doc=own, user=user))
            for other in others:
                self.assertFalse(self._may_select_ls(user, doctype, other))

    def test_owning_a_row_without_an_owner_restricted_read_row_adds_nothing(self):
        """Control for the test above: ownership alone keeps nothing; the read row has to say so."""
        for doctype, own in (("Customer", self.plain_customer), ("Supplier", self.supplier)):
            user = self._new_user_ls(f"owner{doctype.lower()}", role=SELECT_ONLY_ROLE_LS[doctype])
            self._owned_by_ls(doctype, own, user)
            self.assertEqual(frappe.db.get_value(doctype, own, "owner"), user)
            with self.as_user(user):
                self.assertTrue(frappe.has_permission(doctype, "select", user=user))
            for route in LIST_ROUTES_LS:
                with self.subTest(doctype=doctype, route=route):
                    self.assertEqual(self._seen_ls(user, doctype, route), set())
            self.assertFalse(self._may_select_ls(user, doctype, own))

    def test_read_row_at_a_higher_permlevel_does_not_lift_the_scope(self):
        for doctype in ("Customer", "Supplier"):
            user = self._user_with_extra_row_ls(doctype, f"lvl{doctype.lower()}", permlevel=1)
            for route in LIST_ROUTES_LS:
                with self.subTest(doctype=doctype, route=route):
                    self.assertEqual(self._seen_ls(user, doctype, route), set())

    def test_user_permission_on_a_row_keeps_that_row_in_the_lookup(self):
        from frappe.permissions import add_user_permission

        volunteer = self._volunteer_persona_ls()
        add_user_permission("Customer", self.plain_customer, volunteer.user)
        add_user_permission("Supplier", self.supplier, volunteer.user)
        for route in LIST_ROUTES_LS:
            with self.subTest(route=route):
                self.assertEqual(self._seen_ls(volunteer.user, "Customer", route), {self.plain_customer})
                self.assertEqual(self._seen_ls(volunteer.user, "Supplier", route), {self.supplier})
        self.assertTrue(self._may_select_ls(volunteer.user, "Customer", self.plain_customer))
        self.assertTrue(self._may_select_ls(volunteer.user, "Supplier", self.supplier))
        self.assertFalse(self._may_select_ls(volunteer.user, "Customer", self.out_customer))

    # ------------------------------------------------------------------ names with SQL-special characters

    def test_list_and_document_rule_agree_for_a_login_with_special_characters(self):
        volunteer = self._volunteer_persona_ls(email=f"ls%vo'l-{self.uid}0@example.com")
        self.assertEqual(self._seen_ls(volunteer.user, "Customer", "get_list"), {volunteer.own_customer})
        self.assertEqual(self._seen_ls(volunteer.user, "Customer", "search_link"), {volunteer.own_customer})
        self.assertTrue(self._may_select_ls(volunteer.user, "Customer", volunteer.own_customer))
        self.assertFalse(self._may_select_ls(volunteer.user, "Customer", self.out_customer))

    def test_list_and_document_rule_agree_for_a_chapter_name_with_special_characters(self):
        board = self._board_persona_ls()
        renamed = frappe.rename_doc("Chapter", self.chapter.name, f"Zq%Ls'{self.uid} 100%s", force=True)
        self.assertIn("%", renamed)
        frappe.clear_cache()
        expected = {self.in_customer, board.own_customer}
        self.assertEqual(self._seen_ls(board.user, "Customer", "get_list"), expected)
        self.assertEqual(self._seen_ls(board.user, "Customer", "search_link"), expected)
        self.assertTrue(self._may_select_ls(board.user, "Customer", self.in_customer))
        self.assertFalse(self._may_select_ls(board.user, "Customer", self.out_customer))

    # ------------------------------------------------------------------ unchanged readers

    def _assert_reads_everything_ls(self, user):
        customers = {self.in_customer, self.out_customer, self.plain_customer}
        for route in ROUTES_LS:
            with self.subTest(route=route):
                self.assertEqual(self._seen_ls(user, "Customer", route), customers)
                self.assertEqual(self._seen_ls(user, "Supplier", route), {self.supplier})
        self.assertTrue(self._may_select_ls(user, "Customer", self.plain_customer))
        self.assertTrue(self._may_select_ls(user, "Supplier", self.supplier))
        with self.as_user(user):
            self.assertTrue(frappe.has_permission("Customer", "read", doc=self.out_customer, user=user))
            self.assertTrue(frappe.has_permission("Supplier", "read", doc=self.supplier, user=user))

    def test_staff_still_looks_up_every_customer_and_supplier(self):
        self._assert_reads_everything_ls(self._staff_persona_ls().user)

    def test_accounts_user_still_looks_up_every_customer_and_supplier(self):
        self._assert_reads_everything_ls(self._new_user_ls("accounts", role="Accounts User"))

    def test_administrator_still_looks_up_every_customer_and_supplier(self):
        self._assert_reads_everything_ls("Administrator")
