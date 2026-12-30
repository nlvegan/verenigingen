# -*- coding: utf-8 -*-
"""A chapter board seat approves an application and retries its invoice WITHOUT the ERPNext
Accounts User / Sales User / Purchase User roles.

The authorisation (this seat, this application's chapter) is decided once on the real user, before
anything is created. The steps after it run inside `authorised_follow_on_steps` (#1930), so the seat's own
DocPerms are not consulted for them, and the invoice and the rows under it stay owned by the real user.
Callers outside that flow keep being refused: another chapter's seat, a former seat, a plain volunteer, and
a direct call of the invoice helper.

The persona is the profile's seat with those three roles taken off its Has Role rows (what the profile
yields once they are not part of it), with the precondition asserted so a persona that still carries them
cannot pass for the right reason.
"""

import frappe

from verenigingen.tests.integration.test_application_record_approval import SUBMISSION
from verenigingen.tests.integration import test_approval_without_invoice as retry_module

ERPNEXT_ROLES = ("Accounts User", "Sales User", "Purchase User")


class TestBoardInvoiceFlowWithoutErpnextRoles(retry_module.TestRetryApplicationInvoice):
    locals().update(
        {n: None for n in dir(retry_module.TestRetryApplicationInvoice) if n.startswith("test_")}
    )

    def _without_erpnext_roles(self, user):
        frappe.db.delete("Has Role", {"parent": user, "role": ["in", ERPNEXT_ROLES]})
        frappe.clear_cache(user=user)
        self.assertFalse(set(frappe.get_roles(user)) & set(ERPNEXT_ROLES), "setup: roles still held")
        with self.as_user(user):
            self.assertFalse(frappe.has_permission("Sales Invoice", "create"), "setup: seat creates invoices")
            self.assertFalse(frappe.has_permission("Customer", "create"), "setup: seat may create Customers")
        return user

    def _seat_without_roles(self, level="Admin", chapter=None):
        board = self.create_test_board_member(chapter or self.chapter.name, permissions_level=level)
        return board, self._without_erpnext_roles(board.user)

    def _failed_approval_awaiting_retry(self):
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        return application, member

    # -- the flow works ---------------------------------------------------------------------------

    def test_seat_without_the_roles_may_retry_and_owns_the_invoice(self):
        _board, user = self._seat_without_roles()
        application, member = self._failed_approval_awaiting_retry()

        response, mails = self._retry(application, user=user)

        self.assertTrue(response["success"], response)
        self.assertFalse(response["invoice_failed"], response)
        invoices = self._invoices_of(member)
        self.assertEqual(len(invoices), 1)
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoices[0], "owner"), user)
        self.assertEqual(len(mails), 1)

    def test_seat_without_the_roles_retry_creates_the_membership_item(self):
        _board, user = self._seat_without_roles()
        application, member = self._failed_approval_awaiting_retry()
        item_code = f"MEM-{self.membership_type.membership_type_name}".upper().replace(" ", "-")
        frappe.delete_doc("Item", item_code, force=True, ignore_permissions=True)

        response, _mails = self._retry(application, user=user)

        self.assertFalse(response["invoice_failed"], response)
        self.assertTrue(frappe.db.exists("Item", item_code))
        self.assertEqual(len(self._invoices_of(member)), 1)

    def test_seat_without_the_roles_approves_with_an_invoice(self):
        _board, user = self._seat_without_roles()
        application = self._stage_and_confirm()

        response, mails, _outcomes, _errors = self._approve_capturing_mail(
            application, user=user, create_invoice=True
        )

        self.assertTrue(response["success"], response)
        self.assertFalse(response["invoice_failed"], response)
        self.assertTrue(response["invoice"], response)
        self.assertEqual(frappe.db.get_value("Sales Invoice", response["invoice"], "owner"), user)
        self.assertEqual(len(mails), 1)

    # -- refusals that stay -----------------------------------------------------------------------

    def _assert_refused_and_nothing_created(self, user, application, member):
        kind, _message, _log, _errors, _queries = self._board_probe(user, application)
        # the retry's decorators raise the app's own PermissionError for a caller without the role
        self.assertEqual(getattr(kind, "__name__", None), "PermissionError")
        self.assertEqual(self._invoices_of(member), [])
        self.assertEqual(frappe.db.get_value(SUBMISSION, application, "status"), "Approved")

    def test_seat_of_another_chapter_is_refused(self):
        other = self.factory.ensure_test_chapter(
            f"Test Other {frappe.generate_hash(length=6)}", {"short_name": "OTH", "country": "Netherlands"}
        )
        _board, user = self._seat_without_roles(chapter=other.name)
        application, member = self._failed_approval_awaiting_retry()
        self._assert_refused_and_nothing_created(user, application, member)

    def test_former_seat_is_refused(self):
        board, user = self._seat_without_roles()
        application, member = self._failed_approval_awaiting_retry()
        chapter = frappe.get_doc("Chapter", self.chapter.name)
        result = chapter.remove_board_member(volunteer=board.volunteer, end_date=frappe.utils.today())
        self.assertTrue(result["success"], result)
        self._without_erpnext_roles(user)
        self._assert_refused_and_nothing_created(user, application, member)

    def test_plain_volunteer_is_refused(self):
        volunteer = self.create_test_user(
            f"vol-{frappe.generate_hash(length=8)}0@example.com", roles=["Verenigingen Volunteer"]
        )
        user = volunteer if isinstance(volunteer, str) else volunteer.name
        application, member = self._failed_approval_awaiting_retry()
        self._assert_refused_and_nothing_created(user, application, member)

    def test_entering_the_follow_on_scope_does_not_authorise_a_stranger(self):
        """The scope bypasses DocPerm checks of the steps inside it; the decision about WHO may start them
        is made before, from the seat and the application's chapter, and does not read the scope."""
        from verenigingen.services.chapter.chapter_security import validate_application_permission_or_throw
        from verenigingen.utils.secure_operations import authorised_follow_on_steps

        other = self.factory.ensure_test_chapter(
            f"Test Other {frappe.generate_hash(length=6)}", {"short_name": "OTH", "country": "Netherlands"}
        )
        _board, stranger = self._seat_without_roles(chapter=other.name)
        application, _member = self._failed_approval_awaiting_retry()
        with self.as_user(stranger), authorised_follow_on_steps():
            with self.assertRaises(frappe.PermissionError):
                validate_application_permission_or_throw(application, "approve")

    def test_basic_seat_is_refused(self):
        _board, user = self._seat_without_roles(level="Basic")
        application, member = self._failed_approval_awaiting_retry()
        self._assert_refused_and_nothing_created(user, application, member)

    def test_the_invoice_helper_called_directly_is_still_refused_to_the_seat(self):
        """Outside authorised_follow_on_steps the helper asks the caller's own DocPerms, as before."""
        from verenigingen.services.member.approval.application_payments import (
            create_membership_invoice_with_amount,
        )

        _board, user = self._seat_without_roles()
        _application, member_name = self._failed_approval_awaiting_retry()
        member = frappe.get_doc("Member", member_name)
        membership = frappe.get_doc("Membership", member.current_membership_plan)

        with self.as_user(user):
            with self.assertRaises(frappe.ValidationError):
                create_membership_invoice_with_amount(member, membership, 10)
        self.assertEqual(self._invoices_of(member_name), [])
