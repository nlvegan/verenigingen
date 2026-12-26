"""
#1090 (invoice half): get_invoice_mandate_info / validate_invoice_mandate.

Before: any caller past the security-tier decorator got the full IBAN of ANY invoice's
member, and validate_invoice_mandate returned the IBAN of whatever `member` the caller
named (the invoice argument was ignored). Ruling 2026-12-04: gate on Direct Debit Batch READ,
derive the member from the invoice, refuse an invoice that is not open for batching (or a
row of the named batch), return the full IBAN to callers who pass (the form writes it into the
rows the SEPA XML is built from).

Every call goes through frappe.handler.execute_cmd (the real dispatch) as a user holding a real
role profile. The outsider (Chapter Board Member) clears the HIGH tier but has no Direct Debit
Batch DocPerm; the reader (Staff) has one.

Run:
  cd ~/frappe-bench && PYTHONPATH=<worktree> bench --site test_site_1 run-tests \
    --app verenigingen --module verenigingen.tests.payment.test_sepa_batch_ui_invoice_mandate_1090
"""

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
from verenigingen.tests.payment.test_sepa_batch_ui import SepaBatchUITestBase
from verenigingen.tests.security.test_authorization_coverage import AuthorizationTestBase
from verenigingen.tests.utils.query_counter import count_queries
from verenigingen.utils.security.permission_existence_guard import permission_allowed_without_oracle
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_RETURNED_CODE

API = "verenigingen.verenigingen_payments.api.sepa_batch_ui"
INFO = f"{API}.get_invoice_mandate_info"
VALIDATE = f"{API}.validate_invoice_mandate"


