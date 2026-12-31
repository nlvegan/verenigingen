"""#4712: all three ING Checkout webhook handlers run as the webhook service user.

Driven through the real handlers as an unauthenticated (Guest) caller. Only the bank boundary is
stubbed: the signature verifier and the rate limiter. The webhook user is built here from the
roles of the shipped "Verenigingen Webhook User" Role Profile, so the result does not depend on
the site's own webhook user (#4786); the settings it touches are restored.

The one injected fault is in ``test_a_failed_payment_entry_is_not_logged_as_success``: the Payment
Entry service raises, because the real failure modes need a broken chart of accounts.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import flt

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase, shared_fixture
from verenigingen.verenigingen_payments.ing_checkout.api import webhook as wh

MODULE = "verenigingen.verenigingen_payments.ing_checkout.api.webhook"
SETTINGS = "Verenigingen Payments Settings"
PROFILE = "Verenigingen Webhook User"
COMPANY = "_Test Company"
BANK_ACCOUNT = "_Test Bank - _TC"
ALERT = (
    "verenigingen.verenigingen_payments.ing_checkout.services.transaction_service."
    "TransactionService.send_payment_entry_failure_alert"
)
PE_SERVICE = (
    "verenigingen.verenigingen_payments.services.payment.payment_entry_service."
    "create_payment_entry_from_invoice"
)


class TestIngWebhooksRunAsWebhookUser4712(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.suffix = frappe.generate_hash(length=8)
        self._session_user = frappe.session.user
        self.addCleanup(frappe.set_user, self._session_user)
        self._restore_settings()
        self.webhook_user = self._make_webhook_user()
        frappe.db.set_single_value(SETTINGS, "webhook_user", self.webhook_user)
        self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
        frappe.local.response = frappe._dict({})
        frappe.local.request_ip = "203.0.113.47"

    # -- fixtures ---------------------------------------------------------------------------

    def track_doc(self, doctype, name, depends_on=None):
        """Remove payments first, then invoices, then customers: an invoice cannot be cancelled once its
        customer is gone, and the factory removes documents of equal priority in the order they were made."""
        priority = {"Payment Entry": 7, "Sales Invoice": 6, "Customer": 3}.get(doctype, 0)
        return self.factory.track_document(doctype, name, priority=priority)

    def _restore_settings(self):
        for field in ("webhook_user", "ing_checkout_bank_account"):
            previous = frappe.db.get_single_value(SETTINGS, field)
            self.addCleanup(self._put_setting, field, previous)

    @staticmethod
    def _put_setting(field, value):
        frappe.db.set_single_value(SETTINGS, field, value)

    def _make_webhook_user(self):
        roles = frappe.get_all("Has Role", filters={"parent": PROFILE, "parenttype": "Role Profile"}, pluck="role")
        self.assertIn("Verenigingen Webhook User", roles, "premise: the shipped Role Profile exists")
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": f"ing4712-{self.suffix}@example.com",
                "first_name": "Ing4712",
                "enabled": 1,
                "send_welcome_email": 0,
                "user_type": "System User",
                "roles": [{"role": role} for role in roles],
            }
        ).insert(ignore_permissions=True)
        self.track_doc("User", user.name)
        return user.name

    def _make_mandate(self, status="Pending"):
        mandate = frappe.get_doc(
            {
                "doctype": "ING Checkout Mandate",
                "mandate_id": f"MND-4712-{self.suffix}",
                "mandate_type": "recurring",
                "status": status,
                "debtor_name": "Debtor 4712",
                "debtor_iban": "NL91ABNA0417164300",
            }
        ).insert(ignore_permissions=True)
        self.track_doc("ING Checkout Mandate", mandate.name)
        return mandate

    @shared_fixture
    def _ensure_masters_4712(self):
        """Own Customer Group, Territory and Item (leaf rows under the standard roots)."""
        group, territory, item = "ING4712 Group", "ING4712 Territory", "ING4712 Item"
        if not frappe.db.exists("Customer Group", group):
            frappe.get_doc(
                {"doctype": "Customer Group", "customer_group_name": group, "parent_customer_group": "All Customer Groups"}
            ).insert(ignore_permissions=True)
        if not frappe.db.exists("Territory", territory):
            frappe.get_doc(
                {"doctype": "Territory", "territory_name": territory, "parent_territory": "All Territories"}
            ).insert(ignore_permissions=True)
        if not frappe.db.exists("Item", item):
            frappe.get_doc(
                {
                    "doctype": "Item",
                    "item_code": item,
                    "item_name": item,
                    "item_group": "All Item Groups",
                    "is_stock_item": 0,
                }
            ).insert(ignore_permissions=True)
        return group, territory, item

    def _make_invoice(self, tag="", rate=25):
        frappe.set_user("Administrator")  # fixtures as the test user; _deliver switches to Guest
        from verenigingen.tests.setup import ensure_test_fiscal_year_for_all_companies

        ensure_test_fiscal_year_for_all_companies()
        self.ensure_mode_of_payment("iDEAL")
        frappe.db.set_single_value(SETTINGS, "ing_checkout_bank_account", BANK_ACCOUNT)
        group, territory, item = self._ensure_masters_4712()
        customer = frappe.get_doc(
            {
                "doctype": "Customer",
                "customer_name": f"ING4712{tag} {self.suffix}",
                "customer_type": "Individual",
                "customer_group": group,
                "territory": territory,
            }
        ).insert(ignore_permissions=True)
        self.track_doc("Customer", customer.name)
        invoice = frappe.get_doc(
            {
                "doctype": "Sales Invoice",
                "company": COMPANY,
                "customer": customer.name,
                "currency": "INR",
                "debit_to": "Debtors - _TC",
                "items": [{"item_code": item, "qty": 1, "rate": rate, "income_account": "Sales - _TC"}],
            }
        ).insert(ignore_permissions=True)
        if invoice.get("taxes") or invoice.get("taxes_and_charges"):
            invoice.set("taxes", [])
            invoice.taxes_and_charges = ""
            invoice.save(ignore_permissions=True)
        invoice.submit()
        self.track_doc("Sales Invoice", invoice.name)
        return invoice

    # -- driving the real handlers ------------------------------------------------------------

    def _deliver(self, handler, payload, signature_ok=True):
        body = json.dumps(payload).encode()
        frappe.local.response = frappe._dict({})
        frappe.local.form_dict = frappe._dict({})
        frappe.local.request = SimpleNamespace(
            method="POST",
            path="/api/method/ing_checkout_webhook",
            get_data=lambda: body,
            data=body,
            headers=SimpleNamespace(get=lambda key, default=None: default),
        )
        limiter = MagicMock()
        limiter.check_rate_limit.return_value = (True, None)
        verifier = (
            patch(f"{MODULE}.verify_ing_checkout_webhook", return_value=True)
            if signature_ok
            else patch(f"{MODULE}.verify_ing_checkout_webhook", side_effect=wh.INGCheckoutWebhookError("bad"))
        )
        frappe.set_user("Guest")
        with patch(f"{MODULE}.get_webhook_rate_limiter", return_value=limiter), verifier:
            handler()
        return frappe.local.response.get("http_status_code") or 200

    def _mandate_payload(self, mandate, status="active"):
        return {"id": mandate.mandate_id, "object": {"id": mandate.mandate_id, "status": status}}

    def _payment_payload(self, invoice, order_id):
        return {
            "id": order_id,
            "object": {
                "id": order_id,
                "reference": f"SINV-{invoice.name}",
                "status": {"code": 100, "action": "PAID"},
                "amount": {"value": int(round(flt(invoice.outstanding_amount) * 100)), "currency": "EUR"},
            },
        }

    def _log_rows(self, webhook_type, webhook_id):
        return frappe.get_all(
            "Webhook Processing Log",
            filters={"webhook_type": webhook_type, "webhook_id": webhook_id},
            fields=["name", "status"],
        )

    def _payment_entries(self, order_id):
        return frappe.get_all(
            "Payment Entry", filters={"reference_no": order_id, "docstatus": 1}, pluck="name"
        )

    # -- the three handlers do their job -------------------------------------------------------

    def test_a_mandate_webhook_updates_the_mandate(self):
        mandate = self._make_mandate()
        status = self._deliver(wh.handle_mandate, self._mandate_payload(mandate))
        self.assertEqual(status, 200)
        self.assertEqual(frappe.db.get_value("ING Checkout Mandate", mandate.name, "status"), "Active")
        self.assertEqual(frappe.session.user, "Guest", "the caller's own user is back")

    def test_a_paid_order_ends_paid_with_one_submitted_payment_entry_even_when_delivered_twice(self):
        invoice = self._make_invoice()
        order_id = f"EX-4712-{self.suffix}"
        payload = self._payment_payload(invoice, order_id)
        self.assertGreater(flt(invoice.outstanding_amount), 0, "premise: the invoice is open")

        with patch(ALERT) as alert:
            self.assertEqual(self._deliver(wh.handle_payment, payload), 200)
            self.assertEqual(self._deliver(wh.handle_payment, payload), 200)
        alert.assert_not_called()
        self.assertEqual(frappe.session.user, "Guest")

        entries = self._payment_entries(order_id)
        self.assertEqual(len(entries), 1, "booked once for two deliveries")
        txn = frappe.get_doc("ING Checkout Transaction", {"transaction_id": order_id})
        self.assertEqual(txn.status, "Paid")
        self.assertEqual(txn.payment_entry, entries[0])
        self.assertEqual(flt(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount")), 0.0)
        rows = self._log_rows("ing_checkout_payment", order_id)
        self.assertEqual([r.status for r in rows], ["success"])
        self.track_doc("Payment Entry", entries[0])
        self.track_doc("ING Checkout Transaction", txn.name)

    def test_a_direct_debit_webhook_runs_as_the_webhook_user(self):
        debit_id = f"DD-4712-{self.suffix}"
        txn = frappe.get_doc(
            {
                "doctype": "ING Checkout Transaction",
                "transaction_id": debit_id,
                "status": "Pending",
                "amount": 10.0,
                "currency": "EUR",
            }
        ).insert(ignore_permissions=True)
        self.track_doc("ING Checkout Transaction", txn.name)
        frappe.db.set_value("ING Checkout Transaction", txn.name, "modified_by", "Administrator")

        status = self._deliver(wh.handle_direct_debit, {"id": debit_id, "object": {"status": {"code": 95}}})

        self.assertEqual(status, 200)
        self.assertEqual(frappe.db.get_value("ING Checkout Transaction", txn.name, "modified_by"), self.webhook_user)
        self.assertEqual(frappe.session.user, "Guest")

    # -- the failure log ----------------------------------------------------------------------

    def test_a_failed_payment_entry_is_not_logged_as_success_and_a_redelivery_books_it(self):
        invoice = self._make_invoice()
        order_id = f"EX-4712F-{self.suffix}"
        payload = self._payment_payload(invoice, order_id)

        with patch(PE_SERVICE, side_effect=frappe.ValidationError("injected")), patch(
            "verenigingen.verenigingen_payments.ing_checkout.services.transaction_service."
            "TransactionService.send_payment_entry_failure_alert"
        ):
            self.assertEqual(self._deliver(wh.handle_payment, payload), 200)

        self.assertEqual(
            frappe.db.get_value("ING Checkout Transaction", {"transaction_id": order_id}, "status"),
            "Paid - Payment Entry Failed",
        )
        self.assertEqual([r.status for r in self._log_rows("ing_checkout_payment", order_id)], ["error"])

        # the same delivery again, now that the Payment Entry can be made: processed, not "duplicate"
        self.assertEqual(self._deliver(wh.handle_payment, payload), 200)
        entries = self._payment_entries(order_id)
        self.assertEqual(len(entries), 1)
        self.assertEqual([r.status for r in self._log_rows("ing_checkout_payment", order_id)], ["success"])
        self.track_doc("Payment Entry", entries[0])
        self.track_doc("ING Checkout Transaction", frappe.db.get_value(
            "ING Checkout Transaction", {"transaction_id": order_id}, "name"))

    # -- all three handlers, same contract ----------------------------------------------------

    def _each_handler(self):
        """(label, handler, payload) for the three handlers; a pending order, so nothing is booked."""
        mandate = self._make_mandate()
        order = f"EX-4712P-{self.suffix}"
        return [
            ("mandate", wh.handle_mandate, self._mandate_payload(mandate)),
            (
                "payment",
                wh.handle_payment,
                {
                    "id": order,
                    "object": {
                        "reference": "X",
                        "status": {"code": 20},
                        "amount": {"value": 100, "currency": "EUR"},
                    },
                },
            ),
            ("direct debit", wh.handle_direct_debit, {"id": f"DD-4712S-{self.suffix}", "object": {"status": {"code": 20}}}),
        ]

    def test_an_unsigned_delivery_never_runs_as_the_webhook_user_on_any_handler(self):
        for label, handler, payload in self._each_handler():
            with self.subTest(handler=label):
                with patch(f"{MODULE}.authenticate_webhook", wraps=wh.authenticate_webhook) as switch:
                    status = self._deliver(handler, payload, signature_ok=False)
                self.assertEqual(status, 401)
                switch.assert_not_called()
                self.assertEqual(frappe.session.user, "Guest")

                # control: the same delivery with a good signature does switch, and ends as the caller
                with patch(f"{MODULE}.authenticate_webhook", wraps=wh.authenticate_webhook) as switch:
                    self._deliver(handler, payload)
                switch.assert_called_once()
                self.assertEqual(frappe.session.user, "Guest")

    def test_an_unsigned_mandate_delivery_leaves_the_mandate_alone(self):
        mandate = self._make_mandate()
        self._deliver(wh.handle_mandate, self._mandate_payload(mandate), signature_ok=False)
        self.assertEqual(frappe.db.get_value("ING Checkout Mandate", mandate.name, "status"), "Pending")

    def test_the_callers_user_is_restored_when_any_handler_raises(self):
        """The log writer failing escapes both handler branches: the exception leaves the handler."""
        for label, handler, payload in self._each_handler():
            with self.subTest(handler=label):
                seen = []

                def failing_log(**kwargs):
                    seen.append(frappe.session.user)
                    raise RuntimeError("log store down")

                with patch(f"{MODULE}.log_webhook", side_effect=failing_log), self.assertRaises(RuntimeError):
                    self._deliver(handler, payload)
                self.assertEqual(seen[0], self.webhook_user, "premise: the failure happened as the webhook user")
                self.assertEqual(frappe.session.user, "Guest")

    # -- a paid order the Payment Entry service refuses without raising ------------------------

    def _settle_elsewhere(self, invoice):
        """Pay the invoice in full with a Payment Entry that is not ING's (a manual booking)."""
        from decimal import Decimal

        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        entry = payment_entry_service.create_payment_entry_from_invoice(
            invoice_name=invoice.name,
            amount=Decimal(str(invoice.outstanding_amount)),
            posting_date=frappe.utils.getdate(frappe.utils.today()),
            reference_no=f"MANUAL-{self.suffix}",
            reference_date=frappe.utils.getdate(frappe.utils.today()),
            mode_of_payment="iDEAL",
            bank_account=BANK_ACCOUNT,
            remarks="settled elsewhere",
        )
        self.track_doc("Payment Entry", entry.name)
        return entry

    def test_a_paid_order_for_a_settled_invoice_is_a_failed_payment_entry_with_an_alert(self):
        invoice = self._make_invoice()
        payload = self._payment_payload(invoice, f"EX-4712S-{self.suffix}")
        self._settle_elsewhere(invoice)

        with patch(ALERT) as alert:
            self.assertEqual(self._deliver(wh.handle_payment, payload), 200)

        alert.assert_called_once()
        order_id = payload["id"]
        txn_name = frappe.db.get_value("ING Checkout Transaction", {"transaction_id": order_id}, "name")
        self.track_doc("ING Checkout Transaction", txn_name)
        self.assertEqual(frappe.db.get_value("ING Checkout Transaction", txn_name, "status"), "Paid - Payment Entry Failed")
        self.assertEqual([r.status for r in self._log_rows("ing_checkout_payment", order_id)], ["error"])
        self.assertEqual(self._payment_entries(order_id), [])

    def test_a_paid_direct_debit_for_a_settled_invoice_is_logged_as_an_error_with_an_alert(self):
        invoice = self._make_invoice()
        debit_id = f"DD-4712S-{self.suffix}"
        txn = frappe.get_doc(
            {
                "doctype": "ING Checkout Transaction",
                "transaction_id": debit_id,
                "status": "Pending",
                "amount": flt(invoice.outstanding_amount),
                "currency": "EUR",
                "reference_doctype": "Sales Invoice",
                "reference_name": invoice.name,
            }
        ).insert(ignore_permissions=True)
        self.track_doc("ING Checkout Transaction", txn.name)
        self._settle_elsewhere(invoice)

        with patch(ALERT) as alert:
            status = self._deliver(
                wh.handle_direct_debit, {"id": debit_id, "object": {"status": {"code": 100}}}
            )

        self.assertEqual(status, 200)
        alert.assert_called_once()
        self.assertEqual(frappe.db.get_value("ING Checkout Transaction", txn.name, "status"), "Paid - Payment Entry Failed")
        self.assertEqual([r.status for r in self._log_rows("ing_checkout_direct_debit", debit_id)], ["error"])

    def test_a_redelivery_while_the_transactions_own_entry_is_stored_gives_no_alert(self):
        invoice = self._make_invoice()
        order_id = f"EX-4712R-{self.suffix}"
        payload = self._payment_payload(invoice, order_id)
        self._deliver(wh.handle_payment, payload)
        booked = self._payment_entries(order_id)
        self.assertEqual(len(booked), 1, "premise: the first delivery booked it")
        txn_name = frappe.db.get_value("ING Checkout Transaction", {"transaction_id": order_id}, "name")
        self.track_doc("ING Checkout Transaction", txn_name)
        self.track_doc("Payment Entry", booked[0])
        # DB shortcut standing in for an earlier status: the link to the entry stays
        frappe.db.set_value("ING Checkout Transaction", txn_name, "status", "Pending")
        # a log row the retry does not match: the delivery is processed, not short-circuited
        with patch(ALERT) as alert:
            self._deliver(wh.handle_payment, {**payload, "retry": 1})

        alert.assert_not_called()
        txn = frappe.db.get_value("ING Checkout Transaction", txn_name, ["status", "payment_entry"], as_dict=True)
        self.assertEqual((txn.status, txn.payment_entry), ("Paid", booked[0]))
        self.assertEqual(self._payment_entries(order_id), booked, "still one entry")

    def test_an_entry_of_another_customer_with_the_orders_reference_is_not_adopted(self):
        invoice = self._make_invoice(tag="B", rate=25)
        other = self._make_invoice(tag="A", rate=10)
        order_id = f"EX-4712X-{self.suffix}"
        payload = self._payment_payload(invoice, order_id)
        self._settle_elsewhere(invoice)
        from decimal import Decimal

        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        stray = payment_entry_service.create_payment_entry_from_invoice(
            invoice_name=other.name,
            amount=Decimal("10"),
            posting_date=frappe.utils.getdate(frappe.utils.today()),
            reference_no=order_id,
            reference_date=frappe.utils.getdate(frappe.utils.today()),
            mode_of_payment="iDEAL",
            bank_account=BANK_ACCOUNT,
            remarks="another customer's payment",
        )
        self.track_doc("Payment Entry", stray.name)

        with patch(ALERT) as alert:
            self.assertEqual(self._deliver(wh.handle_payment, payload), 200)

        txn_name = frappe.db.get_value("ING Checkout Transaction", {"transaction_id": order_id}, "name")
        self.track_doc("ING Checkout Transaction", txn_name)
        txn = frappe.db.get_value("ING Checkout Transaction", txn_name, ["status", "payment_entry"], as_dict=True)
        self.assertEqual(txn.status, "Paid - Payment Entry Failed")
        self.assertFalse(txn.payment_entry, "the stray entry is not linked")
        alert.assert_called_once()
        self.assertIn(stray.name, alert.call_args.kwargs["error_message"], "staff are told which entry to check")
        self.assertEqual([r.status for r in self._log_rows("ing_checkout_payment", order_id)], ["error"])

    def test_a_draft_entry_with_the_orders_reference_is_named_as_a_draft(self):
        invoice = self._make_invoice(tag="B", rate=25)
        other = self._make_invoice(tag="A", rate=10)
        order_id = f"EX-4712D-{self.suffix}"
        payload = self._payment_payload(invoice, order_id)
        self._settle_elsewhere(invoice)
        from decimal import Decimal

        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        stray = payment_entry_service.create_payment_entry_from_invoice(
            invoice_name=other.name,
            amount=Decimal("10"),
            posting_date=frappe.utils.getdate(frappe.utils.today()),
            reference_no=order_id,
            reference_date=frappe.utils.getdate(frappe.utils.today()),
            mode_of_payment="iDEAL",
            bank_account=BANK_ACCOUNT,
            remarks="a draft entry",
        )
        self.track_doc("Payment Entry", stray.name)
        # DB shortcut standing in for an entry staff left as a draft
        frappe.db.set_value("Payment Entry", stray.name, "docstatus", 0)

        with patch(ALERT) as alert:
            self._deliver(wh.handle_payment, payload)

        txn_name = frappe.db.get_value("ING Checkout Transaction", {"transaction_id": order_id}, "name")
        self.track_doc("ING Checkout Transaction", txn_name)
        message = alert.call_args.kwargs["error_message"]
        self.assertIn(stray.name, message)
        self.assertIn("draft", message)

    def test_an_entry_cancelled_on_purpose_is_booked_again_only_by_a_new_paid_status_change(self):
        invoice = self._make_invoice()
        order_id = f"EX-4712C-{self.suffix}"
        payload = self._payment_payload(invoice, order_id)
        self._deliver(wh.handle_payment, payload)
        first = self._payment_entries(order_id)
        self.assertEqual(len(first), 1, "premise: booked")
        txn_name = frappe.db.get_value("ING Checkout Transaction", {"transaction_id": order_id}, "name")
        self.track_doc("ING Checkout Transaction", txn_name)
        self.track_doc("Payment Entry", first[0])
        frappe.set_user(self.webhook_user)
        frappe.get_doc("Payment Entry", first[0]).cancel()

        self._deliver(wh.handle_payment, {**payload, "retry": 1})
        self.assertEqual(self._payment_entries(order_id), [], "a redelivery with the status still Paid books nothing")

        # DB shortcut standing in for a status change away from Paid and back
        frappe.db.set_value("ING Checkout Transaction", txn_name, "status", "Pending")
        self._deliver(wh.handle_payment, {**payload, "retry": 2})
        again = self._payment_entries(order_id)
        self.assertEqual(len(again), 1)
        self.assertNotEqual(again[0], first[0])
        self.track_doc("Payment Entry", again[0])

    def test_an_order_that_cannot_be_booked_alerts_once_and_a_later_booking_clears_it(self):
        invoice = self._make_invoice()
        order_id = f"EX-4712O-{self.suffix}"
        payload = self._payment_payload(invoice, order_id)
        manual = self._settle_elsewhere(invoice)

        with patch(ALERT) as alert:
            self._deliver(wh.handle_payment, payload)
            self._deliver(wh.handle_payment, {**payload, "retry": 1})
            self._deliver(wh.handle_payment, {**payload, "retry": 2})

        alert.assert_called_once()
        txn_name = frappe.db.get_value("ING Checkout Transaction", {"transaction_id": order_id}, "name")
        self.track_doc("ING Checkout Transaction", txn_name)
        self.assertEqual(frappe.db.get_value("ING Checkout Transaction", txn_name, "status"), "Paid - Payment Entry Failed")
        comments = frappe.get_all(
            "Comment",
            filters={"reference_doctype": "ING Checkout Transaction", "reference_name": txn_name, "comment_type": "Comment"},
            pluck="name",
        )
        self.assertEqual(len(comments), 1)
        logged = frappe.get_all(
            "Error Log",
            filters={"method": "ING Checkout: Payment Entry creation failed", "error": ["like", f"%{txn_name}%"]},
            pluck="name",
        )
        self.assertEqual(len(logged), 1)

        # the invoice is open again (the manual booking is cancelled): the next delivery books it
        frappe.set_user(self.webhook_user)  # the service user may cancel the entries it books
        manual.cancel()
        with patch(ALERT) as alert:
            self._deliver(wh.handle_payment, {**payload, "retry": 3})
        alert.assert_not_called()
        txn = frappe.db.get_value("ING Checkout Transaction", txn_name, ["status", "payment_entry"], as_dict=True)
        self.assertEqual(txn.status, "Paid")
        self.assertEqual(self._payment_entries(order_id), [txn.payment_entry])
        self.track_doc("Payment Entry", txn.payment_entry)

    # -- no usable webhook user: refuse, retryable, never Administrator -----------------------

    def _assert_refused_without_a_user(self, handler, payload, webhook_type, webhook_id):
        users = []
        real_set_user = frappe.set_user

        def record(user, *args, **kwargs):
            users.append(user)
            return real_set_user(user, *args, **kwargs)

        with patch("frappe.set_user", side_effect=record):
            status = self._deliver(handler, payload)
        self.assertEqual(status, 500, "a non-2xx answer makes the bank redeliver")
        self.assertNotIn("Administrator", users)
        self.assertEqual(self._log_rows(webhook_type, webhook_id), [], "no log row: the retry must run")
        self.assertEqual(frappe.session.user, "Guest")

    def test_without_a_webhook_user_every_handler_refuses_with_500_and_writes_nothing(self):
        mandate = self._make_mandate()
        frappe.db.set_single_value(SETTINGS, "webhook_user", "")
        self._assert_refused_without_a_user(
            wh.handle_mandate, self._mandate_payload(mandate), "ing_checkout_mandate", mandate.mandate_id
        )
        self.assertEqual(frappe.db.get_value("ING Checkout Mandate", mandate.name, "status"), "Pending")
        self._assert_refused_without_a_user(
            wh.handle_direct_debit,
            {"id": f"DD-4712N-{self.suffix}", "object": {"status": "completed"}},
            "ing_checkout_direct_debit",
            f"DD-4712N-{self.suffix}",
        )
        order_id = f"EX-4712N-{self.suffix}"
        self._assert_refused_without_a_user(
            wh.handle_payment,
            {"id": order_id, "object": {"reference": "X", "status": {"code": 100}, "amount": {"value": 100, "currency": "EUR"}}},
            "ing_checkout_payment",
            order_id,
        )
        self.assertFalse(frappe.db.exists("ING Checkout Transaction", {"transaction_id": order_id}))

    def test_a_disabled_webhook_user_is_refused_the_same_way(self):
        mandate = self._make_mandate()
        frappe.db.set_value("User", self.webhook_user, "enabled", 0)
        self._assert_refused_without_a_user(
            wh.handle_mandate, self._mandate_payload(mandate), "ing_checkout_mandate", mandate.mandate_id
        )
        self.assertEqual(frappe.db.get_value("ING Checkout Mandate", mandate.name, "status"), "Pending")
