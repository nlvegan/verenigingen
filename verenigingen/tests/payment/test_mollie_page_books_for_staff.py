"""The Mollie payments page books for a Staff user who has no booking rights in ERPNext.

Staff read the accounts and do not book in them. The page is the exception: its own check decides who may use it,
on the real user, and the booking after that runs without the user's own document rights
(`authorised_follow_on_steps`, #1930). The same services called from anywhere else stay refused.

The user is made through the real Role Profile. Only the Mollie SDK client is stubbed, so nothing here can reach
Mollie; the matching, the Bank Transaction, the Payment Entry and the Sales Invoice are the real ones.
"""

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.api import mollie_bulk_run_api
from verenigingen.services.mollie_debug_service import MollieDebugService
from verenigingen.templates.pages import mollie_payment_processing as page
from verenigingen.templates.pages import mollie_payments_debug as debug_page
from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackup
from verenigingen.tests.support.mollie_client_test_isolation import isolate_mollie_client
from verenigingen.utils.secure_operations import follow_on_ignore_permissions
from verenigingen.verenigingen_payments.mollie.core.client import MollieClient
from verenigingen.verenigingen_payments.mollie.services import bulk_payment_admin_service
from verenigingen.verenigingen_payments.mollie.tests.test_dues_payment_processor_creation_unit import (
    DuesCreationTestBase,
    FakeMolliePayment,
    _make_eur_invoice,
)
from verenigingen.verenigingen_payments.services import mollie_bulk_run_service
from verenigingen.verenigingen_payments.services.mollie_payment_orchestrator import get_payment_orchestrator
from verenigingen.verenigingen_payments.services.payment import payment_entry_service
from verenigingen.verenigingen_payments.utils import payment_processing_recovery as recovery

AMOUNT = 22.5
PAYER_IBAN = "NL91ABNA0417164300"
BOOKED = ("Bank Transaction", "Payment Entry", "Sales Invoice", "Journal Entry")


class _StubbedMollie:
    """The Mollie SDK client: hands out the payments of the test and knows no other."""

    def __init__(self, payments):
        self._by_id = {payment.id: payment for payment in payments}
        self.payments = SimpleNamespace(get=self._by_id.__getitem__, list=lambda **params: self._page())
        self.customers = SimpleNamespace(get=self._customer)

    def _page(self):
        page_of_payments = _Page(self._by_id.values())
        return page_of_payments

    def _customer(self, customer_id):
        own = [p for p in self._by_id.values() if p.customer_id == customer_id]
        return SimpleNamespace(
            name="Stub", email="stub@example.com", payments=SimpleNamespace(list=lambda **params: _Page(own))
        )


class _Page(list):
    def has_next(self):
        return False


