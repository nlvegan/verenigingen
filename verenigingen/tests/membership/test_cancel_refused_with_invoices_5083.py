"""#5083: Cancel and "Cancel All" refuse a membership that has invoices.

Frappe's "Cancel All" cancels the linked invoices first, also paid ones, and the membership last. Every
route is run the way the desk runs it: the button (`frappe.desk.form.save.cancel`), "Cancel All" (the
handler of the request, so that hook overrides apply), the list's bulk cancel and `frappe.client.cancel`.
"""

from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from frappe import client
from frappe.desk.doctype.bulk_update.bulk_update import submit_cancel_or_update_docs
from frappe.desk.form import linked_with
from frappe.desk.form.save import cancel
from frappe.utils import add_days, today

from verenigingen.services.member.approval.application_helpers import ensure_payment_modes_exist
from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService
from verenigingen.services.member.lifecycle.member_cleanup_service import get_member_cleanup_service
from verenigingen.services.termination.termination_integration import cancel_membership_safe
from verenigingen.tests.support.attr_patching import patch_db_attr
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.schedule_frequency_fixture import ScheduleFrequencyFixtureMixin
from verenigingen.verenigingen.doctype.membership.cancel_guard import cancel_all_linked_docs
from verenigingen.verenigingen.doctype.membership.membership import cancel_membership

PROFILES = ("Verenigingen Treasurer", "Verenigingen Administrator")
REFUSAL = "cannot be cancelled"
TERMINATE = "Terminate Membership"
WAY_OUT = (
    "first have its invoices cancelled (a draft: deleted) by somebody who may do that, "
    "for example the treasurer."
)


