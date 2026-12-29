"""#4204: the direct-debit eligibility queries, exercised through their REAL callers.

This module used to import nothing from `dd_batch_api`: its tests ran SQL written in the test
itself over a raw-INSERTed Sales Invoice (`customer=member.name`, not a Customer) and asserted
on that, so deleting or breaking `get_eligible_invoices` or
`dd_batch_optimizer.get_eligible_invoices_for_batching` could not turn a single one red.

Both queries are now called as production calls them, on a chain built by the SEPA factory
(real Member -> real Customer -> Active SEPA Mandate -> Membership -> dues schedule -> submitted
Sales Invoice). `get_eligible_invoices` is called as a Verenigingen Treasurer (a real role
profile that holds Accounts Manager, not System Manager / Administrator), and an outsider
holding no SEPA-batch role is refused.

PROBE SHORTCUTS (declared, per the harness rules):
  * the invoice's `due_date` and the member's `payment_method`/`iban` are written with
    `db.set_value` so the chain is selectable (the optimizer also needs a SEPA Direct Debit
    member); the member `status` ("Quit") and `selected_membership_type` likewise;
  * mandate states are NOT shortcut: Suspended / Cancelled go through `doc.status = X; doc.save()`
    (a real save also clears `is_active`), and the donations-only mandate is saved with
    `used_for_donations=1, used_for_memberships=0`.
The open-batch state is NOT shortcut: the batch is a real Direct Debit Batch document, and the
released control is a batch that was really submitted and then cancelled.

Canonical "already in an open batch" rule (#1222; the maintainer's rulings are recorded on
#2946): a batch holds its invoices unless it is Cancelled / Rolled Back, or Failed AND
cancelled (docstatus 2) -- `sepa_constants.non_locking_batch_sql_condition`. The tests assert
only the undisputed ends of that rule (a live batch holds; a cancelled batch releases), not the
cases #1222 still lists as divergent between the copies.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestDataFactory
from verenigingen.tests.payment.test_sepa_batch_ui import SepaBatchUITestBase, _next_weekday
from verenigingen.verenigingen_payments.api.dd_batch_api import get_eligible_invoices
from verenigingen.verenigingen_payments.api.dd_batch_optimizer import get_eligible_invoices_for_batching
from verenigingen.verenigingen_payments.utils.sepa_batch_file import cancel_batch_not_collected

MEMBERSHIP_IBAN_4204 = "NL91ABNA0417164300"
FAR_DUE_DATE_4204 = 400  # days; the factory's SEPA payment terms put due_date at +14


class DDEligibilityFixture4204(SepaBatchUITestBase):
    def setUp(self):
        super().setUp()
        # A real role profile: Accounts Manager (can_create_dd_batches), not System Manager.
        self.operator4204 = self._user_with_profile4204("Verenigingen Treasurer", "ddop4204")
        self.outsider4204 = self._user_with_profile4204("Verenigingen Member", "ddout4204")
        self._batch_days4204 = 20

    def _user_with_profile4204(self, role_profile, prefix):
        email = f"{prefix}-{frappe.generate_hash(length=8).lower()}@example.com"
        user = frappe.get_doc(
            {"doctype": "User", "email": email, "first_name": prefix, "last_name": "Dd", "enabled": 1}
        )
        user.insert(ignore_permissions=True)
        self.track_doc("User", user.name)
        user.set("role_profiles", [{"role_profile": role_profile}])
        user.role_profile_name = role_profile
        user.save(ignore_permissions=True)
        return user.name

    def _chain4204(self, first_name):
        """A chain both queries will offer: past due, SEPA member with an IBAN, a distinctive amount."""
        grand_total = round(25.0 + next(EnhancedTestDataFactory._global_unique_seq) / 100, 2)
        chain = self._build_member_with_invoice(first_name=first_name, grand_total=grand_total)
        chain["grand_total"] = grand_total
        frappe.db.set_value(
            "Member",
            chain["member"].name,
            {"payment_method": "SEPA Direct Debit", "iban": MEMBERSHIP_IBAN_4204},
        )
        frappe.db.set_value(
            "Sales Invoice", chain["invoice"].name, "due_date", add_days(today(), -1), update_modified=False
        )
        return chain

    def _api_rows4204(self, chain, user=None, **filters):
        """Rows for the chain's invoice from the REAL endpoint, called as `user`."""
        filters.setdefault("amount_min", chain["grand_total"])
        filters.setdefault("amount_max", chain["grand_total"])
        original = frappe.session.user
        frappe.set_user(user or self.operator4204)
        try:
            result = get_eligible_invoices(filters=filters)
        finally:
            frappe.set_user(original)
        return [r for r in result["invoices"] if r["name"] == chain["invoice"].name]

    def _optimizer_rows4204(self, chain):
        return [r for r in get_eligible_invoices_for_batching() if r["invoice"] == chain["invoice"].name]

    def _set_mandate_status4204(self, chain, status):
        mandate = frappe.get_doc("SEPA Mandate", chain["mandate"].name)
        mandate.status = status
        mandate.save()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "is_active"), 0)

    def _batch_holding4204(self, chain, cancel=False):
        """A real Direct Debit Batch with one Pending row for the chain's invoice."""
        self._batch_days4204 += 1
        batch_date = _next_weekday(add_days(today(), self._batch_days4204))
        while frappe.db.exists("Direct Debit Batch", {"batch_date": batch_date}):
            batch_date = _next_weekday(add_days(batch_date, 1))
        batch = frappe.new_doc("Direct Debit Batch")
        batch.update(
            {
                "batch_date": batch_date,
                "batch_description": f"4204 {chain['invoice'].name}",
                "currency": "EUR",
                "batch_type": "CORE",
                "sequence_type": "FRST",
                "total_amount": chain["grand_total"],
                "entry_count": 1,
            }
        )
        batch.append(
            "invoices",
            {
                "invoice": chain["invoice"].name,
                "membership": chain["membership"].name,
                "member": chain["member"].name,
                "member_name": chain["member"].full_name,
                "amount": chain["grand_total"],
                "currency": "EUR",
                "iban": chain["mandate"].iban,
                "mandate_reference": chain["mandate"].mandate_id,
                "status": "Pending",
                "sequence_type": "FRST",
            },
        )
        batch.insert()
        if cancel:
            batch.db_set("sepa_file_generated", 1)
            batch.save()
            batch.submit()
            cancel_batch_not_collected(batch.name)
            batch.reload()
        return batch


