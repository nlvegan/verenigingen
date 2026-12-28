"""
Real-integration tests for verenigingen/verenigingen_payments/api/sepa_batch_ui.py
(previously 0% coverage).

Drives the whitelisted SEPA Batch UI endpoints against real Member / SEPA Mandate /
Membership / Membership Dues Schedule / Sales Invoice / Direct Debit Batch documents
built by SEPATestDataFactory. Nothing is mocked.

Tests run as Administrator, which satisfies the @critical_api / @high_security_api
authorization gates.

Return-shape notes (verified live on test_site_1):
    * Endpoints wrapped with @handle_api_error return a *dict* on error, in the
      OperationResult.to_dict() shape:
          {"success": False, "error": {"message": ..., "code": ...}, "meta": {...}}
      and the raw value (list / dict) on success.
    * load_unpaid_invoices / validate_batch_invoices / get_sepa_validation_constraints
      / get_batch_analytics / create_sepa_batch_validated are @handle_api_error wrapped.
    * get_invoice_mandate_info / validate_invoice_mandate are NOT wrapped (they
      catch internally and return plain dicts).

Fixed during this sweep:
    * load_unpaid_invoices(limit=0) used to bypass limit validation (falsy short-circuit);
      the guard now uses `is not None`.
    * create_sepa_batch_validated could never create a batch: it set batch_doc.description
      (no such field; reqd field is batch_description), never set batch currency, and
      omitted the reqd child-row fields member / membership. Now sourced per invoice
      (commit b0f5efa2); see test_valid_params_should_create_batch.
    * The validate_with_schema("sepa_batch") decorator was dead: its schema fields
      (batch_name/execution_date/invoice_ids) never match the function's params, and
      ValidationSchema.validate only checks fields present in the payload, so it enforced
      nothing. Removed; real validation is SEPAInputValidator.validate_batch_creation_params.
    * (#1217) load_unpaid_invoices never excluded an invoice already sitting in an open
      (non-cancelled, non-failed) Direct Debit Batch -- double-collection risk. Fixed by
      get_open_batch_invoice_names(), shared with load_unpaid_invoices_secure; see
      TestLoadUnpaidInvoicesExcludesAlreadyBatched.
"""

import inspect
from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
from verenigingen.tests.payment.sepa_batch_loader_test_helpers import (
    BatchRowBankDataFromMandateMixin,
    customer_only_invoice,
    free_batch_date_for_create,
    put_invoice_in_batch,
)
from verenigingen.verenigingen_payments.api import sepa_batch_ui as ui


def _next_weekday(d):
    """Return the first non-weekend date on/after d."""
    d = getdate(d)
    while d.weekday() >= 5:
        d = getdate(add_days(d, 1))
    return d


class SepaBatchUITestBase(EnhancedTestCase):
    """Shared helpers to build a fully-wired member -> mandate -> invoice chain."""

    def _build_member_with_invoice(self, first_name="UiProbe", grand_total=25.0):
        f = SEPATestDataFactory(seed=frappe.generate_hash(length=4).__hash__() & 0xFFFF, use_faker=True)
        self.factory = f
        member = f.create_test_member(first_name=first_name)
        customer = member.customer
        if not customer:
            customer = f.create_test_customer(customer_name=f"Cust {member.full_name}").name
            member.db_set("customer", customer)
        # Customer.member backlink is what Sales Invoice before_validate reads.
        frappe.db.set_value("Customer", customer, "member", member.name)
        mandate = f.create_test_sepa_mandate(member=member.name)
        membership = f.create_test_membership(member=member.name)
        schedule = f.create_test_membership_dues_schedule(
            member=member.name, payment_terms_template="SEPA Direct Debit"
        )
        invoice = f.create_test_sales_invoice(
            customer=customer,
            member=member.name,
            membership=membership.name,
            membership_dues_schedule_display=schedule.name,
            grand_total=grand_total,
            submit=True,
        )
        return {
            "member": member,
            "customer": customer,
            "mandate": mandate,
            "membership": membership,
            "schedule": schedule,
            "invoice": invoice,
        }

    @staticmethod
    def _is_error_result(result):
        """True if result is the OperationResult.to_dict() failure shape."""
        return isinstance(result, dict) and result.get("success") is False and "error" in result

    @staticmethod
    def _membership_type(chain):
        """The (unique-per-chain) membership type of a _build_member_with_invoice result.

        The factory assigns a distinct membership type per chain, so filtering
        load_unpaid_invoices by this value isolates a test from unpaid invoices
        left behind by other tests on a shared site.
        """
        return frappe.db.get_value("Membership Dues Schedule", chain["schedule"].name, "membership_type")