class TestMolliePageBooksForStaff(DuesCreationTestBase):
    def setUp(self):
        # The page commits as it books, so the settings below would outlive the rollback of the test
        settings = CommittingSingletonBackup("Verenigingen Settings", "Verenigingen Payments Settings", "Mollie Settings")
        settings.backup()
        self.addCleanup(settings.restore)
        super().setUp()
        self.staff = self._profile_user_mp("Verenigingen Staff")
        self.member = self._member_with_customer()
        self.mollie_customer = f"cst_{frappe.generate_hash(length=10)}"
        frappe.db.set_value("Member", self.member.name, {"mollie_customer_id": self.mollie_customer, "iban": None})
        membership_type = self.create_test_membership_type(amount=AMOUNT)
        frappe.db.set_single_value("Verenigingen Settings", "default_membership_type", membership_type.name)
        frappe.db.set_single_value("Verenigingen Settings", "mode_of_payment", None)

        self.payments = [self._payment_mp()]
        isolate_mollie_client(self)
        # Mock justified: the SDK client is the outside boundary (it talks to Mollie)
        transport = patch.object(MollieClient, "_get_mollie_client", lambda client: _StubbedMollie(self.payments))
        transport.start()
        self.addCleanup(transport.stop)

    def _profile_user_mp(self, *profiles):
        email = f"mollie-page-{frappe.generate_hash(length=8)}0@example.com"
        frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "MolliePage",
                "send_welcome_email": 0,
                "role_profiles": [{"role_profile": profile} for profile in profiles],
            }
        ).insert()
        if profiles == ("Verenigingen Staff",):
            with self.as_user(email):
                for doctype in BOOKED:
                    self.assertFalse(frappe.has_permission(doctype, "create"), f"setup: may create {doctype}")
        return email

    def _payment_mp(self, **values):
        stamp = f"{today()}T10:00:00+00:00"
        payment = FakeMolliePayment(
            **{
                "id": f"tr_{frappe.generate_hash(length=20)}",
                "value": f"{AMOUNT:.2f}",
                "customer_id": getattr(self, "mollie_customer", None),
                "paid_at": stamp,
                **values,
            }
        )
        payment.created_at = stamp
        payment.method = "ideal"
        payment.metadata = {}
        payment.details = {"consumerName": "Payer", "consumerAccount": PAYER_IBAN}
        return payment

    def _open_invoice(self, member=None):
        member = member or self.member
        invoice = _make_eur_invoice(
            self.company,
            member.customer,
            self.income_account,
            AMOUNT,
            coverage_start=add_days(today(), -15),
            coverage_end=add_days(today(), 15),
            selling_price_list=self._ensure_selling_price_list("EUR"),
        )
        frappe.db.set_value("Sales Invoice", invoice.name, "member", member.name)
        return invoice.name

    def _booked(self, payment):
        """(Bank Transactions, Payment Entries) of a payment, as (name, docstatus, owner)."""
        fields = ["name", "docstatus", "owner"]
        return (
            frappe.get_all("Bank Transaction", {"reference_number": payment.id}, fields),
            frappe.get_all("Payment Entry", {"reference_no": payment.id}, fields),
        )

    def _assert_nothing_booked(self, *payments):
        for payment in payments or self.payments:
            self.assertEqual(self._booked(payment), ([], []))
        # the bank account of the payer is saved with the first booking step
        self.assertFalse(frappe.db.get_value("Member", self.member.name, "iban"))
        self.assertFalse(frappe.db.exists("Bank Account", {"iban": PAYER_IBAN}))
        self.assertEqual(frappe.db.count("Sales Invoice", {"owner": self.staff}), 0)

    def _assert_booked_and_linked(self, payment, invoice):
        transactions, entries = self._booked(payment)
        self.assertEqual([(t.docstatus, t.owner) for t in transactions], [(1, self.staff)])
        self.assertEqual([(e.docstatus, e.owner) for e in entries], [(1, self.staff)])
        self.assertTrue(
            frappe.db.exists(
                "Bank Transaction Payments", {"parent": transactions[0].name, "payment_entry": entries[0].name}
            )
        )
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount"), 0)
        self.assertTrue(frappe.db.count("GL Entry", {"voucher_no": entries[0].name}))
        self.assertIsNone(follow_on_ignore_permissions(), "the scope outlived the page's call")

    def _ids(self, payments=None):
        return json.dumps([payment.id for payment in payments or self.payments])

    # -- the page, from start to end ---------------------------------------------------------------------

    def test_staff_open_the_page_and_retrieve_the_payments(self):
        with self.as_user(self.staff):
            page.get_context(frappe._dict())
            of_customer = page.retrieve_customer_payments_for_processing(self.mollie_customer)
            of_members = page.bulk_retrieve_all_member_payments(retrieval_mode="customer")
            of_all = page.bulk_retrieve_all_member_payments(retrieval_mode="global_payments")
        self.assertEqual([p["id"] for p in of_customer["payments"]], [self.payments[0].id], of_customer)
        for result in (of_customer, of_members, of_all):
            self.assertFalse(result.get("error"), result)
        self._assert_nothing_booked()

    def test_staff_process_the_dues_payments_of_a_customer(self):
        invoice = self._open_invoice()
        frappe.cache().delete(f"dues_batch_limit:{self.staff}")
        with self.as_user(self.staff):
            result = page.batch_process_dues_payments(self._ids(), self.mollie_customer)
        self.assertEqual((result.get("processed"), result.get("errors")), (1, 0), result)
        self._assert_booked_and_linked(self.payments[0], invoice)

    def test_staff_process_selected_payments_on_their_invoice(self):
        invoice = self._open_invoice()
        modes = {self.payments[0].id: {"mode": "bt_pe_reconcile", "matching_invoice": invoice}}
        with self.as_user(self.staff):
            result = page.bulk_process_member_payments(self._ids(), 1, json.dumps(modes))
        self.assertEqual((result.get("processed"), result.get("errors")), (1, 0), result)
        self._assert_booked_and_linked(self.payments[0], invoice)

    def test_staff_process_a_payment_without_an_invoice(self):
        """No invoice: the entry is booked on the customer, not allocated."""
        with self.as_user(self.staff):
            result = page.bulk_process_member_payments(self._ids(), 1)
        self.assertEqual((result.get("processed"), result.get("errors")), (1, 0), result)
        _transactions, entries = self._booked(self.payments[0])
        self.assertEqual([(e.docstatus, e.owner) for e in entries], [(1, self.staff)])

    def test_staff_process_payments_as_bank_transaction_only(self):
        self.payments.append(self._payment_mp(customer_id=None))
        known, anonymous = self.payments
        modes = {known.id: {"mode": "bt_only"}, anonymous.id: {"mode": "bt_only_anonymous"}}
        with self.as_user(self.staff):
            result = page.bulk_process_member_payments(self._ids(), 1, json.dumps(modes))
        self.assertEqual((result.get("processed"), result.get("errors")), (2, 0), result)
        for payment in self.payments:
            transactions, entries = self._booked(payment)
            self.assertEqual([t.docstatus for t in transactions], [1])
            self.assertEqual(entries, [])

    def test_staff_finish_a_bank_transaction_that_was_left_as_a_draft(self):
        invoice = self._open_invoice()
        with self.as_user(self.staff):
            page.bulk_process_member_payments(self._ids(), 1, json.dumps({self.payments[0].id: {"mode": "bt_only"}}))
        transaction = self._booked(self.payments[0])[0][0].name
        for doctype in ("Bank Transaction", "Bank Transaction Payments"):
            frappe.db.set_value(doctype, {"name" if doctype == "Bank Transaction" else "parent": transaction}, "docstatus", 0)
        modes = {self.payments[0].id: {"mode": "bt_pe_reconcile", "matching_invoice": invoice}}
        with self.as_user(self.staff):
            result = page.bulk_process_member_payments(self._ids(), 1, json.dumps(modes))
        self.assertEqual((result.get("processed"), result.get("errors")), (1, 0), result)
        self._assert_booked_and_linked(self.payments[0], invoice)

    def _drafts_mp(self):
        """A draft Bank Transaction and a draft Payment Entry, as a processing step can hand them over."""
        first = payment_entry_service.create_payment_entry_from_invoice(
            invoice_name=self._open_invoice(),
            amount=Decimal("5"),
            posting_date=getdate(),
            reference_no="mp-first",
            reference_date=getdate(),
            mode_of_payment="Mollie",
        )
        entry = frappe.copy_doc(first)
        entry.update({"reference_no": "mp-draft", "docstatus": 0})
        entry.insert()
        transaction = frappe.get_doc(
            {
                "doctype": "Bank Transaction",
                "date": today(),
                "deposit": 5,
                "currency": "EUR",
                "company": self.company,
                "bank_account": frappe.db.get_value("Bank Account", {"company": self.company}),
            }
        ).insert()
        return SimpleNamespace(bank_transaction=transaction.name, payment_entry=entry.name)

    def _docstatus_mp(self, drafts):
        return (
            frappe.db.get_value("Bank Transaction", drafts.bank_transaction, "docstatus"),
            frappe.db.get_value("Payment Entry", drafts.payment_entry, "docstatus"),
        )

    def test_drafts_of_a_payment_are_submitted_on_the_page_only(self):
        drafts = self._drafts_mp()
        self.assertEqual(self._docstatus_mp(drafts), (0, 0), "setup")
        submit = MollieDebugService()._submit_processed_documents
        with self.as_user(self.staff):
            submit(drafts, "tr_x", {})
            self.assertEqual(self._docstatus_mp(drafts), (0, 0), "outside the page")
            answer = {}
            with page.page_booking():
                submit(drafts, "tr_x", answer)
        self.assertNotIn("submit_error", answer)
        self.assertEqual(self._docstatus_mp(drafts), (1, 1))

    def _queued_by(self, call, user=None):
        """What `call` puts on the queue, as (dotted path, arguments); nothing is really queued."""
        queued = []

        def enqueue(method, queue=None, timeout=None, job_name=None, **kwargs):
            queued.append((method, kwargs))
            return SimpleNamespace(id=f"job-{len(queued)}")

        # Mock justified: the queue is a boundary; the job itself is run below, as the worker does
        with patch.object(frappe, "enqueue", enqueue), self.as_user(user or self.staff):
            result = call()
        return result, queued

    def test_more_than_a_hundred_payments_are_booked_by_the_job_of_the_page(self):
        invoice = self._open_invoice()
        ids = [f"tr_{frappe.generate_hash(length=20)}" for _ in range(100)] + [self.payments[0].id]
        modes = {self.payments[0].id: {"mode": "bt_pe_reconcile", "matching_invoice": invoice}}
        result, queued = self._queued_by(
            lambda: page.bulk_process_member_payments(json.dumps(ids), 1, json.dumps(modes))
        )
        self.assertTrue(result.get("queued"), result)
        self.assertEqual(len(queued), 2)
        method, arguments = queued[1]
        self.assertEqual(arguments["payment_ids"], [self.payments[0].id])
        # a worker runs the job as the user who queued it, in a new process: no flag comes along
        self.assertIsNone(follow_on_ignore_permissions())
        with self.as_user(self.staff):
            outcome = frappe.get_attr(method)(**arguments)
        self.assertEqual((outcome.get("processed"), outcome.get("errors")), (1, 0), outcome)
        self._assert_booked_and_linked(self.payments[0], invoice)

    def test_a_bulk_run_started_on_the_page_books(self):
        invoice = self._open_invoice()
        started, queued = self._queued_by(lambda: mollie_bulk_run_api.start_bulk_run(add_days(today(), -1), today()))
        self.assertEqual([arguments for _method, arguments in queued], [{"run_name": started["run_name"]}])
        method, arguments = queued[0]
        with self.as_user(self.staff):
            frappe.get_attr(method)(**arguments)
        run = frappe.get_doc("Mollie Bulk Run", started["run_name"])
        self.assertEqual((run.status, run.total_succeeded, run.total_failed), ("Completed", 1, 0), run.last_error)
        self._assert_booked_and_linked(self.payments[0], invoice)

    def test_staff_scan_preview_and_run_the_recovery(self):
        with self.as_user(self.staff):
            page.bulk_process_member_payments(self._ids(), 1, json.dumps({self.payments[0].id: {"mode": "bt_only"}}))
            scan = page.scan_incomplete_payments()
            preview = page.preview_payment_recovery(self._ids())
            status = page.get_payment_status(self.payments[0].id)
            result = page.execute_payment_recovery(self._ids())
        for answer in (scan, preview, status, result):
            self.assertNotIn("error", answer)
        self.assertEqual(status["status"], "partial")
        self.assertEqual((result["completed"], result["errors"]), (1, 0), result)
        self._assert_booked_and_linked(self.payments[0], result["results"][0]["sales_invoice"])
        self.assertEqual(
            frappe.db.get_value("Sales Invoice", result["results"][0]["sales_invoice"], ["docstatus", "owner"]),
            (1, self.staff),
        )

    # -- nothing but the page ----------------------------------------------------------------------------

    def _assert_the_services_refuse_staff(self):
        invoice = self._open_invoice()
        payment = self.payments[0]
        calls = {
            "payment entry service": lambda: payment_entry_service.create_payment_entry_from_invoice(
                invoice_name=invoice,
                amount=Decimal("5"),
                posting_date=getdate(),
                reference_no=payment.id,
                reference_date=getdate(),
                mode_of_payment="Mollie",
            ),
            "dues processor": lambda: self.processor.process_dues_payment(
                payment.id, payment=payment, invoice_name=invoice
            ),
            "invoice": lambda: self.processor._create_simple_invoice(
                self.member, "Any", getdate(), getdate(), AMOUNT, getdate()
            ),
            "entry without invoice": lambda: self.processor._create_payment_entry_for_dues(
                self.member.name, payment, allow_invoice_creation=False
            ),
            "orchestrator": lambda: get_payment_orchestrator().process_payment(
                payment.id, invoice_name=invoice, create_missing_invoice=True
            ),
            "service of both pages": lambda: MollieDebugService().bulk_process_member_payments([payment.id], 1),
            "dues batch of both pages": lambda: MollieDebugService().batch_process_dues_payments([payment.id]),
            "shared job": lambda: bulk_payment_admin_service.process_payment_batch_job(1, [payment.id], 1, None, "x"),
            "recovery": lambda: recovery.complete_partial_payments([payment.id], dry_run=False),
        }
        for label, call in calls.items():
            with self.subTest(call=label):
                with self.as_user(self.staff):
                    try:
                        call()
                    except (frappe.PermissionError, frappe.ValidationError):
                        pass
                self._assert_nothing_booked()

    def test_a_direct_call_of_the_services_is_refused(self):
        self.expectErrorLog(
            "Sales Invoice Creation Error",
            "Dues Payment Processing Error",
            "Mollie Payment Orchestrator Error",
            "Bank Transaction Creation Error",
        )
        self._assert_the_services_refuse_staff()

    def test_the_debug_page_books_nothing_for_staff(self):
        frappe.cache().delete(f"dues_batch_limit:{self.staff}")
        with self.as_user(self.staff):
            debug_page.bulk_process_member_payments(self._ids(), 1)
            self._assert_nothing_booked()
            debug_page.batch_process_dues_payments(self._ids())
        self._assert_nothing_booked()

    def test_the_job_of_the_debug_page_is_not_the_job_of_this_page(self):
        ids = [f"tr_{frappe.generate_hash(length=20)}" for _ in range(100)] + [self.payments[0].id]
        _result, queued = self._queued_by(
            lambda: debug_page.bulk_process_member_payments(json.dumps(ids), 1),
            user=self._profile_user_mp("Verenigingen Administrator"),
        )
        method, arguments = queued[1]
        with self.as_user(self.staff):
            frappe.get_attr(method)(**arguments)
        self._assert_nothing_booked()

    # -- all or nothing: what cannot be finished is refused before the first write ------------------------

    def _process_as(self, user, invoice, on=page):
        """One payment on `invoice`, the way the browser asks for it. Returns the answer for that payment."""
        modes = {self.payments[0].id: {"mode": "bt_pe_reconcile", "matching_invoice": invoice}}
        with self.as_user(user):
            result = on.bulk_process_member_payments(self._ids(), 1, json.dumps(modes))
        self.assertIsNone(follow_on_ignore_permissions())
        return result

    def _ways_to_name(self, invoice):
        """The page, its job and the debug page: every way on which the caller names the invoice."""
        modes = {self.payments[0].id: {"mode": "bt_pe_reconcile", "matching_invoice": invoice}}

        def job():
            with self.as_user(self.staff):
                return page.process_payment_batch_job(1, [self.payments[0].id], 1, modes, "x")

        return {
            "page": lambda: self._process_as(self.staff, invoice),
            "job": job,
            "debug page": lambda: self._process_as(self.administrator, invoice, on=debug_page),
        }

    def test_an_invoice_that_is_not_an_open_one_of_the_payer_is_refused(self):
        self.expectErrorLog("Mollie Payment Orchestrator Error")
        self.administrator = self._profile_user_mp("Verenigingen Administrator")
        other = self._open_invoice(self._member_with_customer())
        cancelled, draft = self._open_invoice(), self._open_invoice()
        frappe.get_doc("Sales Invoice", cancelled).cancel()
        frappe.db.set_value("Sales Invoice", draft, "docstatus", 0)
        invoices = {
            "of another member": other,
            "cancelled": cancelled,
            "draft": draft,
            "not existing": "ACC-SINV-NONE",
            # finds the payer's own open invoice, but it is not a name
            "a filter": {"invoice_name": {"name": self._open_invoice()}},
        }
        for label, invoice in invoices.items():
            for way, book in self._ways_to_name(invoice).items():
                with self.subTest(invoice=label, way=way):
                    result = book()
                    self.assertEqual((result["processed"], result["errors"]), (0, 1), result)
                    self.assertIn("submitted invoice of the payer", result["results"][0]["error"])
                    self._assert_nothing_booked()
        self.assertEqual(frappe.db.get_value("Sales Invoice", other, "outstanding_amount"), AMOUNT)

    def test_an_invoice_of_another_member_on_the_same_customer_is_accepted(self):
        """A parent or partner who pays for two members: one customer, an invoice for each of them."""
        child = self._member_with_customer()
        frappe.db.set_value("Member", child.name, "customer", self.member.customer)
        child.reload()
        invoice = self._open_invoice(child)
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "member"), child.name, "setup")
        result = self._process_as(self.staff, invoice)
        self.assertEqual((result["processed"], result["errors"]), (1, 0), result)
        self._assert_booked_and_linked(self.payments[0], invoice)

    def _limit_to_another_customer(self, user):
        frappe.get_doc(
            {
                "doctype": "User Permission",
                "user": user,
                "allow": "Customer",
                "for_value": self._member_with_customer().customer,
            }
        ).insert()

    def _ways_to_book(self):
        """Everything on the page that books, for one payment that has an open invoice."""
        return {
            "named invoice": lambda: page.bulk_process_member_payments(
                self._ids(),
                1,
                json.dumps({self.payments[0].id: {"mode": "bt_pe_reconcile", "matching_invoice": self.invoice}}),
            ),
            "matched invoice": lambda: page.bulk_process_member_payments(self._ids(), 1),
            "job": lambda: page.process_payment_batch_job(1, [self.payments[0].id], 1, None, "x"),
            "dues batch": lambda: page.batch_process_dues_payments(self._ids(), self.mollie_customer),
            "recovery": lambda: page.execute_payment_recovery(self._ids()),
        }

    def _assert_every_way_is_refused(self, user, ways=None):
        self.expectErrorLog(
            "Mollie Payment Orchestrator Error",
            "Dues Payment Processing Error",
            "Mollie payments page: no usable service user",
            "Execute payment recovery error",
            "Bulk process member payments error",
            "Mollie batch process dues payments error",
        )
        for way, book in (ways or self._ways_to_book()).items():
            with self.subTest(way=way):
                frappe.cache().delete(f"dues_batch_limit:{user}")
                with self.as_user(user):
                    try:
                        answer = book()
                    except frappe.PermissionError:
                        answer = {"error": "refused"}
                self.assertTrue(answer.get("error") or answer.get("errors"), answer)
                self._assert_nothing_booked()
                self.assertEqual(frappe.db.count("Sales Invoice", {"owner": user}), 0)

    def test_a_user_who_may_not_read_the_invoice_books_nothing(self):
        self.invoice = self._open_invoice()
        self._limit_to_another_customer(self.staff)
        with self.as_user(self.staff):
            self.assertFalse(frappe.has_permission("Sales Invoice", "read", self.invoice), "setup")
        self._assert_every_way_is_refused(self.staff)

    def test_no_invoice_is_made_that_the_user_may_not_read(self):
        self._limit_to_another_customer(self.staff)
        ways = {"recovery": lambda: page.execute_payment_recovery(self._ids())}
        self._assert_every_way_is_refused(self.staff, ways)

    def test_a_system_administrator_is_refused_before_anything_is_written(self):
        """May make bank transactions, and has no right on payment entries or invoices."""
        self.invoice = self._open_invoice()
        self._assert_every_way_is_refused(self._profile_user_mp("Verenigingen System Administrator"))

    def test_who_may_not_make_payment_entries_leaves_no_bank_transaction_without_one(self):
        """A bank transaction alone would be the first half of the booking."""
        system_administrator = self._profile_user_mp("Verenigingen System Administrator")
        # reads invoices and the Mollie settings; on the debug page nothing is done on this user's behalf
        with_staff = self._profile_user_mp("Verenigingen System Administrator", "Verenigingen Staff")
        ids, one = self._ids(), self.payments[0].id
        self.invoice = None
        self._assert_every_way_is_refused(
            system_administrator, {"no invoice": lambda: page.bulk_process_member_payments(ids, 1)}
        )
        self._assert_every_way_is_refused(
            with_staff, {"debug, no invoice": lambda: debug_page.bulk_process_member_payments(ids, 1)}
        )
        self.invoice = self._open_invoice()
        with self.as_user(with_staff):
            self.assertTrue(frappe.has_permission("Sales Invoice", "read", self.invoice), "setup")
        modes = json.dumps({one: {"mode": "bt_pe_reconcile", "matching_invoice": self.invoice}})
        self._assert_every_way_is_refused(
            with_staff, {"debug, invoice": lambda: debug_page.bulk_process_member_payments(ids, 1, modes)}
        )

    def test_without_a_usable_webhook_user_nothing_is_booked(self):
        self.invoice = self._open_invoice()
        webhook_user = frappe.db.get_single_value("Verenigingen Payments Settings", "webhook_user")
        self.assertTrue(webhook_user, "setup")
        for state in ("missing", "disabled", "without rights"):
            with self.subTest(state=state):
                frappe.db.set_value("User", webhook_user, "enabled", 0 if state == "disabled" else 1)
                chosen = {"missing": None, "without rights": self._profile_user_mp("Verenigingen Volunteer")}
                frappe.db.set_single_value(
                    "Verenigingen Payments Settings", "webhook_user", chosen.get(state, webhook_user)
                )
                frappe.clear_document_cache("Verenigingen Payments Settings", "Verenigingen Payments Settings")
                self._assert_every_way_is_refused(self.staff)
        frappe.db.set_value("User", webhook_user, "enabled", 1)

    def test_a_member_without_a_customer_is_not_half_booked(self):
        self.expectErrorLog("Mollie Payment Orchestrator Error")
        frappe.db.set_value("Member", self.member.name, "customer", None)
        with self.as_user(self.staff):
            result = page.bulk_process_member_payments(self._ids(), 1)
        self.assertEqual((result["processed"], result["errors"]), (0, 1), result)
        self._assert_nothing_booked()

    # -- the page's own check, on the real user ----------------------------------------------------------

    def test_who_the_page_does_not_admit_books_nothing(self):
        """The page opens for the national board and the treasurer; booking on it was decided for Staff only."""
        self.expectErrorLog(
            "Bulk process member payments error",
            "Mollie batch process dues payments error",
            "Execute payment recovery error",
            "Mollie Bulk Run failed",
        )
        for profile in (
            "Verenigingen Chapter Board Member",
            "Verenigingen Volunteer",
            "Verenigingen National Board Member",
            "Verenigingen Treasurer",
        ):
            outsider = self._profile_user_mp(profile)
            job = page.process_payment_batch_job
            run = frappe.get_doc(
                {"doctype": "Mollie Bulk Run", "date_from": today(), "date_to": today(), "status": "Failed"}
            ).insert()
            calls = {
                "process": lambda: page.bulk_process_member_payments(self._ids(), 1),
                "dues": lambda: page.batch_process_dues_payments(self._ids()),
                "recovery": lambda: page.execute_payment_recovery(self._ids()),
                "job": lambda: job(1, [self.payments[0].id], 1, None, "x"),
                "bulk run": lambda: mollie_bulk_run_service.execute_bulk_run(run.name),
                "start a run": lambda: mollie_bulk_run_api.start_bulk_run(today(), today()),
                "more than a hundred": lambda: page.bulk_process_member_payments(
                    json.dumps([f"tr_{frappe.generate_hash(length=20)}" for _ in range(101)]), 1
                ),
            }
            for label, call in calls.items():
                with self.subTest(profile=profile, call=label):
                    runs = frappe.db.count("Mollie Bulk Run")
                    with self.as_user(outsider), patch.object(frappe, "enqueue") as queue:
                        try:
                            answer = call()
                        except frappe.PermissionError:
                            answer = {"error": "refused"}
                    if label != "bulk run":  # the worker writes the refusal on the run
                        self.assertTrue(answer.get("error"), answer)
                    queue.assert_not_called()
                    self.assertEqual(frappe.db.count("Mollie Bulk Run"), runs)
                    self._assert_nothing_booked()

    def test_the_scope_is_closed_again_after_a_failure(self):
        with self.as_user(self.staff):
            with self.assertRaises(RuntimeError), page.page_booking():
                self.assertTrue(follow_on_ignore_permissions())
                raise RuntimeError("stop")
            self.assertIsNone(follow_on_ignore_permissions())