class TestGetEligibleInvoicesApi4204(DDEligibilityFixture4204):
    def test_an_active_mandate_invoice_is_offered_with_its_own_member_and_mandate(self):
        """CONTROL for every exclusion below: the chain IS offerable."""
        chain = self._chain4204("ApiOk")
        rows = self._api_rows4204(chain)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["member_id"], chain["member"].name)
        self.assertEqual(rows[0]["mandate_reference"], chain["mandate"].mandate_id)
        self.assertEqual(rows[0]["iban"], chain["mandate"].iban)
        self.assertEqual(rows[0]["mandate_status"], "Active")

    def test_an_invoice_whose_mandate_is_not_active_is_excluded(self):
        control = self._chain4204("ApiMandOk")
        chain = self._chain4204("ApiMandOff")
        for status in ("Suspended", "Cancelled"):
            with self.subTest(status=status):
                self._set_mandate_status4204(chain, status)
                self.assertEqual(self._api_rows4204(chain), [])
                # A real row for a wrong "ignore the mandate" behaviour to find, and proof the
                # endpoint still offers an Active one in the same state of the site.
                self.assertEqual(len(self._api_rows4204(control)), 1)

    def test_an_invoice_whose_only_active_mandate_is_not_for_memberships_is_excluded(self):
        chain = self._chain4204("ApiDonationOnly")
        mandate = frappe.get_doc("SEPA Mandate", chain["mandate"].name)
        mandate.used_for_donations = 1
        mandate.used_for_memberships = 0
        mandate.save()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Active")
        self.assertEqual(self._api_rows4204(chain), [])

    def test_an_invoice_in_a_live_batch_is_excluded_and_one_in_a_cancelled_batch_is_offered(self):
        held = self._chain4204("ApiHeld")
        released = self._chain4204("ApiReleased")
        self.assertEqual(len(self._api_rows4204(held)), 1, "precondition: offered before batching")
        self._batch_holding4204(held)
        self._batch_holding4204(released, cancel=True)
        self.assertEqual(self._api_rows4204(held), [], "an invoice in a live batch must not be re-offered")
        self.assertEqual(len(self._api_rows4204(released)), 1, "a cancelled batch releases its invoice")

    def test_an_empty_status_of_a_batch_or_row_still_holds_the_invoice(self):
        """In SQL an empty (NULL) status compares with nothing, so the row would drop out (#4836)."""
        held = self._chain4204("ApiEmpty")
        self.assertEqual(len(self._api_rows4204(held)), 1, "precondition: offered before batching")
        self._batch_holding4204(held)
        row = {"invoice": held["invoice"].name}
        batch = frappe.db.get_value("Direct Debit Batch Invoice", row, "parent")
        for batch_status, row_status in ((None, "Pending"), ("", "Pending"), ("Draft", None), ("Draft", "")):
            with self.subTest(batch=batch_status, row=row_status):
                frappe.db.set_value("Direct Debit Batch", batch, "status", batch_status)
                frappe.db.set_value("Direct Debit Batch Invoice", row, "status", row_status)
                self.assertEqual(self._api_rows4204(held), [])

    def test_another_members_invoice_is_not_offered_under_this_members_type_filter(self):
        """Generic filter test: member_type must not surface an invoice of a different member."""
        mine = self._chain4204("ApiTypeMine")
        other = self._chain4204("ApiTypeOther")
        my_type = self._membership_type(mine)
        other_type = self._membership_type(other)
        self.assertNotEqual(my_type, other_type, "fixture precondition: one membership type per chain")
        frappe.db.set_value("Member", mine["member"].name, "selected_membership_type", my_type)
        frappe.db.set_value("Member", other["member"].name, "selected_membership_type", other_type)
        self.assertEqual(len(self._api_rows4204(mine, member_type=my_type)), 1)
        self.assertEqual(self._api_rows4204(other, member_type=my_type), [])

    def test_two_members_sharing_a_customer_offer_the_invoice_once_under_its_own_member(self):
        """#662: `Member.customer` is not unique; the join must go through the invoice's own schedule."""
        chain = self._chain4204("ApiShared")
        sibling = self.factory.create_test_member(first_name="ApiSharedSib")
        sibling.db_set("customer", chain["customer"])
        self.factory.create_test_sepa_mandate(member=sibling.name, iban="NL39RABO0300065264", status="Active")
        sharing = frappe.get_all("Member", filters={"customer": chain["customer"]}, pluck="name")
        self.assertEqual(sorted(sharing), sorted([chain["member"].name, sibling.name]), "fixture precondition")
        rows = self._api_rows4204(chain)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["member_id"], chain["member"].name)
        self.assertEqual(rows[0]["mandate_reference"], chain["mandate"].mandate_id)

    def test_an_invoice_not_yet_due_is_excluded_by_default_and_offered_when_the_window_allows(self):
        chain = self._chain4204("ApiDue")
        frappe.db.set_value(
            "Sales Invoice", chain["invoice"].name, "due_date", add_days(today(), 30), update_modified=False
        )
        self.assertEqual(self._api_rows4204(chain), [])
        self.assertEqual(len(self._api_rows4204(chain, due_date=add_days(today(), 60))), 1)

    def test_a_caller_without_a_sepa_batch_role_is_refused_by_the_tier_gate(self):
        """A plain Member is refused by the security-tier decorator, which fires first."""
        chain = self._chain4204("ApiOutsider")
        self.assertEqual(len(self._api_rows4204(chain)), 1, "control: the operator is served")
        with self.assertRaisesRegex(frappe.PermissionError, "Access denied"):
            self._api_rows4204(chain, user=self.outsider4204)

    def test_a_tier_cleared_caller_without_accounts_roles_is_refused_by_the_inner_gate(self):
        """A National Board Member clears the tier decorator but `can_create_dd_batches()` is False
        for them, so the endpoint's own gate refuses. `handle_api_error` swallows the
        PermissionError, so the caller sees `success: False` and no invoice rows."""
        chain = self._chain4204("ApiBoard")
        board = self._user_with_profile4204("Verenigingen National Board Member", "ddbd4204")
        self.expectErrorLog("You do not have permission to create direct debit batches")
        original = frappe.session.user
        frappe.set_user(board)
        try:
            from verenigingen.verenigingen_payments.api.dd_batch_api import can_create_dd_batches

            self.assertFalse(can_create_dd_batches(), "fixture precondition: the user lacks the batch roles")
            result = get_eligible_invoices(
                filters={"amount_min": chain["grand_total"], "amount_max": chain["grand_total"]}
            )
        finally:
            frappe.set_user(original)
        self.assertFalse(result.get("success"), result)
        self.assertIn("permission to create direct debit batches", str(result))
        self.assertFalse(result.get("invoices"), result)
        self.assertEqual(len(self._api_rows4204(chain)), 1, "control: the operator is served")