class TestLoadUnpaidInvoices(SepaBatchUITestBase):
    def test_returns_list_for_valid_range(self):
        result = ui.load_unpaid_invoices(date_range="all", limit=10)
        self.assertIsInstance(result, list)

    def test_loaded_invoice_has_member_and_mandate_fields(self):
        data = self._build_member_with_invoice(first_name="LoadHit")
        # Scope to this chain's (unique) membership type so the assertion is
        # isolated from unpaid invoices left by other tests: order-by-due-date +
        # limit=500 otherwise drops the fresh invoice once a shared site
        # accumulates >500 unpaid invoices.
        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(data), limit=500
        )
        self.assertIsInstance(result, list)
        match = next((r for r in result if r.get("invoice") == data["invoice"].name), None)
        self.assertIsNotNone(match, "freshly created unpaid invoice should be loaded")
        # The batch optimizer enriches each row with member + mandate data.
        self.assertEqual(match["member"], data["member"].name)
        self.assertEqual(match["member_name"], data["member"].full_name)
        self.assertTrue(match["iban"])
        self.assertEqual(match["mandate_reference"], data["mandate"].mandate_id)

    def test_invalid_date_range_returns_error_result(self):
        result = ui.load_unpaid_invoices(date_range="bogus")
        self.assertTrue(self._is_error_result(result))
        self.assertEqual(result["error"]["code"], "SEPA_ERROR")
        self.assertIn("date_range", result["error"]["message"])

    def test_limit_above_max_returns_error_result(self):
        result = ui.load_unpaid_invoices(limit=ui.SEPAInputValidator.MAX_BATCH_SIZE + 1)
        self.assertTrue(self._is_error_result(result))
        self.assertEqual(result["error"]["code"], "SEPA_ERROR")
        self.assertIn("limit", result["error"]["message"].lower())

    def test_negative_limit_returns_error_result(self):
        result = ui.load_unpaid_invoices(limit=-5)
        self.assertTrue(self._is_error_result(result))

    def test_membership_type_filter_with_no_matching_schedules_returns_empty(self):
        # A membership type with zero dues schedules must return NOTHING, not fall
        # through and load every unpaid invoice into the batch selector. Pre-fix,
        # a no-match type took the `if memberships:` false branch and left the query
        # unconstrained (loading all unpaid invoices).
        #
        # Build a real unpaid invoice FIRST so this test can't pass green by luck on
        # an empty site: pre-fix, the unconstrained fall-through would surface this
        # very invoice; post-fix it is correctly excluded and the result is [].
        self._build_member_with_invoice(first_name="NoMatch")
        result = ui.load_unpaid_invoices(date_range="all", membership_type="__nonexistent_mt__", limit=500)
        # Reverted fall-through would surface the just-built unpaid invoice; the fix
        # excludes it. assertEqual([]) therefore fails on revert regardless of site state.
        self.assertEqual(result, [])

    def test_membership_type_filter_includes_matching_excludes_other(self):
        """membership_type constrains invoices to schedules of that type.

        Covers the (previously broken) membership_type branch, which now resolves
        the type -> its Membership Dues Schedules -> Sales Invoices via
        membership_dues_schedule_display. (Sales Invoice has no `membership`
        field, so the old `filters["membership"]` raised
        DataError: "Field not permitted in query: membership".) Two chains with
        distinct types: the filtered type is included, the other excluded.
        """
        chain_a = self._build_member_with_invoice(first_name="TypeFilterA")
        chain_b = self._build_member_with_invoice(first_name="TypeFilterB")
        type_a = self._membership_type(chain_a)
        type_b = self._membership_type(chain_b)
        self.assertNotEqual(type_a, type_b, "factory should assign a unique type per chain")

        result = ui.load_unpaid_invoices(date_range="all", membership_type=type_a, limit=500)
        self.assertIsInstance(result, list)
        names = {r.get("invoice") for r in result}
        self.assertIn(chain_a["invoice"].name, names, "invoice of the filtered type must be included")
        self.assertNotIn(chain_b["invoice"].name, names, "invoice of a different type must be excluded")

    def test_due_this_week_range_succeeds(self):
        result = ui.load_unpaid_invoices(date_range="due_this_week", limit=10)
        self.assertIsInstance(result, list)

    def test_due_this_month_window_includes_mid_month_excludes_within_week(self):
        """date_range='due_this_month' selects invoices due within ~30 days.

        Covers the previously-untested due_this_month branch AND pins the window
        boundary against a real invoice: one due in 15 days is inside the month
        window (today..+30) but outside the week window (today..+7). This is a
        financial-correctness guard - a regression in the window would pull the
        wrong invoices into a direct-debit batch.
        """
        data = self._build_member_with_invoice(first_name="MonthWin")
        invoice_name = data["invoice"].name
        # Scope to this chain's unique membership type so the window assertions are
        # isolated from other tests' unpaid invoices on a shared site.
        membership_type = self._membership_type(data)
        # Submitted invoice: set due_date directly. 15 days out lands inside the
        # month window but beyond the 7-day week window. Status stays Unpaid/Overdue
        # (both are in the selector filter), so the date window is what's under test.
        frappe.db.set_value("Sales Invoice", invoice_name, "due_date", add_days(today(), 15))

        in_month = ui.load_unpaid_invoices(
            date_range="due_this_month", membership_type=membership_type, limit=500
        )
        self.assertIsInstance(in_month, list)
        self.assertTrue(
            any(r.get("invoice") == invoice_name for r in in_month),
            "invoice due in 15 days must appear in the due_this_month window",
        )

        in_week = ui.load_unpaid_invoices(
            date_range="due_this_week", membership_type=membership_type, limit=500
        )
        self.assertFalse(
            any(r.get("invoice") == invoice_name for r in in_week),
            "invoice due in 15 days must NOT appear in the 7-day due_this_week window",
        )

    def test_limit_zero_should_be_rejected(self):
        """limit=0 is an invalid limit and must be rejected.

        Regression: the guard was `if limit and (...)`, so a falsy limit=0
        short-circuited past validation and was silently accepted. The guard is
        now `if limit is not None and (...)`.
        """
        result = ui.load_unpaid_invoices(limit=0)
        self.assertTrue(self._is_error_result(result))