class TestInvoiceMandateEndpoints1090(AuthorizationTestBase):
    _chain_1090 = SepaBatchUITestBase._build_member_with_invoice

    def setUp(self):
        super().setUp()
        self.chain = self._chain_1090(first_name="Inv1090")
        self.victim = self._chain_1090(first_name="Vic1090")
        self.invoice = self.chain["invoice"].name
        self.own_iban = frappe.db.get_value("SEPA Mandate", self.chain["mandate"].name, "iban")
        # control for the member-honoured mutant: the two IBANs must differ (the factory
        # can hand both the same one, so pin the victim's to a different valid IBAN)
        frappe.db.set_value("SEPA Mandate", self.victim["mandate"].name, "iban", "NL91ABNA0417164300")
        self.victim_iban = "NL91ABNA0417164300"
        self.assertNotEqual(self.own_iban, self.victim_iban)
        self.batch = SEPATestDataFactory(seed=109002, use_faker=True).create_test_direct_debit_batch(
            invoice_count=2
        )
        self.batched_invoice = self.batch.invoices[0].invoice
        self.outsider = self._make_user_with_role_profile(
            "Verenigingen Chapter Board Member", "mi1090out"
        ).name
        self.reader = self._make_user_with_role_profile("Verenigingen Staff", "mi1090rd").name
        with self.as_user(self.outsider):
            self.assertFalse(frappe.has_permission("Direct Debit Batch", "read"))
        with self.as_user(self.reader):
            self.assertTrue(frappe.has_permission("Direct Debit Batch", "read"))
        self.unknown_invoice = f"SINV-1090-NOPE-{frappe.generate_hash()[:8]}"

    def _dispatch_mi1090(self, user, cmd, **args):
        errors_before = frappe.db.count("Error Log")
        queries = []
        env = EnvironBuilder(
            path=f"/api/method/{cmd}",
            query_string=args,
            # POST: secured endpoints are registered POST-only on develop (93b94f117), and the form's
            # frappe.call is a POST; a GET dispatch is refused before the endpoint runs.
            method="POST",
            environ_overrides={"REMOTE_ADDR": "10.90.0.1"},
        ).get_environ()
        original_request = getattr(frappe.local, "request", None)
        with self.as_user(user):
            frappe.local.request = Request(env)  # Mock justified: request-context setup for in-process dispatch; the endpoint under test is real
            frappe.local.message_log = []  # Mock justified: request-context setup for in-process dispatch; the endpoint under test is real
            frappe.local.response = frappe._dict()  # Mock justified: request-context setup for in-process dispatch; the endpoint under test is real
            frappe.local.form_dict = frappe._dict(cmd=cmd, **args)  # Mock justified: request-context setup for in-process dispatch; the endpoint under test is real
            exc = value = None
            with count_queries() as counter:
                try:
                    value = frappe.handler.execute_cmd(cmd)
                except Exception as e:  # noqa: BLE001 - the exception IS the observation
                    exc = e
            queries = len(counter.queries)
            channels = {
                "exc_type": type(exc).__name__ if exc else None,
                "http_status": getattr(exc, "http_status_code", None) if exc else None,
                "message": str(exc) if exc else None,
                "message_log": [
                    m.get("message") if isinstance(m, dict) else m
                    for m in list(getattr(frappe.local, "message_log", []) or [])
                ],
                "error_log_delta": frappe.db.count("Error Log") - errors_before,
                "shape": ("dict", tuple(sorted(value))) if isinstance(value, dict) else (type(value).__name__,),
                "queries": queries,
                "value": value,
            }
            frappe.local.message_log = []  # Mock justified: request-context setup for in-process dispatch; the endpoint under test is real
        frappe.local.request = original_request  # Mock justified: request-context setup for in-process dispatch; the endpoint under test is real
        return channels

    def _assert_refused_mi1090(self, got):
        self.assertEqual(got["exc_type"], "PermissionError", got)
        self.assertNotIn("iban", str(got["value"]).lower())

    def _member_only_invoice_1090(self):
        """Probe shortcut: db.set_value drops the dues-schedule link on a real open invoice.

        The picker (`load_unpaid_invoices`) deliberately offers such an invoice (real
        "Membership Fee" invoice on veg11 missing only its schedule link), so it is a
        state production can have; the link is removed directly rather than by a flow.
        """
        frappe.db.set_value("Sales Invoice", self.invoice, "membership_dues_schedule_display", None)
        self.assertTrue(frappe.db.get_value("Sales Invoice", self.invoice, "member"))
        return self.invoice

    def _donation_like_invoice_1090(self):
        """Probe shortcut (see above): an open invoice with neither member nor schedule."""
        frappe.db.set_value(
            "Sales Invoice",
            self.victim["invoice"].name,
            {"membership_dues_schedule_display": None, "member": None},
        )
        return self.victim["invoice"].name

    def test_member_only_invoice_validates_the_invoices_member(self):
        invoice = self._member_only_invoice_1090()
        got = self._dispatch_mi1090(
            self.reader, VALIDATE, invoice=invoice, member=self.victim["member"].name
        )
        self.assertIsNone(got["exc_type"], got)
        self.assertEqual(got["value"]["iban"], self.own_iban)

    def test_invoice_with_neither_member_nor_schedule_is_refused_like_unknown(self):
        donation = self._donation_like_invoice_1090()
        for user in (self.reader, self.outsider):
            for cmd in (INFO, VALIDATE):
                self._dispatch_mi1090(user, cmd, invoice=donation)  # warm-up
                got = self._dispatch_mi1090(user, cmd, invoice=donation)
                unknown = self._dispatch_mi1090(user, cmd, invoice=self.unknown_invoice)
                self._assert_refused_mi1090(got)
                for channel in (
                    "exc_type", "http_status", "message", "message_log", "shape", "queries", "error_log_delta"
                ):
                    self.assertEqual(got[channel], unknown[channel], f"{user} {cmd}: {channel}")

    def test_success_path_query_ceiling(self):
        # Measured 4 and 4 on test_site_1 (frappe.db.sql round trips of the bare function, after a warm-up
        # call, as a Staff reader); ceiling = measured + margin of 3. develop was 1-2 (no gate); 0c77a5abd was 7-9.
        for fn, kwargs, ceiling in (
            (frappe.get_attr(INFO), {"invoice": self.invoice}, 7),
            (frappe.get_attr(VALIDATE), {"invoice": self.invoice}, 7),
        ):
            bare = fn
            while hasattr(bare, "__wrapped__"):
                bare = bare.__wrapped__
            with self.as_user(self.reader):
                bare(**kwargs)  # warm-up
                with count_queries() as counter:
                    self.assertTrue(bare(**kwargs)["valid"])
            # control: a counter that sees nothing would pass the ceiling vacuously
            self.assertGreater(len(counter.queries), 0, fn.__name__)
            self.assertLessEqual(len(counter.queries), ceiling, fn.__name__)

    def test_named_batch_goes_through_the_per_document_check(self):
        from unittest import mock

        seen = []
        real = permission_allowed_without_oracle

        def spy(doctype, ptype, name):
            seen.append((doctype, ptype, name))
            return real(doctype, ptype, name)

        # Mock justified: spy that delegates to the real permission check; asserts only the arguments
        with mock.patch(f"{API}.permission_allowed_without_oracle", side_effect=spy):
            got = self._dispatch_mi1090(self.reader, INFO, invoice=self.invoice, batch_name=self.batch.name)
        self.assertIsNone(got["exc_type"], got)
        self.assertIn(("Direct Debit Batch", "read", self.batch.name), seen)

    def test_both_endpoints_are_whitelisted(self):
        for fn in (INFO, VALIDATE):
            self.assertIn(frappe.get_attr(fn), frappe.whitelisted, fn)
            frappe.is_whitelisted(frappe.get_attr(fn))

    def test_outsider_is_refused_with_and_without_a_batch_name(self):
        for kwargs in ({}, {"batch_name": self.batch.name}):
            self._assert_refused_mi1090(self._dispatch_mi1090(self.outsider, INFO, invoice=self.invoice, **kwargs))
            self._assert_refused_mi1090(
                self._dispatch_mi1090(self.outsider, VALIDATE, invoice=self.invoice, **kwargs)
            )

    def test_reader_gets_full_iban_of_the_invoices_member(self):
        for kwargs in ({}, {"batch_name": self.batch.name}):
            got = self._dispatch_mi1090(self.reader, INFO, invoice=self.invoice, **kwargs)
            self.assertIsNone(got["exc_type"], got)
            self.assertEqual(got["value"]["iban"], self.own_iban)
            got = self._dispatch_mi1090(self.reader, VALIDATE, invoice=self.invoice, **kwargs)
            self.assertIsNone(got["exc_type"], got)
            self.assertEqual(got["value"]["iban"], self.own_iban)

    def test_caller_supplied_member_is_ignored(self):
        got = self._dispatch_mi1090(
            self.reader, VALIDATE, invoice=self.invoice, member=self.victim["member"].name
        )
        self.assertEqual(got["value"]["iban"], self.own_iban)
        self.assertNotIn(self.victim_iban, str(got["value"]))
        # and a victim's member name cannot be probed for existence either
        probe = self._dispatch_mi1090(self.reader, VALIDATE, invoice=self.invoice, member="Member-NOPE")
        self.assertEqual(probe["value"], got["value"])

    def test_invoice_spoken_for_by_another_batch_is_refused_unless_it_is_that_batch(self):
        got = self._dispatch_mi1090(self.reader, INFO, invoice=self.batched_invoice)
        self._assert_refused_mi1090(got)
        got = self._dispatch_mi1090(self.reader, VALIDATE, invoice=self.batched_invoice)
        self._assert_refused_mi1090(got)
        # the Validate Mandates loop: a row of the named batch passes the gate
        for cmd in (INFO, VALIDATE):
            got = self._dispatch_mi1090(self.reader, cmd, invoice=self.batched_invoice, batch_name=self.batch.name)
            self.assertIsNone(got["exc_type"], got)

    def _return_the_batched_invoice_1090(self):
        """Shortcut: the row as record_returned_collection leaves it."""
        frappe.db.set_value(
            "Direct Debit Batch Invoice",
            self.batch.invoices[0].name,
            {"status": "Failed", "result_code": ROW_RETURNED_CODE},
        )

    def test_a_returned_debit_opens_that_invoice_for_batch_readers_only(self):
        """It can go in a new batch by hand (#4741). Nobody else gains, and no other invoice opens."""
        # Shortcut: the factory leaves the member off its invoices, and those are never open for batching.
        for row in self.batch.invoices:
            frappe.db.set_value("Sales Invoice", row.invoice, "member", row.member)
        for cmd in (INFO, VALIDATE):
            self._assert_refused_mi1090(self._dispatch_mi1090(self.reader, cmd, invoice=self.batched_invoice))
        self._return_the_batched_invoice_1090()
        still_held = self.batch.invoices[1].invoice
        for cmd in (INFO, VALIDATE):
            got = self._dispatch_mi1090(self.reader, cmd, invoice=self.batched_invoice)
            self.assertIsNone(got["exc_type"], got)
            self._assert_refused_mi1090(self._dispatch_mi1090(self.reader, cmd, invoice=still_held))
            self._assert_refused_mi1090(self._dispatch_mi1090(self.outsider, cmd, invoice=self.batched_invoice))
        frappe.db.set_value("Sales Invoice", self.batched_invoice, "status", "Paid", update_modified=False)
        for cmd in (INFO, VALIDATE):
            self._assert_refused_mi1090(self._dispatch_mi1090(self.reader, cmd, invoice=self.batched_invoice))

    def test_not_open_invoice_is_refused(self):
        frappe.db.set_value("Sales Invoice", self.invoice, "status", "Paid", update_modified=False)
        for cmd in (INFO, VALIDATE):
            self._assert_refused_mi1090(self._dispatch_mi1090(self.reader, cmd, invoice=self.invoice))

    def test_unknown_and_unavailable_invoice_are_indistinguishable(self):
        for user in (self.reader, self.outsider):
            for cmd in (INFO, VALIDATE):
                # warm per-request caches so the first call's cold-cache queries are not compared
                self._dispatch_mi1090(user, cmd, invoice=self.batched_invoice)
                unavailable = self._dispatch_mi1090(user, cmd, invoice=self.batched_invoice)
                unknown = self._dispatch_mi1090(user, cmd, invoice=self.unknown_invoice)
                for channel in (
                    "exc_type", "http_status", "message", "message_log", "shape", "queries", "error_log_delta"
                ):
                    self.assertEqual(unavailable[channel], unknown[channel], f"{user} {cmd}: {channel}")
                self.assertNotIn(self.batched_invoice, str(unavailable))
                self.assertNotIn(self.unknown_invoice, str(unknown))
                # Equality alone is satisfied by two identical SUCCESSES or two identical errors of
                # any kind (#4180). Pin that both ARE the gate's refusal, so a disabled gate fails here.
                self._assert_refused_mi1090(unavailable)
                self._assert_refused_mi1090(unknown)
                self.assertEqual(unknown["http_status"], 403, f"{user} {cmd}")

    def test_refusal_equality_has_a_control_that_the_gates_can_fail(self):
        # Control for the test above (#4180): the SAME callers on an invoice that IS available
        # (open, unbatched) get the outcome the refusals are being compared against. The reader
        # succeeds with the member's IBAN; the outsider is refused at the batch-read gate. With
        # all three gates removed the outsider would succeed too, and the unavailable/unknown
        # refusals above would stop being refusals.
        for cmd in (INFO, VALIDATE):
            allowed = self._dispatch_mi1090(self.reader, cmd, invoice=self.invoice)
            self.assertIsNone(allowed["exc_type"], allowed)
            self.assertEqual(allowed["value"]["iban"], self.own_iban)
            self.assertNotEqual(allowed["shape"], self._dispatch_mi1090(self.reader, cmd, invoice=self.unknown_invoice)["shape"])
            self._assert_refused_mi1090(self._dispatch_mi1090(self.outsider, cmd, invoice=self.invoice))

