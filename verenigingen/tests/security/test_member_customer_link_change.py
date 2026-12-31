# -*- coding: utf-8 -*-
"""Who may change the Customer a Member is linked to.

The link decides which Customer record stands for the member (invoices, and which Customer the
member's chapter board can look up), so a saved change of it is for users who read Customer
records in full (staff, accounts, administrators) and for the app's own flows. A chapter board
seat can write the member, and keeps doing so, but not this link.

Personas come from the app's provisioning (a real board seat with an Admin-level chapter role, the
staff role profile). Probe shortcut: the starting link is written with `db_set`.
"""

import frappe
import frappe.client

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestMemberCustomerLinkChange(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.chapter = self.create_test_chapter()
        self.member = self.create_test_member(first_name="Linked", last_name=f"Mc{self.uid}")
        self.member.db_set("status", "Active")
        self.add_member_to_test_chapter(self.member.name, self.chapter.name)
        self.first_customer = self.factory.create_test_customer(customer_name=f"ZqMc{self.uid} First").name
        self.other_customer = self.factory.create_test_customer(customer_name=f"ZqMc{self.uid} Other").name
        self.member.db_set("customer", self.first_customer)
        self.seat = self.create_test_board_member(
            self.chapter.name, permissions_level="Admin", role_name=f"Test MC Seat {self.uid[:6]}"
        ).user

    def _stored_customer_mc(self):
        return frappe.db.get_value("Member", self.member.name, "customer")

    def _save_link_as_mc(self, user, customer):
        with self.as_user(user):
            frappe.clear_cache(user=user)
            doc = frappe.get_doc("Member", self.member.name)
            doc.customer = customer
            doc.save()

    def _staff_user_mc(self):
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        email = f"mc-staff-{self.uid}0@example.com"
        frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "McStaff",
                "send_welcome_email": 0,
                "roles": [{"role": "Verenigingen Member"}],
            }
        ).insert()
        self.factory.track_document("User", email, priority=2)
        grant_matching_role_profiles(email, "Verenigingen Staff")
        return email

    # ------------------------------------------------------------------ the seat

    def test_board_seat_can_still_save_the_member(self):
        """Control: the seat writes this member, so a refusal below comes from the link rule."""
        with self.as_user(self.seat):
            frappe.clear_cache(user=self.seat)
            doc = frappe.get_doc("Member", self.member.name)
            self.assertTrue(frappe.has_permission("Member", "write", doc=doc, user=self.seat))
            doc.save()
        self.assertEqual(self._stored_customer_mc(), self.first_customer)

    def test_board_seat_cannot_point_the_member_at_another_customer_by_save(self):
        with self.assertRaises(frappe.PermissionError) as refused:
            self._save_link_as_mc(self.seat, self.other_customer)
        self.assertIn("Customer", str(refused.exception))
        self.assertEqual(self._stored_customer_mc(), self.first_customer)

    def test_board_seat_cannot_point_the_member_at_another_customer_by_set_value(self):
        with self.as_user(self.seat):
            frappe.clear_cache(user=self.seat)
            with self.assertRaises(frappe.PermissionError):
                frappe.client.set_value("Member", self.member.name, "customer", self.other_customer)
        self.assertEqual(self._stored_customer_mc(), self.first_customer)

    def test_board_seat_saving_a_form_without_the_link_keeps_the_stored_link(self):
        """A form loaded before the Customer was linked sends an empty value. The seat changed
        nothing on purpose: the save goes through and the stored link stays."""
        self._save_link_as_mc(self.seat, None)
        self.assertEqual(self._stored_customer_mc(), self.first_customer)

    def test_board_seat_cannot_fill_an_empty_link(self):
        self.member.db_set("customer", None)
        with self.assertRaises(frappe.PermissionError):
            self._save_link_as_mc(self.seat, self.other_customer)
        self.assertFalse(self._stored_customer_mc())

    # ------------------------------------------------------------------ who keeps it

    def test_staff_can_point_the_member_at_another_customer(self):
        self._save_link_as_mc(self._staff_user_mc(), self.other_customer)
        self.assertEqual(self._stored_customer_mc(), self.other_customer)

    def test_administrator_can_point_the_member_at_another_customer(self):
        self._save_link_as_mc("Administrator", self.other_customer)
        self.assertEqual(self._stored_customer_mc(), self.other_customer)

    def test_payment_flow_still_relinks_a_lost_customer_while_a_seat_is_the_session_user(self):
        """The payment flow re-links a member to the Customer that names it, saving on its own
        authority; that is not the session user's edit. Probe shortcut: the lost link and the
        Customer's member reference are written with set_value."""
        from verenigingen.verenigingen_payments.mollie.services.shared.payment_entry_factory import (
            PaymentEntryFactory,
        )

        named_by = frappe.db.get_value("Customer", {"member": self.member.name}, "name")
        if not named_by:
            named_by = self.first_customer
            frappe.db.set_value("Customer", named_by, "member", self.member.name)
        self.member.db_set("customer", None)
        with self.as_user(self.seat):
            frappe.clear_cache(user=self.seat)
            linked = PaymentEntryFactory()._create_customer_for_member(frappe.get_doc("Member", self.member.name))
        self.assertEqual(linked, named_by)
        self.assertEqual(self._stored_customer_mc(), named_by)

    def test_customer_creation_for_a_member_still_links_it_and_survives_a_later_save(self):
        """The real creation flow writes the link itself; a later save by the seat changes nothing."""
        self.member.db_set("customer", None)
        created = frappe.get_doc("Member", self.member.name).create_customer()
        self.assertTrue(created)
        self.assertEqual(self._stored_customer_mc(), created)
        with self.as_user(self.seat):
            frappe.clear_cache(user=self.seat)
            frappe.get_doc("Member", self.member.name).save()
        self.assertEqual(self._stored_customer_mc(), created)