class TestLoadUnpaidInvoicesExcludesAlreadyBatched(SepaBatchUITestBase):
    """#1217: an invoice already sitting in an open Direct Debit Batch must not
    be offered again -- double-collection risk.

    Rule (mirrors `create_sepa_batch_validated`'s existing, already-correct
    check a few hundred lines below in this same module): an invoice is
    "already spoken for" while its `Direct Debit Batch Invoice` row is not
    itself cancelled (docstatus != 2) AND the parent batch's status is not
    Cancelled or Failed -- a Cancelled or Failed batch collected nothing, so
    its invoice is fair game again.

    Also excludes a batch that is "stranded" -- Draft, no SEPA file generated,
    dated before today -- via `sepa_constants.stranded_batch_exclusion()`:
    review of the first version of this fix found it would otherwise
    PERMANENTLY hide an invoice the moment its batch's collection date passed,
    with no realistic operator recovery (see
    test_invoice_in_stranded_draft_batch_is_available_again).
    """

    def test_invoice_in_draft_batch_is_excluded(self):
        """A Draft (docstatus=0) batch has not been ruled out yet -- do not
        silently re-offer its invoice for a second, independent batch."""
        chain = self._build_member_with_invoice(first_name="DraftExcl")
        put_invoice_in_batch(self, chain, status="Draft")

        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(chain), limit=500
        )
        self.assertIsInstance(result, list)
        names = {r.get("invoice") for r in result}
        self.assertNotIn(chain["invoice"].name, names)

    def test_invoice_in_stranded_draft_batch_is_available_again(self):
        """A Draft batch that can never be submitted -- no SEPA file generated,
        dated before today, so `DirectDebitBatch.before_submit` would refuse it
        forever -- must not permanently strand its invoice.

        Recovery for an ordinary stuck Draft is not realistic: removing the
        child row and saving fails with ValidationError "No invoices added to
        batch" when it is the batch's only row (the realistic single-stranded-
        invoice case), and Direct Debit Batch's `delete` permission is
        System-Manager-only, so an ordinary staff user's only route would be
        submit -> cancel -- which triggers real SEPA XML generation just to
        un-strand one invoice. Measured live on veg11 (read-only): 6 of the 13
        invoices the first version of this exclusion caught were exactly this
        trap.
        """
        chain = self._build_member_with_invoice(first_name="StrandedAvail")
        put_invoice_in_batch(
            self,
            chain,
            status="Draft",
            batch_date=add_days(today(), -3),
            sepa_file_generated=False,
        )

        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(chain), limit=500
        )
        names = {r.get("invoice") for r in result}
        self.assertIn(
            chain["invoice"].name,
            names,
            "a stranded (past-dated, no SEPA file) Draft batch must not permanently block re-collection",
        )

    def test_invoice_in_past_dated_draft_with_sepa_file_is_still_excluded(self):
        """Control for the stranded-batch carve-out above: a past-dated Draft
        that already generated a SEPA file is NOT stranded (someone may have
        taken that file to the bank by hand) and must still exclude its
        invoice -- otherwise this fix would have widened from "correctly
        narrowed" to "stopped excluding Drafts at all"."""
        chain = self._build_member_with_invoice(first_name="PastFileExcl")
        put_invoice_in_batch(
            self,
            chain,
            status="Draft",
            batch_date=add_days(today(), -3),
            sepa_file_generated=True,
        )

        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(chain), limit=500
        )
        names = {r.get("invoice") for r in result}
        self.assertNotIn(
            chain["invoice"].name,
            names,
            "a past-dated Draft batch that already generated a SEPA file is not stranded",
        )

    def test_invoice_in_submitted_batch_is_excluded(self):
        """The exact scenario measured in #1217: a submitted (docstatus=1), open
        batch must not let the loader offer the invoice a second time."""
        chain = self._build_member_with_invoice(first_name="SubExcl")
        put_invoice_in_batch(self, chain, status="Submitted", force_docstatus=1)

        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(chain), limit=500
        )
        self.assertIsInstance(result, list)
        names = {r.get("invoice") for r in result}
        self.assertNotIn(
            chain["invoice"].name,
            names,
            "invoice already in a submitted, open batch must not be offered again",
        )

    def test_invoice_in_cancelled_batch_is_available_again(self):
        """A Cancelled batch (docstatus=2) collected nothing -- its invoice must
        remain collectable, not be locked out forever."""
        chain = self._build_member_with_invoice(first_name="CancelAvail")
        put_invoice_in_batch(self, chain, status="Cancelled", force_docstatus=2)

        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(chain), limit=500
        )
        names = {r.get("invoice") for r in result}
        self.assertIn(
            chain["invoice"].name, names, "a cancelled batch must not permanently block re-collection"
        )

    def test_invoice_in_submitted_failed_batch_stays_locked(self):
        """A SUBMITTED batch with status Failed keeps its invoices locked (maintainer ruling
        2026-12-01 on #2946/#1222, reversing the earlier "available again"): Failed is written
        after the SEPA file went to the bank, so re-offering could collect the invoice twice.
        Control: the same invoice IS offered once the batch is Cancelled (see the test above)."""
        chain = self._build_member_with_invoice(first_name="FailedLocked")
        put_invoice_in_batch(self, chain, status="Failed", force_docstatus=1)

        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(chain), limit=500
        )
        names = {r.get("invoice") for r in result}
        self.assertNotIn(
            chain["invoice"].name, names, "a submitted Failed batch must keep its invoice locked"
        )

    def test_exclusion_lookup_failure_fails_closed(self):
        """If the already-batched lookup itself errors, the loader must not fall
        through to offering the invoice unfiltered.

        `load_unpaid_invoices` is `@handle_api_error`-wrapped, so an unexpected
        exception here does not propagate to the caller as-is -- it is turned
        into a failure OperationResult (see the module docstring's return-shape
        notes). "Fails closed" for this endpoint therefore means: an error
        result, containing no invoices at all -- never the unfiltered list with
        the already-batched invoice silently let back in.
        """
        chain = self._build_member_with_invoice(first_name="FailClosed")
        put_invoice_in_batch(self, chain, status="Submitted", force_docstatus=1)

        with patch.object(
            ui, "get_open_batch_invoice_names", side_effect=RuntimeError("simulated lookup failure")
        ):
            result = ui.load_unpaid_invoices(
                date_range="all", membership_type=self._membership_type(chain), limit=500
            )

        self.assertTrue(self._is_error_result(result), result)


