"""What the Staff profile may do with the accounts: read them, not book in them.

Every user here is made through the shipped Role Profile. The rights are the site's effective ones (the role rows
in the JSON files, the core grants of custom_docperm_setup and the fixture), so the test covers all three.
The one place where Staff do book, the Mollie payments page, is in test_mollie_page_books_for_staff.
"""

import frappe
from erpnext.accounts.utils import get_fiscal_year
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.api.dd_batch_api import can_create_dd_batches
from verenigingen.www import dues_coverage_manager

STAFF = "Verenigingen Staff"
BOARD = "Verenigingen Chapter Board Member"
BOOKING = ("Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry", "Bank Transaction")
BOOKING_RIGHTS = ("create", "write", "submit", "cancel", "delete")
READ_ONLY = (
    "Sales Invoice",
    "Payment Entry",
    "Bank Transaction",
    "Mode of Payment",
    "Staff ANBI Allocation",
    "ING Checkout Mandate",
    "ING Checkout Transaction",
)
READ_AND_WRITE = ("Donation Campaign", "Periodic Donation Agreement")


class TestStaffReadsTheAccounts(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.staff = self._holder_sra(STAFF)

    def _holder_sra(self, *profiles):
        email = f"sra-{frappe.generate_hash(length=8)}0@example.com"
        frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "Sra",
                "send_welcome_email": 0,
                "role_profiles": [{"role_profile": profile} for profile in profiles],
            }
        ).insert()
        return email

    def _rights_sra(self, user, doctypes, ptypes):
        with self.as_user(user):
            return {(dt, p) for dt in doctypes for p in ptypes if frappe.has_permission(dt, p)}

    def test_staff_do_not_hold_the_booking_role(self):
        self.assertNotIn("Accounts User", frappe.get_roles(self.staff))

    def test_staff_have_no_booking_right_on_any_accounting_document(self):
        self.assertEqual(self._rights_sra(self.staff, BOOKING, BOOKING_RIGHTS), set())
        # control: a treasurer has them, so the check can see a right
        treasurer = self._holder_sra("Verenigingen Treasurer")
        self.assertIn(("Payment Entry", "submit"), self._rights_sra(treasurer, BOOKING, BOOKING_RIGHTS))

    def test_staff_read_and_report_but_do_not_write(self):
        granted = self._rights_sra(self.staff, READ_ONLY, ("read", "report", "export", *BOOKING_RIGHTS))
        self.assertEqual(granted, {(dt, p) for dt in READ_ONLY for p in ("read", "report")})

    def test_staff_edit_campaigns_and_agreements_but_do_not_make_them(self):
        granted = self._rights_sra(self.staff, READ_AND_WRITE, ("read", "report", "write", "create", "delete"))
        self.assertEqual(granted, {(dt, p) for dt in READ_AND_WRITE for p in ("read", "report", "write")})

    def test_the_ledger_stays_closed(self):
        self.assertEqual(self._rights_sra(self.staff, ("GL Entry",), ("read", "report")), set())

    # -- real documents, not only the rights ------------------------------------------------------

    def _booking_documents_sra(self):
        invoice = self.create_test_sales_invoice(self.create_test_member(first_name="SraInv").name)
        journal = frappe.new_doc("Journal Entry")
        journal.update({"company": invoice.company, "posting_date": today(), "voucher_type": "Journal Entry"})
        payment = frappe.new_doc("Payment Entry")
        payment.update({"payment_type": "Receive", "company": invoice.company, "posting_date": today()})
        transaction = frappe.new_doc("Bank Transaction")
        transaction.update({"date": today(), "deposit": 5, "currency": "EUR"})
        return invoice, [frappe.copy_doc(invoice), journal, payment, transaction]

    def test_staff_are_refused_when_they_save_an_accounting_document(self):
        _, unsaved = self._booking_documents_sra()
        with self.as_user(self.staff):
            for doc in unsaved:
                with self.subTest(doctype=doc.doctype), self.assertRaises(frappe.PermissionError):
                    doc.insert()

    def test_staff_open_an_invoice_and_are_refused_when_they_cancel_it(self):
        invoice, _ = self._booking_documents_sra()
        with self.as_user(self.staff):
            self.assertIn(invoice.name, frappe.get_list("Sales Invoice", pluck="name", limit_page_length=0))
            doc = frappe.get_doc("Sales Invoice", invoice.name)
            doc.check_permission("read")
            with self.assertRaises(frappe.PermissionError):
                doc.cancel()
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "docstatus"), 1)

    def test_staff_run_the_anbi_expense_report(self):
        from frappe.desk.query_report import run

        fiscal_year = get_fiscal_year(today())[0]
        filters = {"from_date": today(), "to_date": today(), "fiscal_year": fiscal_year}
        with self.as_user(self.staff):
            self.assertIn("result", run("ANBI Expense Report", filters=filters))
        volunteer = self._holder_sra("Verenigingen Volunteer")
        with self.as_user(volunteer), self.assertRaises(frappe.PermissionError):
            run("ANBI Expense Report", filters=filters)

    def test_the_coverage_page_offers_staff_no_invoices_to_make(self):
        for profile, offered in ((STAFF, False), ("Verenigingen Treasurer", True)):
            with self.subTest(profile=profile), self.as_user(self._holder_sra(profile)):
                context = frappe._dict()
                dues_coverage_manager.get_context(context)
                page = frappe.render_template(
                    frappe.read_file(frappe.get_app_path("verenigingen", "www", "dues-coverage-manager.html")), context
                )
                self.assertEqual('onclick="generateSelectedInvoices()"' in page, offered)
                self.assertIn("function loadCoverageData", page, "control: the page itself is there")

    def test_staff_are_not_offered_the_bank_reconciliation_tool(self):
        """A donation by bank or in cash is booked there, or with a journal entry, by the treasurer."""
        self.assertEqual(self._rights_sra(self.staff, ("Bank Reconciliation Tool",), ("read", "write")), set())
        self.assertIn(
            ("Bank Reconciliation Tool", "read"),
            self._rights_sra(self._holder_sra("Verenigingen Treasurer"), ("Bank Reconciliation Tool",), ("read",)),
        )

    def test_staff_list_the_invoices_for_a_direct_debit(self):
        with self.as_user(self.staff):
            self.assertTrue(can_create_dd_batches())
        for profile in ("Verenigingen Volunteer", BOARD, "Verenigingen Webhook User"):
            with self.subTest(profile=profile), self.as_user(self._holder_sra(profile)):
                self.assertFalse(can_create_dd_batches())

    # -- a chapter board seat next to Staff -------------------------------------------------------

    def _seat_with_sra(self, *extra_profiles):
        """(user, own chapter's invoice, another member's invoice) of a chapter board seat."""
        chapter = self.create_test_chapter()
        ours, theirs = (self.create_test_member(first_name=name) for name in ("SraOurs", "SraTheirs"))
        self.add_member_to_test_chapter(ours.name, chapter.name)
        invoices = []
        for member in (ours, theirs):
            invoice = self.create_test_sales_invoice(member.name)
            frappe.db.set_value("Sales Invoice", invoice.name, "member", member.name)
            invoices.append(invoice.name)
        seat = self.create_test_board_member(chapter.name, permissions_level="Admin")
        user = frappe.get_doc("User", seat.user)
        for profile in extra_profiles:
            user.append("role_profiles", {"role_profile": profile})
        user.save()
        return seat.user, *invoices

    def _listed_sra(self, user):
        with self.as_user(user):
            return set(frappe.get_list("Sales Invoice", pluck="name", limit_page_length=0))

    def test_a_seat_on_the_staff_profile_reads_every_invoice(self):
        seat, ours, theirs = self._seat_with_sra()
        self.assertEqual(self._listed_sra(seat) & {ours, theirs}, {ours}, "control: the seat alone is limited")
        both, ours, theirs = self._seat_with_sra(STAFF)
        self.assertNotIn("Accounts User", frappe.get_roles(both))
        self.assertEqual(self._listed_sra(both) & {ours, theirs}, {ours, theirs})

    def test_a_seat_with_the_staff_profile_in_the_old_field_reads_every_invoice(self):
        seat, ours, theirs = self._seat_with_sra(STAFF)
        frappe.db.delete("User Role Profile", {"parent": seat, "role_profile": STAFF})
        self.assertEqual(self._listed_sra(seat) & {ours, theirs}, {ours}, "control: the role alone does not lift it")
        frappe.db.set_value("User", seat, "role_profile_name", STAFF, update_modified=False)
        self.assertEqual(self._listed_sra(seat) & {ours, theirs}, {ours, theirs})