class _Case5083(ScheduleFrequencyFixtureMixin, VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.member = self._create_schedule_test_member("Refuse")

    def _membership(self):
        return self._submit_membership_via_template(
            self.member, "Monthly", "Monthly", start_date=add_days(today(), -30)
        ).name

    def _invoice5083(self, membership, docstatus=1, **fields):
        template = frappe.db.get_value("Membership Type", self._type_of(membership), "membership_type_name")
        invoice = self.create_test_sales_invoice(
            customer=self.member.customer,
            member=self.member.name,
            is_membership_invoice=1,
            custom_coverage_start_date=today(),
            custom_coverage_end_date=add_days(today(), 29),
            remarks=f"5083 {template}",
            **{"membership": membership, **fields},
        )
        if docstatus and invoice.docstatus == 0:
            invoice.submit()
        return invoice.name

    def _type_of(self, membership):
        return frappe.db.get_value("Membership", membership, "membership_type")

    def _pay(self, invoice):
        entry = get_payment_entry("Sales Invoice", invoice)
        entry.reference_no = "5083"
        entry.reference_date = today()
        entry.insert()
        entry.submit()
        self.track_doc("Payment Entry", entry.name)
        return entry.name

    def _user(self, profile):
        email = f"u5083-{frappe.generate_hash(length=8).lower()}@example.com"
        user = frappe.get_doc(
            {"doctype": "User", "email": email, "first_name": "U5083", "enabled": 1}
        ).insert()
        self.track_doc("User", user.name)
        user.set("role_profiles", [{"role_profile": profile}])
        user.role_profile_name = profile
        user.save()
        return user.name

    def _state(self, membership):
        return {
            "membership": frappe.db.get_value(
                "Membership", membership, ["docstatus", "status", "cancellation_date"], as_dict=True
            ),
            "invoices": frappe.get_all(
                "Sales Invoice",
                {"customer": self.member.customer},
                ["name", "docstatus", "status", "outstanding_amount"],
                order_by="name",
            ),
            "schedules": frappe.get_all(
                "Membership Dues Schedule", {"member": self.member.name, "is_template": 0}, pluck="status"
            ),
        }

    def _cancel_all(self, membership):
        """What the desk sends: first the list of linked documents, then "Cancel All" with that list."""
        linked = linked_with.get_submitted_linked_docs("Membership", membership)["docs"]
        frappe.local.form_dict = frappe._dict(
            cmd="frappe.desk.form.linked_with.cancel_all_linked_docs",
            docs=frappe.as_json(linked),
            root_doctype="Membership",
            root_name=membership,
        )
        from frappe.handler import execute_cmd

        try:
            return execute_cmd(frappe.local.form_dict.cmd)
        finally:
            frappe.local.form_dict = frappe._dict()

    def _button(self, membership):
        frappe.local.response = frappe._dict(docs=[])
        cancel("Membership", membership)

    def _assert_refused(self, route, membership):
        frappe.db.savepoint("t5083")
        frappe.local.message_log = []
        with self.assertRaises(frappe.ValidationError) as caught:
            route(membership)
        # What the request handler does with an error.
        frappe.db.rollback(save_point="t5083")
        self.assertIn(REFUSAL, str(caught.exception))
        self.assertIn(WAY_OUT, str(caught.exception))
        return str(caught.exception)


class TestRefusedWithInvoices5083(_Case5083):
    def test_cancel_all_leaves_paid_open_and_draft_invoices_alone(self):
        name = self._membership()
        paid = self._invoice5083(name)
        payment = self._pay(paid)
        self._invoice5083(name)
        self._invoice5083(name, docstatus=0)
        before = self._state(name)
        self.assertEqual(sorted(i.docstatus for i in before["invoices"]), [0, 1, 1], "precondition")

        for profile in PROFILES:
            with self.subTest(profile=profile), self.as_user(self._user(profile)):
                message = self._assert_refused(self._cancel_all, name)
            self.assertIn(TERMINATE, message)
        self.assertEqual(self._state(name), before)
        self.assertEqual(frappe.db.get_value("Payment Entry", payment, "docstatus"), 1)

    def test_cancel_all_refuses_before_it_cancels_an_invoice(self):
        name = self._membership()
        invoice = self._invoice5083(name)
        before = self._state(name)

        with self.assertRaises(frappe.ValidationError):
            self._cancel_all(name)

        # No rollback here: nothing may have been written at all.
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "docstatus"), 1)
        self.assertEqual(self._state(name), before)

    def test_the_other_routes_refuse(self):
        name = self._membership()
        self._invoice5083(name)
        before = self._state(name)
        routes = {
            "button": self._button,
            "client.cancel": lambda m: client.cancel("Membership", m),
            "doc.cancel": lambda m: frappe.get_doc("Membership", m).cancel(),
        }
        for profile in (*PROFILES, "Verenigingen Staff"):
            user = self._user(profile)
            for route, call in routes.items():
                with self.subTest(profile=profile, route=route), self.as_user(user):
                    self._assert_refused(call, name)
        self.assertEqual(self._state(name), before)

    def test_values_sent_with_the_document_do_not_open_it(self):
        """`client.save` takes the document from the request, with any start date or member."""
        name = self._membership()
        invoice = self._invoice5083(name)
        frappe.db.set_value("Sales Invoice", invoice, "membership", None, update_modified=False)
        values = frappe.get_doc("Membership", name).as_dict()
        values.update(start_date=add_days(today(), 400), docstatus=2)

        def send(_name):
            client.save(frappe.as_json(values))

        self._assert_refused(send, name)

    def test_bulk_cancel_in_the_list_refuses(self):
        name = self._membership()
        self._invoice5083(name)
        before = self._state(name)
        user = self._user("Verenigingen Treasurer")

        # The list commits or rolls back each document itself: both stay inside this test's transaction.
        frappe.db.savepoint("bulk5083")
        rollback = frappe.db.rollback
        with self.as_user(user), patch_db_attr("commit", lambda: None):
            with patch_db_attr("rollback", lambda: rollback(save_point="bulk5083")):
                failed = submit_cancel_or_update_docs("Membership", [name], action="cancel")

        self.assertEqual(failed, [name])
        self.assertEqual(self._state(name), before)

    def test_an_invoice_without_the_membership_link_counts(self):
        """Linked through the dues schedule or the member only, Frappe would not even offer "Cancel All"."""
        name = self._membership()
        schedule = frappe.db.get_value("Membership Dues Schedule", {"membership": name, "is_template": 0})
        self.assertTrue(schedule, "precondition")
        for label, fields in {
            "member": {},
            "schedule": {"membership_dues_schedule_display": schedule, "is_membership_invoice": 0},
        }.items():
            with self.subTest(link=label):
                frappe.db.savepoint("link5083")
                invoice = self._invoice5083(name)
                for field, value in {"membership": None, **fields}.items():
                    # PROBE SHORTCUT: an invoice of an import or of before the link existed.
                    frappe.db.set_value("Sales Invoice", invoice, field, value, update_modified=False)
                self._assert_refused(self._button, name)
                frappe.db.rollback(save_point="link5083")

    def test_an_ended_membership_keeps_its_invoices_too(self):
        name = self._membership()
        self._invoice5083(name)
        self.assertTrue(cancel_membership_safe(name), "precondition")
        before = self._state(name)

        with self.as_user(self._user("Verenigingen Treasurer")):
            message = self._assert_refused(self._cancel_all, name)

        self.assertIn("has ended", message)
        self.assertNotIn(TERMINATE, message)
        self.assertEqual(self._state(name), before)

    def test_a_membership_with_only_a_draft_invoice_is_refused(self):
        name = self._membership()
        self._invoice5083(name, docstatus=0)

        self._assert_refused(self._button, name)

    def test_an_invoice_dated_on_the_start_date_counts(self):
        name = self._membership()
        invoice = self._invoice5083(name)
        start = frappe.db.get_value("Membership", name, "start_date")
        # PROBE SHORTCUT: the first invoice of before the invoices had the link.
        frappe.db.set_value(
            "Sales Invoice",
            invoice,
            {"membership": None, "custom_coverage_start_date": start},
            update_modified=False,
        )

        self._assert_refused(self._button, name)

    def test_cancel_all_of_another_document_refuses_a_membership_in_its_list(self):
        name = self._membership()
        invoice = self._invoice5083(name)
        docs = [{"doctype": "Sales Invoice", "name": invoice, "docstatus": 1}]
        docs.append({"doctype": "Membership", "name": name, "docstatus": 1})

        with self.assertRaises(frappe.ValidationError) as caught:
            cancel_all_linked_docs(frappe.as_json(docs), root_doctype="Member", root_name=self.member.name)

        self.assertIn(REFUSAL, str(caught.exception))
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "docstatus"), 1)

    def test_who_may_not_cancel_does_not_learn_about_the_invoices(self):
        name = self._membership()
        self._invoice5083(name)

        # Straight to the override: the desk's list of linked documents already needs read access.
        with self.as_user(self._user("Verenigingen Member")):
            with self.assertRaises(frappe.PermissionError):
                cancel_all_linked_docs("[]", root_doctype="Membership", root_name=name)