class TestLoadUnpaidInvoicesEligibilityGuards(SepaBatchUITestBase):
    """#1218: `load_unpaid_invoices` offered ANY unpaid submitted invoice as a SEPA
    candidate -- no membership-link guard, no currency guard. Measured on veg11
    (read-only, 2026-09-23): of 1927 Unpaid/Overdue submitted invoices, 8 are
    non-EUR and 1362 carry no `membership_dues_schedule_display` link at all
    (donations, general sales, imports); of those 1362, exactly ONE
    (a genuine "Membership Fee" invoice) carries a non-blank `member`.

    The guard therefore excludes an invoice only when it has NEITHER a
    dues-schedule link NOR a `member` -- not merely "no dues-schedule link" --
    so it cannot repeat #1228 (an exclusion fix silently stranding real
    invoices): the one measured invoice with a member but no schedule link
    stays visible, carrying `unbatchable_reason` per #1239's already-established
    "report the reason, don't drop the row" rule.
    """

    def test_invoice_with_no_member_and_no_dues_schedule_link_is_excluded(self):
        invoice = customer_only_invoice(self, "NoLinkNoMember")

        result = ui.load_unpaid_invoices(date_range="all", limit=500)
        names = {r.get("invoice") for r in result}
        self.assertNotIn(
            invoice.name,
            names,
            "an invoice with no member and no dues-schedule link must not be offered as a SEPA candidate",
        )

    def test_invoice_with_member_but_no_dues_schedule_link_is_still_included(self):
        """The exact shape measured on veg11: a real member's invoice, missing
        only its dues-schedule link. Dropping it would repeat #1228."""
        f = SEPATestDataFactory(seed=frappe.generate_hash(length=4).__hash__() & 0xFFFF, use_faker=True)
        self.factory = f
        member = f.create_test_member(first_name="MemberNoSchedule")
        customer = member.customer
        if not customer:
            customer = f.create_test_customer(customer_name=f"Cust {member.full_name}").name
            member.db_set("customer", customer)
        frappe.db.set_value("Customer", customer, "member", member.name)
        invoice = f.create_test_sales_invoice(
            customer=customer,
            member=member.name,
            grand_total=15.0,
            submit=True,
        )

        result = ui.load_unpaid_invoices(date_range="all", limit=500)
        names = {r.get("invoice") for r in result}
        self.assertIn(
            invoice.name,
            names,
            "a real member's invoice missing only its dues-schedule link must stay visible",
        )
        match = next(r for r in result if r.get("invoice") == invoice.name)
        self.assertEqual(match["membership"], "")
        self.assertIn("no membership dues schedule", match["unbatchable_reason"].lower())

    def test_non_eur_invoice_is_excluded_from_the_picker(self):
        """`create_sepa_batch_validated` already rejects a non-EUR invoice at
        batch-creation time (test_non_eur_invoice_is_rejected above); this pins
        the same rule where it actually protects the operator -- before they
        can select it at all."""
        data = self._build_member_with_invoice(first_name="NonEurPicker")
        frappe.db.set_value(
            "Sales Invoice", data["invoice"].name, "currency", "USD", update_modified=False
        )

        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(data), limit=500
        )
        names = {r.get("invoice") for r in result}
        self.assertNotIn(
            data["invoice"].name, names, "a non-EUR invoice must not be offered as a SEPA candidate"
        )

    def test_a_real_dues_invoice_is_still_offered(self):
        """Positive control: neither new guard drops a genuine EUR dues invoice
        with a resolvable member and dues-schedule link."""
        data = self._build_member_with_invoice(first_name="EligibilityControl")
        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(data), limit=500
        )
        names = {r.get("invoice") for r in result}
        self.assertIn(data["invoice"].name, names)


class TestLoadUnpaidInvoicesTotalEligibleCount(SepaBatchUITestBase):
    """#1219: the "Maximum Invoices" limit (dialog default 100) truncated the
    result silently -- no total-eligible count was ever returned, so an operator
    could not tell a truncated load from a complete one.

    `load_unpaid_invoices` keeps returning a plain list (every existing caller,
    including ~30 test call sites, treats the result as one), so the count is
    reported as a sibling key on the raw response -- `frappe.local.response`,
    which `frappe.response["message"] = data` (frappe/handler.py) does not
    clear -- rather than folded into the return value.
    """

    def test_total_eligible_equals_page_length_when_not_truncated(self):
        data = self._build_member_with_invoice(first_name="TotalNoTrunc")
        frappe.local.response.pop("total_eligible", None)

        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(data), limit=500
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(frappe.local.response.get("total_eligible"), 1)

    def test_total_eligible_reports_truncation_when_limit_caps_the_page(self):
        data = self._build_member_with_invoice(first_name="TotalTrunc")
        f = self.factory
        # Two more invoices against the SAME member/dues schedule, so all three
        # share one membership_type and can be counted deterministically.
        f.create_test_sales_invoice(
            customer=data["customer"],
            member=data["member"].name,
            membership=data["membership"].name,
            membership_dues_schedule_display=data["schedule"].name,
            due_date=add_days(today(), 20),
            grand_total=25.0,
            submit=True,
        )
        f.create_test_sales_invoice(
            customer=data["customer"],
            member=data["member"].name,
            membership=data["membership"].name,
            membership_dues_schedule_display=data["schedule"].name,
            due_date=add_days(today(), 21),
            grand_total=25.0,
            submit=True,
        )
        membership_type = self._membership_type(data)
        frappe.local.response.pop("total_eligible", None)

        result = ui.load_unpaid_invoices(date_range="all", membership_type=membership_type, limit=2)
        self.assertEqual(len(result), 2, "page must be capped at the limit")
        self.assertEqual(
            frappe.local.response.get("total_eligible"),
            3,
            "must report the true eligible count, not the truncated page size",
        )

    def test_total_eligible_is_zero_when_membership_type_matches_no_schedules(self):
        self._build_member_with_invoice(first_name="TotalZero")
        frappe.local.response.pop("total_eligible", None)

        result = ui.load_unpaid_invoices(date_range="all", membership_type="__nonexistent_mt__", limit=500)
        self.assertEqual(result, [])
        self.assertEqual(frappe.local.response.get("total_eligible"), 0)


