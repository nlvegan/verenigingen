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
            method="GET",
            environ_overrides={"REMOTE_ADDR": "10.90.0.1"},
        ).get_environ()
        original_request = getattr(frappe.local, "request", None)
        with self.as_user(user):
            frappe.local.request = Request(env)  # Mock justified: request-context setup for in-process dispatch; the endpoint under test is real
            frappe.local.message_log = []  # Mock justified: request-context setup for in-process dispatch; the endpoint under test is real
            frappe.local.response = frappe._dict()  # Mock justified: request-context setup for in-process dispatch; the endpoint under test is real
            frappe.local.form_dict = frappe._dict(cmd=cmd, **args)  # Mock justified: request-context setup for in-process dispatch; the endpoint under test is real
            exc = value = None
            with _QueryCounter_1090() as counter:
                try:
                    value = frappe.handler.execute_cmd(cmd)
                except Exception as e:  # noqa: BLE001 - the exception IS the observation
                    exc = e
            queries = counter.count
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


class _QueryCounter_1090:
    """Counts frappe.db.sql round trips inside the block."""

    def __enter__(self):
        self.count = None
        self._orig = frappe.db.sql
        self.n = 0
        counter = self

        def counting(*a, **kw):
            counter.n += 1
            return counter._orig(*a, **kw)

        frappe.db.sql = counting  # Mock justified: counts queries only, delegates to the real sql
        return self

    def __exit__(self, *exc):
        frappe.db.sql = self._orig  # Mock justified: restores the query-count wrapper
        self.count = self.n
        return False