class TestOptimizerEligibility4204(DDEligibilityFixture4204):
    def test_an_active_mandate_invoice_is_batched_with_its_mandates_iban(self):
        """CONTROL for every exclusion below."""
        chain = self._chain4204("OptOk")
        rows = self._optimizer_rows4204(chain)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["member"], chain["member"].name)
        self.assertEqual(rows[0]["mandate_reference"], chain["mandate"].mandate_id)
        self.assertEqual(rows[0]["iban"], chain["mandate"].iban)

    def test_an_invoice_whose_mandate_is_not_active_is_excluded(self):
        control = self._chain4204("OptMandOk")
        chain = self._chain4204("OptMandOff")
        for status in ("Suspended", "Cancelled"):
            with self.subTest(status=status):
                self._set_mandate_status4204(chain, status)
                self.assertEqual(self._optimizer_rows4204(chain), [])
                self.assertEqual(len(self._optimizer_rows4204(control)), 1)

    def test_an_invoice_in_a_live_batch_is_excluded_and_one_in_a_cancelled_batch_is_offered(self):
        held = self._chain4204("OptHeld")
        released = self._chain4204("OptReleased")
        self.assertEqual(len(self._optimizer_rows4204(held)), 1, "precondition: offered before batching")
        self._batch_holding4204(held)
        self._batch_holding4204(released, cancel=True)
        self.assertEqual(self._optimizer_rows4204(held), [])
        self.assertEqual(len(self._optimizer_rows4204(released)), 1)

    def test_each_invoice_carries_its_own_members_mandate(self):
        """Two real chains in one call: neither row may borrow the other's member or mandate."""
        first = self._chain4204("OptPairA")
        second = self._chain4204("OptPairB")
        by_invoice = {r["invoice"]: r for r in get_eligible_invoices_for_batching()}
        for chain in (first, second):
            row = by_invoice[chain["invoice"].name]
            self.assertEqual(row["member"], chain["member"].name)
            self.assertEqual(row["mandate_reference"], chain["mandate"].mandate_id)
        self.assertNotEqual(
            by_invoice[first["invoice"].name]["mandate_reference"],
            by_invoice[second["invoice"].name]["mandate_reference"],
        )

    def test_a_terminated_members_invoice_is_excluded(self):
        control = self._chain4204("OptStatusOk")
        chain = self._chain4204("OptQuit")
        frappe.db.set_value("Member", chain["member"].name, "status", "Quit")
        self.assertEqual(self._optimizer_rows4204(chain), [])
        self.assertEqual(len(self._optimizer_rows4204(control)), 1)