class TestGetInvoiceMandateInfo(SepaBatchUITestBase):
    def test_returns_mandate_info_for_valid_invoice(self):
        data = self._build_member_with_invoice(first_name="MandInfo")
        result = ui.get_invoice_mandate_info(data["invoice"].name)
        self.assertIsInstance(result, dict)
        self.assertTrue(result["valid"])
        self.assertEqual(result["mandate_reference"], data["mandate"].mandate_id)
        self.assertTrue(result["iban"])

    def test_unknown_invoice_is_refused(self):
        # #1090: an unknown invoice is refused like an unavailable one (no existence oracle).
        with self.assertRaises(frappe.PermissionError):
            ui.get_invoice_mandate_info("SINV-NOPE-0000")

    def test_sql_does_not_alias_dues_schedule_display_as_membership(self):
        """#1252: `si.membership_dues_schedule_display` is a Membership Dues Schedule
        name, not a Link to Membership. The old alias (`as membership`) never leaked
        to any caller -- the function's return dict never includes that key -- so
        this is a naming/structural check, not a behavioural one: the function was
        self-consistent under either alias, which is exactly why the bug produced no
        observable symptom on its own (see the behavioural control below)."""
        source = inspect.getsource(ui.resolve_invoice_mandate_info)
        self.assertNotIn("as membership", source)
        self.assertIn("as dues_schedule", source)

    def test_still_resolves_mandate_after_rename(self):
        """Control for the rename above: it must not change behaviour for a real,
        valid chain (same assertions as test_returns_mandate_info_for_valid_invoice)."""
        data = self._build_member_with_invoice(first_name="MandInfoRenameControl")
        result = ui.get_invoice_mandate_info(data["invoice"].name)
        self.assertTrue(result["valid"])
        self.assertEqual(result["mandate_reference"], data["mandate"].mandate_id)


class TestValidateInvoiceMandate(SepaBatchUITestBase):
    def test_valid_member_and_mandate(self):
        data = self._build_member_with_invoice(first_name="ValMand")
        result = ui.validate_invoice_mandate(data["invoice"].name, data["member"].name)
        self.assertTrue(result["valid"])
        self.assertEqual(result["mandate_reference"], data["mandate"].mandate_id)

    def test_member_without_mandate(self):
        data = self._build_member_with_invoice(first_name="NoMand")
        frappe.db.set_value("SEPA Mandate", data["mandate"].name, "status", "Cancelled")
        result = ui.validate_invoice_mandate(data["invoice"].name)
        self.assertFalse(result["valid"])
        self.assertIn("mandate", result["error"].lower())

    def test_unknown_invoice_is_refused(self):
        # #1090: the member is derived from the invoice, so an unknown invoice is refused.
        with self.assertRaises(frappe.PermissionError):
            ui.validate_invoice_mandate("SINV-X", "Member-DOES-NOT-EXIST")

    def test_expired_mandate_reported(self):
        # A mandate inserted with a past expiry auto-sets status="Expired", which the
        # active-mandate SQL filters out (reporting "no active mandate"). To reach the
        # explicit expiry-date branch the mandate must stay Active, so set the past
        # expiry directly on the DB after an Active insert.
        data = self._build_member_with_invoice(first_name="ExpMand")
        self.assertEqual(data["mandate"].status, "Active")
        frappe.db.set_value("SEPA Mandate", data["mandate"].name, "expiry_date", add_days(today(), -1))
        result = ui.validate_invoice_mandate(data["invoice"].name)
        self.assertFalse(result["valid"])
        self.assertIn(f"{data['mandate'].mandate_id} ended on", result["error"])  # which one, and when (#4905)


class TestGetBatchAnalytics(SepaBatchUITestBase):
    def test_analytics_for_real_batch(self):
        f = SEPATestDataFactory(seed=321, use_faker=True)
        self.factory = f
        batch = f.create_test_direct_debit_batch(invoice_count=3)
        result = ui.get_batch_analytics(batch.name)
        self.assertIsInstance(result, dict)
        self.assertEqual(result["summary"]["total_invoices"], 3)
        self.assertEqual(result["summary"]["status"], batch.status)
        self.assertAlmostEqual(result["summary"]["total_amount"], batch.total_amount)
        # All factory rows carry an IBAN + mandate, so there should be no issues.
        self.assertEqual(result["issues"], [])
        # by_status is a list of {status, count, amount}.
        self.assertTrue(any(s["status"] == "Pending" and s["count"] == 3 for s in result["by_status"]))

    def test_missing_batch_returns_error_result(self):
        result = ui.get_batch_analytics("NO-SUCH-BATCH")
        self.assertTrue(self._is_error_result(result))
        self.assertEqual(result["error"]["code"], "VALIDATION_ERROR")


class TestPreviewSepaXml(SepaBatchUITestBase):
    def test_preview_structure(self):
        f = SEPATestDataFactory(seed=987, use_faker=True)
        self.factory = f
        batch = f.create_test_direct_debit_batch(invoice_count=2)
        result = ui.preview_sepa_xml(batch.name)
        self.assertEqual(result["header"]["number_of_transactions"], 2)
        # Not generated yet: a placeholder, not a made-up BATCH-<name> (#4079).
        self.assertEqual(result["header"]["message_id"], ui.MESSAGE_ID_PENDING_PLACEHOLDER)
        self.assertEqual(len(result["transactions"]), 2)
        # IBAN is masked in the preview.
        masked = result["transactions"][0]["debtor_iban"]
        self.assertIn("****", masked)
        self.assertNotIn("more_transactions", result)

    def test_preview_truncates_to_five_and_reports_more(self):
        f = SEPATestDataFactory(seed=246, use_faker=True)
        self.factory = f
        batch = f.create_test_direct_debit_batch(invoice_count=7)
        result = ui.preview_sepa_xml(batch.name)
        self.assertEqual(len(result["transactions"]), 5)
        self.assertEqual(result["more_transactions"], 2)


