"""The button "Process" for one Mollie payment books it completely or not at all (#4944).

After an ordinary error halfway a bank transaction stayed behind without its other half, and a draft of a
webshop order was reported as a success. Only the Mollie transport is a stand-in; the errors are raised in
the database driver, and the other process has its own connection.
"""

import threading
from types import SimpleNamespace

import frappe

from verenigingen.tests.payment import test_mollie_bulk_processing_4935 as _bulk
from verenigingen.verenigingen_payments.mollie.services.webhook_wrapper_service_unified import (
    UnifiedWebhookWrapperService,
)

page = _bulk.page


class _Single4944Mixin:
    """The tests for every kind of payment. ``payments_4944`` has one of each kind, by name."""

    def _process_4944(self, payment, *faults, before=None):
        hooks = {payment.id: before} if before else None
        return self._call_page_4935(
            lambda: page.process_payment(payment.id), [payment], *faults, before=hooks
        )

    def _shown_4944(self, answer):
        """The error that the page shows; without one it shows "Unknown error"."""
        return answer.get("error") or answer.get("data", {}).get("error")

    def _stored_4944(self, payment):
        """The docstatus of what is stored: bank transactions, journal entries and payment entries."""
        return (
            self._bank_rows_4935(payment),
            frappe.get_all("Journal Entry", {"cheque_no": payment.id}, pluck="docstatus"),
            frappe.get_all("Payment Entry", {"reference_no": payment.id}, pluck="docstatus"),
        )

    def _booked_4944(self, kind):
        return ([1], [1] if kind == "donation" else [], [])

    def _halfway_4944(self, kind, payment, fault):
        """The booking is half done: its bank transaction is inserted."""
        if kind == "donation":
            return {**fault, "match": "INSERT INTO `tabJournal Entry`"}
        return {**fault, "predicate": _bulk._writes_4935("UPDATE", "Bank Transaction", payment.id)}

    def _elsewhere_4944(self, call):
        """Run this in another process: its own connection, committed at the end."""
        site, sites_path, answers = frappe.local.site, frappe.local.sites_path, []

        def _create_booking():
            try:
                frappe.init(site=site, sites_path=sites_path)
                frappe.connect()
                frappe.set_user("Administrator")
                frappe.local.response = frappe._dict()
                answers.append(call())
                frappe.db.commit()
            except Exception as error:  # the caller asserts on the answer
                answers.append({"raised": repr(error)})
            finally:
                frappe.destroy()

        other = threading.Thread(target=_create_booking)
        other.start()
        other.join(60)
        return answers[0] if answers else {"raised": "no answer in time"}

    def _assert_booked_once_4944(self, other_call, is_booked):
        """The other process books the payment after this one has looked, and before it writes."""
        for kind, payment in self.payments_4944.items():
            with self.subTest(kind):
                answers = []

                def meanwhile(payment=payment, answers=answers):
                    self.assertEqual(self._stored_4944(payment), ([], [], []), "control")
                    answers.append(self._elsewhere_4944(lambda: other_call(payment)))

                mine = self._process_4944(payment, before=meanwhile)
                self.assertTrue(is_booked(answers[0]), f"control: {answers}")
                self.assertEqual(self._stored_4944(payment), self._booked_4944(kind), mine)
                self.assertFalse(mine["success"], mine)
                for row in frappe.get_all("Bank Transaction", {"reference_number": payment.id}, pluck="name"):
                    self.track_test_record("Bank Transaction", row)

    def test_a_payment_is_booked_and_the_second_time_nothing_is_added(self):
        for kind, payment in self.payments_4944.items():
            with self.subTest(kind):
                answer = self._process_4944(payment)
                self.assertTrue(answer["success"], answer)
                self.assertEqual(answer["data"]["status"], "success")
                self.assertEqual(answer["data"]["payment_id"], payment.id)
                self.assertEqual(self._stored_4944(payment), self._booked_4944(kind))

                again = self._process_4944(payment)
                # Donations and webshop orders answer success the second time too
                expected = "already_processed" if kind == "dues" else "success"
                self.assertEqual(again["data"]["status"], expected, again)
                self.assertEqual(again["success"], expected == "success", again)
                self.assertFalse(self._shown_4944(again), again)
                self.assertEqual(self._stored_4944(payment), self._booked_4944(kind))

    def test_an_error_halfway_leaves_no_half_booking(self):
        for kind, payment in self.payments_4944.items():
            with self.subTest(kind):
                answer = self._process_4944(
                    payment, self._halfway_4944(kind, payment, _bulk.ORDINARY_4935)
                )
                self.assertFalse(answer["success"], answer)
                # The code for webshop orders keeps the draft; it must not read as booked
                self.assertEqual(self._stored_4944(payment), ([0] if kind == "order" else [], [], []))
                self.assertTrue(self._shown_4944(answer), answer)

    def test_a_deadlock_halfway_leaves_nothing_and_is_an_error(self):
        for kind, payment in self.payments_4944.items():
            with self.subTest(kind):
                answer = self._process_4944(
                    payment, self._halfway_4944(kind, payment, _bulk.DEADLOCK_4935)
                )
                self.assertFalse(answer["success"], answer)
                self.assertEqual(self._stored_4944(payment), ([], [], []))
                self.assertTrue(self._shown_4944(answer), answer)

    def test_a_double_click_books_once(self):
        self._assert_booked_once_4944(lambda p: page.process_payment(p.id), lambda a: a.get("success"))

    def test_the_webhook_at_the_same_moment_books_once(self):
        self._assert_booked_once_4944(
            lambda p: UnifiedWebhookWrapperService().process_payment_webhook(p.id, {"id": p.id}),
            lambda a: a.get("status") in ("success", "processed"),
        )