class TestStillPossible5083(_Case5083):
    def test_a_membership_without_invoices_can_be_cancelled(self):
        for profile in (*PROFILES, "Verenigingen Staff"):
            with self.subTest(profile=profile):
                self.member = self._create_schedule_test_member("Mistake")
                name = self._membership()
                with self.as_user(self._user(profile)):
                    self._button(name)
                state = self._state(name)
                self.assertEqual(state["membership"].docstatus, 2)
                self.assertEqual(state["schedules"], ["Cancelled"])

    def test_cancel_all_of_a_membership_without_invoices_goes_to_frappe(self):
        name = self._membership()

        with self.as_user(self._user("Verenigingen Treasurer")):
            self._cancel_all(name)

        self.assertEqual(self._state(name)["membership"].docstatus, 2)

    def test_a_cancelled_invoice_does_not_count(self):
        name = self._membership()
        frappe.get_doc("Sales Invoice", self._invoice5083(name)).cancel()

        self._button(name)

        self.assertEqual(self._state(name)["membership"].docstatus, 2)

    def test_an_older_invoice_of_the_member_does_not_count(self):
        name = self._membership()
        invoice = self._invoice5083(name)
        start = frappe.db.get_value("Membership", name, "start_date")
        # PROBE SHORTCUT: an invoice of an earlier membership, before the invoices had the link.
        frappe.db.set_value(
            "Sales Invoice",
            invoice,
            {"membership": None, "custom_coverage_start_date": add_days(start, -40)},
            update_modified=False,
        )

        self._button(name)

        self.assertEqual(self._state(name)["membership"].docstatus, 2)

    def test_the_endings_that_keep_the_document_are_not_refused(self):
        for label, end in {"termination": cancel_membership_safe, "cancel_membership": cancel_membership}.items():
            with self.subTest(route=label):
                self.member = self._create_schedule_test_member("Ending")
                name = self._membership()
                invoice = self._invoice5083(name)

                end(name)

                state = self._state(name)["membership"]
                self.assertEqual((state.docstatus, state.status), (1, "Cancelled"))
                self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "docstatus"), 1)

    def test_deleting_the_member_may_still_cancel_the_membership(self):
        name = self._membership()
        invoice = self._invoice5083(name)
        # An unlinked invoice: the deletion's cancel went through before #5083 and still must.
        frappe.db.set_value("Sales Invoice", invoice, "membership", None, update_modified=False)

        get_member_cleanup_service().handle_member_deletion(frappe.get_doc("Member", self.member.name))

        self.assertFalse(frappe.db.exists("Membership", name))