class TestValidateBatchInvoices(SepaBatchUITestBase):
    def test_valid_invoice_list(self):
        f = SEPATestDataFactory(seed=135, use_faker=True)
        iban = f.generate_test_iban().replace(" ", "")
        invoice_list = [
            {
                "invoice": "INV-001",
                "amount": 25.0,
                "iban": iban,
                "member_name": "Jane Doe",
                "mandate_reference": "MNDT-001",
                "currency": "EUR",
            }
        ]
        result = ui.validate_batch_invoices(invoice_list)
        self.assertTrue(result["valid"], result.get("errors"))
        self.assertEqual(len(result["cleaned_invoices"]), 1)

    def test_json_string_input_accepted(self):
        import json

        f = SEPATestDataFactory(seed=975, use_faker=True)
        iban = f.generate_test_iban().replace(" ", "")
        payload = json.dumps(
            [
                {
                    "invoice": "INV-J1",
                    "amount": 10.0,
                    "iban": iban,
                    "member_name": "John Roe",
                    "mandate_reference": "MNDT-J1",
                }
            ]
        )
        result = ui.validate_batch_invoices(payload)
        self.assertTrue(result["valid"], result.get("errors"))

    def test_invalid_json_string_reports_error(self):
        result = ui.validate_batch_invoices("{not valid json")
        self.assertFalse(result["valid"])
        self.assertTrue(any("JSON" in e for e in result["errors"]))

    def test_empty_list_is_invalid(self):
        result = ui.validate_batch_invoices([])
        self.assertFalse(result["valid"])
        self.assertTrue(any("empty" in e.lower() for e in result["errors"]))

    def test_missing_required_fields_reported(self):
        result = ui.validate_batch_invoices([{"invoice": "INV-BAD"}])
        self.assertFalse(result["valid"])
        # Missing amount/iban/member_name/mandate_reference each reported.
        joined = " ".join(result["errors"])
        self.assertIn("Required field missing", joined)


class TestGetSepaValidationConstraints(SepaBatchUITestBase):
    def test_returns_constraints(self):
        result = ui.get_sepa_validation_constraints()
        self.assertIn("constraints", result)
        self.assertEqual(result["supported_currency"], "EUR")
        self.assertEqual(
            result["required_invoice_fields"],
            ["invoice", "amount", "iban", "member_name", "mandate_reference"],
        )


class TestCreateSepaBatchValidated(SepaBatchUITestBase):
    def _valid_params(self):
        data = self._build_member_with_invoice(first_name="CreateBatch")
        iban = data["mandate"].iban.replace(" ", "")
        invoice_list = [
            {
                "invoice": data["invoice"].name,
                "amount": float(data["invoice"].outstanding_amount),
                "iban": iban,
                "member_name": data["member"].full_name,
                "mandate_reference": data["mandate"].mandate_id,
                "currency": "EUR",
            }
        ]
        return {
            "batch_date": str(free_batch_date_for_create()),
            "batch_type": "CORE",
            "invoice_list": invoice_list,
        }, data

    def test_missing_required_params_returns_validation_failure(self):
        result = ui.create_sepa_batch_validated()
        self.assertFalse(result["success"])
        self.assertEqual(result["message"], "Input validation failed")
        joined = " ".join(result["errors"])
        self.assertIn("batch_date", joined)
        self.assertIn("invoice_list", joined)

    def test_invalid_batch_type_returns_validation_failure(self):
        params, _ = self._valid_params()
        params["batch_type"] = "NOTATYPE"
        result = ui.create_sepa_batch_validated(**params)
        self.assertFalse(result["success"])
        self.assertEqual(result["message"], "Input validation failed")

    def test_empty_invoice_list_returns_validation_failure(self):
        result = ui.create_sepa_batch_validated(
            batch_date=str(free_batch_date_for_create()),
            batch_type="CORE",
            invoice_list=[],
        )
        self.assertFalse(result["success"])
        self.assertTrue(any("empty" in e.lower() for e in result["errors"]))

    def test_nonexistent_invoice_reports_business_error(self):
        f = SEPATestDataFactory(seed=159, use_faker=True)
        iban = f.generate_test_iban().replace(" ", "")
        invoice_list = [
            {
                "invoice": "SINV-NOT-REAL-0001",
                "amount": 25.0,
                "iban": iban,
                "member_name": "Ghost Member",
                "mandate_reference": "MNDT-G1",
                "currency": "EUR",
            }
        ]
        result = ui.create_sepa_batch_validated(
            batch_date=str(free_batch_date_for_create()),
            batch_type="CORE",
            invoice_list=invoice_list,
        )
        self.assertFalse(result["success"])
        joined = " ".join(result["errors"])
        self.assertIn("Invoice not found", joined)

    def test_valid_params_should_create_batch(self):
        """Regression (FIXED): create_sepa_batch_validated now sets batch_description,
        currency, and the reqd child-row fields member / membership (sourced from the
        invoice), so a valid batch is inserted.
        """
        params, _ = self._valid_params()
        result = ui.create_sepa_batch_validated(**params)
        self.assertTrue(result["success"], result.get("errors"))
        self.assertTrue(result.get("batch_name"))
        self.assertTrue(frappe.db.exists("Direct Debit Batch", result["batch_name"]))

    def test_batch_row_uses_membership_from_invoice_dues_schedule(self):
        """F4: when a member has multiple submitted memberships, the batch child row
        must reference the membership tied to the INVOICE's dues schedule
        (membership_dues_schedule_display -> Membership Dues Schedule.membership),
        not an arbitrary member lookup that could pick an expired membership.
        """
        data = self._build_member_with_invoice(first_name="TwoMemberships")
        member = data["member"]

        # The member auto-got one active membership. Cancel it (it becomes the
        # "wrong/expired" one) and create a FRESH active membership; the production
        # active-membership guard only allows one active at a time, so we must cancel
        # first. Both end up docstatus=1, so an arbitrary lookup is non-deterministic.
        old_membership = data["membership"]
        frappe.db.set_value("Membership", old_membership.name, "status", "Cancelled", update_modified=False)
        frappe.db.set_value("Membership", old_membership.name, "docstatus", 2, update_modified=False)

        f = self.factory
        new_active = f.create_test_membership(member=member.name)

        # Point the invoice's dues schedule at the FRESH active membership.
        frappe.db.set_value(
            "Membership Dues Schedule",
            data["schedule"].name,
            "membership",
            new_active.name,
            update_modified=False,
        )

        iban = data["mandate"].iban.replace(" ", "")
        params = {
            "batch_date": str(free_batch_date_for_create()),
            "batch_type": "CORE",
            "invoice_list": [
                {
                    "invoice": data["invoice"].name,
                    "amount": float(data["invoice"].outstanding_amount),
                    "iban": iban,
                    "member_name": member.full_name,
                    "mandate_reference": data["mandate"].mandate_id,
                    "currency": "EUR",
                }
            ],
        }
        result = ui.create_sepa_batch_validated(**params)
        self.assertTrue(result["success"], result.get("errors"))

        batch = frappe.get_doc("Direct Debit Batch", result["batch_name"])
        self.assertEqual(len(batch.invoices), 1)
        self.assertEqual(
            batch.invoices[0].membership,
            new_active.name,
            "batch row must use the membership from the invoice's dues schedule",
        )
        self.assertNotEqual(batch.invoices[0].membership, old_membership.name)

    def test_non_eur_invoice_is_rejected(self):
        """F5: a non-EUR invoice must be rejected (SEPA DD is EUR-only) rather than
        silently batched under the hardcoded EUR batch currency. We keep the request
        payload currency 'EUR' (so the input validator passes) but flip the Sales
        Invoice's stored currency to USD, exercising the per-invoice EUR guard in
        the business-validation loop."""
        data = self._build_member_with_invoice(first_name="NonEur")
        frappe.db.set_value(
            "Sales Invoice", data["invoice"].name, "currency", "USD", update_modified=False
        )

        iban = data["mandate"].iban.replace(" ", "")
        params = {
            "batch_date": str(free_batch_date_for_create()),
            "batch_type": "CORE",
            "invoice_list": [
                {
                    "invoice": data["invoice"].name,
                    "amount": float(data["invoice"].outstanding_amount),
                    "iban": iban,
                    "member_name": data["member"].full_name,
                    "mandate_reference": data["mandate"].mandate_id,
                    "currency": "EUR",
                }
            ],
        }
        result = ui.create_sepa_batch_validated(**params)
        self.assertFalse(result["success"])
        joined = " ".join(result.get("errors", []))
        self.assertIn("not in EUR", joined)

    def test_blank_currency_invoice_is_rejected(self):
        """#1442: the EUR guard was `invoice_doc.currency and invoice_doc.currency !=
        "EUR"`, which short-circuits to False on a blank/None currency -- treating a
        blank value as EUR-safe instead of failing closed. Sales Invoice.currency is
        `reqd: 1` with no `ignore_mandatory` call site in this app, so this is not
        reachable through the normal insert path; blank it directly via `db_set`,
        matching how `test_non_eur_invoice_is_rejected` flips it to USD."""
        data = self._build_member_with_invoice(first_name="BlankCur")
        frappe.db.set_value("Sales Invoice", data["invoice"].name, "currency", "", update_modified=False)

        iban = data["mandate"].iban.replace(" ", "")
        params = {
            "batch_date": str(free_batch_date_for_create()),
            "batch_type": "CORE",
            "invoice_list": [
                {
                    "invoice": data["invoice"].name,
                    "amount": float(data["invoice"].outstanding_amount),
                    "iban": iban,
                    "member_name": data["member"].full_name,
                    "mandate_reference": data["mandate"].mandate_id,
                    "currency": "EUR",
                }
            ],
        }
        result = ui.create_sepa_batch_validated(**params)
        self.assertFalse(result["success"])
        joined = " ".join(result.get("errors", []))
        self.assertIn("not in EUR", joined)