class TestSingleProcess4944(_Single4944Mixin, _bulk.TestBulkProcessing4935):
    # Only the fixture is shared: the tests of the parent run in their own module
    for _name in [n for n in dir(_bulk.TestBulkProcessing4935) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        self.payments_4944 = {"dues": self.dues[0], "order": self.orders[0]}

    def test_mollie_that_does_not_answer_is_the_error_on_the_page(self):
        def refuse():
            raise RuntimeError("Mollie does not answer")

        answer = self._process_4944(self.dues[0], before=refuse)
        self.assertFalse(answer["success"], answer)
        self.assertIn("Mollie does not answer", self._shown_4944(answer))

    def test_the_message_of_an_error_does_not_replace_the_dialog_of_the_page(self):
        """Frappe closes that dialog when the answer has messages (#4935)."""
        self._create_open_invoice_4935()
        payment = self.dues[0]
        for name, fault in (("ordinary", _bulk.ORDINARY_4935), ("deadlock", _bulk.DEADLOCK_4935)):
            with self.subTest(name):
                frappe.clear_messages()
                frappe.msgprint("from before")
                selected = _bulk._writes_4935("INSERT INTO", "Payment Entry", payment.id)
                answer = self._process_4944(payment, {**fault, "predicate": selected})
                self.assertFalse(answer["success"], answer)
                self.assertIn("creating payment entry", self._shown_4944(answer))
                self.assertEqual(self._server_messages_4935(answer), ["from before"])

    def test_without_a_mollie_account_the_answer_has_the_usual_form(self):
        frappe.clear_messages()
        _bulk.pin_mollie_clearing_account(self, "")
        answer = self._process_4944(self.orders[0])
        self.assertFalse(answer["success"], answer)
        self.assertTrue(self._shown_4944(answer), answer)
        self.assertEqual(self._server_messages_4935(answer), [])

    def test_a_link_or_a_visitor_cannot_book(self):
        allowed = frappe.allowed_http_methods_for_whitelisted_func[page.process_payment]
        self.assertEqual(allowed, ["POST"])
        self.addCleanup(frappe.set_user, "Administrator")
        frappe.set_user("Guest")
        with self.assertRaises(frappe.PermissionError):
            page.process_payment(self.dues[0].id)
        frappe.set_user("Administrator")
        self.assertEqual(self._stored_4944(self.dues[0]), ([], [], []))


class TestSingleDonation4944(_Single4944Mixin, _bulk.TestBulkDonation4935):
    for _name in [n for n in dir(_bulk.TestBulkDonation4935) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        self.payments_4944 = {"donation": self.fake_payment}

    def test_mollie_that_is_down_is_an_error_that_the_page_can_show(self):
        """The donation path sets HTTP 503 for Mollie's webhook; the page would then get no answer."""

        def down():
            raise RuntimeError("Mollie is down")

        self.fake_payment.refunds = SimpleNamespace(list=down)
        answer = self._process_4944(self.fake_payment)
        self.assertFalse(answer["success"], answer)
        self.assertIsNone(frappe.local.response.get("http_status_code"))
        self.assertTrue(self._shown_4944(answer), answer)