class TestSharedCustomer5083(_Case5083):
    """Members can share a Customer. `Sales Invoice.member` is then a copy of `Customer.member`."""

    def setUp(self):
        super().setUp()
        self.payer = self.member
        self.payers = self._membership()
        self.member = self._create_schedule_test_member("Family")
        frappe.db.set_value("Member", self.member.name, "customer", self.payer.customer)
        frappe.db.set_value("Customer", self.payer.customer, "member", self.payer.name)
        self.member.reload()
        self.other = self.member
        self.others = self._membership()

    def _unlinked(self, membership, **values):
        """An invoice of before the link existed, for the member of `membership`."""
        self.member = self.payer if membership == self.payers else self.other
        invoice = self._invoice5083(membership)
        values = {"membership": None, **values}
        # PROBE SHORTCUT: an invoice of an import or of before the link existed.
        frappe.db.set_value("Sales Invoice", invoice, values, update_modified=False)
        return invoice

    def _schedule_of(self, membership):
        return frappe.db.get_value("Membership Dues Schedule", {"membership": membership, "is_template": 0})

    def test_the_invoice_of_a_family_member_does_not_block(self):
        cases = {
            "by its dues schedule": {"membership_dues_schedule_display": self._schedule_of(self.others)},
            "by its member": {"member": self.other.name},
        }
        for label, values in cases.items():
            with self.subTest(label):
                frappe.db.savepoint("family5083")
                invoice = self._unlinked(self.others, **values)
                if label == "by its dues schedule":
                    # What Frappe stores: the Customer's member, not the one the invoice was made for.
                    self.assertEqual(
                        frappe.db.get_value("Sales Invoice", invoice, "member"), self.payer.name
                    )
                self._button(self.payers)
                self.assertEqual(frappe.db.get_value("Membership", self.payers, "docstatus"), 2)
                frappe.db.rollback(save_point="family5083")

    def test_an_invoice_that_names_nobody_blocks_both(self):
        self._unlinked(self.others, member=None)

        for name in (self.payers, self.others):
            self._assert_refused(self._button, name)

    def test_a_member_name_copied_from_the_customer_is_not_trusted(self):
        self._unlinked(self.others, membership_dues_schedule_display=None)

        self._assert_refused(self._button, self.others)


class TestTheWayOut5083(_Case5083):
    def test_treasurer_cancels_the_invoices_and_staff_the_membership(self):
        name = self._membership()
        paid = self._invoice5083(name)
        payment = self._pay(paid)
        open_one = self._invoice5083(name)
        draft = self._invoice5083(name, docstatus=0)
        treasurer = self._user("Verenigingen Treasurer")
        staff = self._user("Verenigingen Staff")
        with self.as_user(staff):
            self._assert_refused(self._button, name)

        with self.as_user(treasurer):
            for doctype, document in (("Payment Entry", payment), ("Sales Invoice", paid), ("Sales Invoice", open_one)):
                frappe.local.response = frappe._dict(docs=[])
                cancel(doctype, document)
            # A draft cannot be cancelled, only deleted.
            client.delete("Sales Invoice", draft)
        with self.as_user(staff):
            self._button(name)

        self.assertEqual(self._state(name)["membership"].docstatus, 2)


class TestFailedApproval5083(_Case5083):
    def test_the_approver_gets_no_cancel_advice_about_an_undone_membership(self):
        ensure_payment_modes_exist()
        mtype = self.create_test_membership_type(amount=24.0)
        member = self.create_test_member(
            first_name="Failed",
            last_name="Approval5083",
            email=f"failed5083-{frappe.generate_hash(length=8).lower()}@example.com",
            selected_membership_type=mtype.name,
        )
        frappe.db.savepoint("approval5083")
        frappe.local.message_log = []

        # Mock justified: why the last save of the Member fails does not matter
        with patch(
            "verenigingen.utils.document_save_retry.save_with_timestamp_retry",
            side_effect=frappe.ValidationError("the member could not be saved"),
        ):
            with self.assertRaises(frappe.ValidationError) as caught:
                MembershipCreationService().create_membership_on_approval(member, create_invoice=True)
        read = [str(caught.exception), *(str(message) for message in frappe.local.message_log)]
        print("APPROVER READS", read)
        frappe.db.rollback(save_point="approval5083")

        self.assertNotIn(REFUSAL, " ".join(read))
        self.assertIn("the member could not be saved", read[0])
        self.assertFalse(frappe.db.exists("Membership", {"member": member.name}))
        self.assertFalse(frappe.db.exists("Sales Invoice", {"member": member.name}))