class TestCreateSepaBatchValidatedBankDataFromMandate(BatchRowBankDataFromMandateMixin, SepaBatchUITestBase):
    _create_endpoint = staticmethod(ui.create_sepa_batch_validated)


class TestLoadUnpaidInvoicesResolvesRealMembership(SepaBatchUITestBase):
    """#1239: the `membership` key must hold a Membership name, not a dues-schedule name.

    `load_unpaid_invoices` used to select
    `membership_dues_schedule_display as membership` -- a Link to Membership Dues
    Schedule aliased over a key that `Direct Debit Batch Invoice.membership`
    (Link -> Membership, reqd) consumes verbatim. `direct_debit_batch.js`'s
    "Load Unpaid Invoices" dialog feeds the server's rows straight into
    `frm.add_child('invoices', inv)` with no re-derivation, so the grid populated
    and the SAVE failed with LinkValidationError.

    `create_sepa_batch_validated` already resolves this correctly and documents the
    link it trusts ("the AUTHORITATIVE link: the invoice's dues schedule points to
    the exact Membership this invoice bills"); these tests hold the two bulk loaders
    to that same resolution.

    Measured on veg11 (read-only, production copy, 2026-09-22) before the fix:
    `Sales Invoice.membership` -- the column the sibling repair in
    `sepa_race_condition_manager` reads -- is populated on 0 of 1927 submitted
    unpaid invoices, so it is NOT an available source here; `Membership Dues
    Schedule.membership` resolves 431 of the 565 unpaid invoices that carry a
    dues-schedule link.
    """

    def test_loaded_row_carries_the_membership_not_the_dues_schedule(self):
        data = self._build_member_with_invoice(first_name="RealMembership")
        schedule_name = data["schedule"].name
        expected_membership = frappe.db.get_value(
            "Membership Dues Schedule", schedule_name, "membership"
        )
        # Precondition, not an assertion about the code under test: the whole point
        # of the test is the gap between these two names, so a fixture whose
        # schedule carries no membership would make it vacuous.
        self.assertTrue(
            expected_membership,
            "fixture precondition: the dues schedule must point at a Membership",
        )
        self.assertNotEqual(
            expected_membership,
            schedule_name,
            "fixture precondition: the two names must differ, or the alias bug is invisible",
        )

        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(data), limit=500
        )
        match = next((r for r in result if r.get("invoice") == data["invoice"].name), None)
        self.assertIsNotNone(match, "freshly created unpaid invoice should be loaded")

        self.assertEqual(
            match["membership"],
            expected_membership,
            "loader must emit the Membership the dues schedule points at",
        )

    def test_batch_built_from_a_loaded_row_saves(self):
        """The live path: `frm.add_child('invoices', row)` + save, with no re-derivation.

        This is what `direct_debit_batch.js:505-538` does with the dialog's rows.
        Before the fix this raised
        `LinkValidationError: Could not find Row #1: Membership: Schedule-...`.
        """
        data = self._build_member_with_invoice(first_name="BatchFromRow")
        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(data), limit=500
        )
        match = next((r for r in result if r.get("invoice") == data["invoice"].name), None)
        self.assertIsNotNone(match, "freshly created unpaid invoice should be loaded")

        batch = frappe.new_doc("Direct Debit Batch")
        batch.batch_date = _next_weekday(add_days(today(), 3))
        batch.batch_description = "1239 loader row"
        batch.batch_type = "CORE"
        batch.currency = "EUR"
        batch.append("invoices", dict(match))
        batch.insert()
        self.addCleanup(frappe.delete_doc, "Direct Debit Batch", batch.name, True, True)

        saved = frappe.get_doc("Direct Debit Batch", batch.name)
        self.assertEqual(len(saved.invoices), 1)
        self.assertEqual(
            saved.invoices[0].membership,
            frappe.db.get_value("Membership Dues Schedule", data["schedule"].name, "membership"),
        )

    def test_unresolvable_row_is_returned_with_a_reason_not_a_bogus_membership(self):
        """A row whose Membership cannot be resolved stays visible, and says why.

        Measured on veg11 (read-only, production copy, 2026-09-22): 134 of the 565
        unpaid invoices carrying a dues-schedule link cannot resolve a Membership.
        Dropping them from the picker would silently hide ~EUR 13.4k of collectable
        invoices from staff -- the harm #1228 nearly shipped. They are returned with
        `membership` blank and an `unbatchable_reason` instead.

        The unresolvable shape used here is "schedule exists, but its `membership` is
        empty" rather than "schedule link dangles", because only the former still
        carries a `membership_type` to scope the query by. An unscoped call is not a
        weaker test, it is a BROKEN one: `load_unpaid_invoices` caps at `limit` and
        orders by due_date, so on any site holding more than `limit` unpaid invoices
        the fixture falls outside the page and the test fails whether or not the bug
        is present (#1223). Both shapes reach the same branch; the dangling-name
        branch is pinned directly in TestSetMembershipOrReason below.
        """
        data = self._build_member_with_invoice(first_name="NoMembershipLink")
        frappe.db.set_value(
            "Membership Dues Schedule",
            data["schedule"].name,
            "membership",
            None,
            update_modified=False,
        )

        result = ui.load_unpaid_invoices(
            date_range="all", membership_type=self._membership_type(data), limit=500
        )
        match = next((r for r in result if r.get("invoice") == data["invoice"].name), None)
        self.assertIsNotNone(match, "an unresolvable invoice must still be offered, not dropped")

        self.assertEqual(match["membership"], "", "no Membership resolved, so the key must be blank")
        self.assertIn(data["schedule"].name, match["unbatchable_reason"])

    def test_no_returned_row_ever_carries_a_dues_schedule_name_as_its_membership(self):
        """Class-level invariant: the two keys must never coincide.

        The defect was structural -- one SQL alias -- so the guard is too. A row that
        resolved and a row that did not are both covered: `membership` is either a
        real Membership name or blank, never the dues-schedule name.
        """
        resolvable = self._build_member_with_invoice(first_name="InvariantOk")
        unresolvable = self._build_member_with_invoice(first_name="InvariantBad")
        frappe.db.set_value(
            "Membership Dues Schedule",
            unresolvable["schedule"].name,
            "membership",
            None,
            update_modified=False,
        )

        # Scoped per fixture (see the note above): each chain has its own membership
        # type, so neither call can be pushed off the page by ambient unpaid invoices.
        rows = []
        for chain in (resolvable, unresolvable):
            page = ui.load_unpaid_invoices(
                date_range="all", membership_type=self._membership_type(chain), limit=500
            )
            match = next((r for r in page if r.get("invoice") == chain["invoice"].name), None)
            self.assertIsNotNone(match, f"fixture {chain['invoice'].name} must be in its own page")
            rows.append(match)

        # Both halves of the invariant are actually exercised, not just asserted over
        # whatever happened to come back.
        self.assertTrue(rows[0]["membership"])
        self.assertEqual(rows[1]["membership"], "")
        for row in rows:
            self.assertNotEqual(
                row["membership"],
                row["dues_schedule"],
                f"row {row['invoice']} carries a dues-schedule name in its membership key",
            )


class TestSetMembershipOrReason(EnhancedTestCase):
    """Direct tests for the resolution helper (#1239).

    These need no site data at all, so they pin the reason branches deterministically
    -- including the dangling-schedule-link shape, which is the one the live data
    actually exhibits (134 of 565 on veg11) but which no query-scoped integration test
    can reach, since a nonexistent schedule has no `membership_type` to filter on.
    """

    def test_a_resolved_membership_is_set_and_carries_no_reason(self):
        row = frappe._dict({"dues_schedule": "Schedule-X"})
        ui.set_membership_or_reason(row, "MEMB-26-09-0001")
        self.assertEqual(row["membership"], "MEMB-26-09-0001")
        self.assertEqual(row["unbatchable_reason"], "")

    def test_a_dangling_schedule_link_is_named_in_the_reason(self):
        row = frappe._dict({"dues_schedule": "Schedule-Does-Not-Exist-1239"})
        ui.set_membership_or_reason(row, None)
        self.assertEqual(row["membership"], "")
        self.assertIn("Schedule-Does-Not-Exist-1239", row["unbatchable_reason"])

    def test_an_invoice_with_no_schedule_at_all_gets_its_own_reason(self):
        row = frappe._dict({"dues_schedule": None})
        ui.set_membership_or_reason(row, None)
        self.assertEqual(row["membership"], "")
        self.assertTrue(row["unbatchable_reason"])
        # Must not name a schedule it does not have.
        self.assertNotIn("None", row["unbatchable_reason"])
