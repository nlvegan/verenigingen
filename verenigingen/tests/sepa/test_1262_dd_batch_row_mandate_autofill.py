"""#1262: a Direct Debit Batch row added without the form JS (API, import) must get its
IBAN / BIC / mandate fields from its invoice's member on save, like a row picked in the
form (`invoice` handler in direct_debit_batch.js).

Real flow: real member -> mandate -> invoice chains, a real batch insert/save through
`DirectDebitBatch.before_validate`. No field is pinned to stand in for the flow, except
where a test says so (`_stale_row`: the row is first saved with chain A's data, the real
re-point scenario).
"""

import frappe
from frappe.utils import today

from verenigingen.tests.payment.test_sepa_batch_ui import SepaBatchUITestBase
from verenigingen.verenigingen_payments.api.sepa_batch_ui import get_invoice_mandate_info


def _iban_compact_1262(iban):
    return str(iban or "").replace(" ", "").upper()


class TestDirectDebitBatchRowMandateAutofill1262(SepaBatchUITestBase):
    def _batch_with_row(self, chain, **row_overrides):
        row = {
            "invoice": chain["invoice"].name,
            "membership": chain["membership"].name,
            "member": chain["member"].name,
            "member_name": chain["member"].full_name,
            "amount": 25.0,
            "currency": "EUR",
            "status": "Pending",
        }
        row.update(row_overrides)
        batch = frappe.new_doc("Direct Debit Batch")
        batch.update(
            {
                "batch_date": today(),
                "batch_description": f"1262 {frappe.generate_hash(length=6)}",
                "currency": "EUR",
                "status": "Draft",
                "batch_type": "CORE",
                "sequence_type": "FRST",
            }
        )
        batch.append("invoices", row)
        return batch

    def _assert_row_carries_mandate_of(self, row, chain):
        self.assertEqual(row.mandate_reference, chain["mandate"].mandate_id)
        self.assertEqual(_iban_compact_1262(row.iban), _iban_compact_1262(chain["mandate"].iban))

    def test_a_blank_row_is_filled_on_insert(self):
        chain = self._build_member_with_invoice(first_name="AutoFill1262")
        batch = self._batch_with_row(chain)
        self.assertFalse(batch.invoices[0].iban)
        self.assertFalse(batch.invoices[0].mandate_reference)

        batch.insert()

        self._assert_row_carries_mandate_of(batch.invoices[0], chain)
        info = get_invoice_mandate_info(chain["invoice"].name)
        self.assertEqual(batch.invoices[0].bic or "", info["bic"] or "")
        self.assertEqual(str(batch.invoices[0].mandate_sign_date or ""), info["mandate_date"])

    def test_a_repointed_row_does_not_keep_the_previous_invoices_mandate(self):
        """The wrong fix 'fill only when empty' leaves chain A's IBAN on a row now
        pointing at chain B's invoice (a debit of the wrong account)."""
        chain_a = self._build_member_with_invoice(first_name="RepointA1262")
        chain_b = self._build_member_with_invoice(first_name="RepointB1262")
        self.assertNotEqual(chain_a["mandate"].mandate_id, chain_b["mandate"].mandate_id)
        batch = self._batch_with_row(chain_a)
        batch.insert()
        self._assert_row_carries_mandate_of(batch.invoices[0], chain_a)

        row = batch.invoices[0]
        row.invoice = chain_b["invoice"].name
        row.membership = chain_b["membership"].name
        row.member = chain_b["member"].name
        row.member_name = chain_b["member"].full_name
        batch.save()

        self._assert_row_carries_mandate_of(batch.invoices[0], chain_b)

    def test_a_loaded_row_is_left_alone_when_nobody_repoints_it(self):
        """Control: the loader's complete row is not overwritten on a later save."""
        chain = self._build_member_with_invoice(first_name="Loaded1262")
        batch = self._batch_with_row(chain)
        batch.insert()
        batch.invoices[0].bic = "SENTINELX"
        batch.save()
        self.assertEqual(batch.invoices[0].bic, "SENTINELX")

    def test_a_repointed_row_with_no_mandate_is_cleared_not_left_stale(self):
        chain_a = self._build_member_with_invoice(first_name="StaleA1262")
        chain_b = self._build_member_with_invoice(first_name="NoMandateB1262")
        chain_b["mandate"].status = "Cancelled"
        chain_b["mandate"].is_active = 0
        chain_b["mandate"].save()
        batch = self._batch_with_row(chain_a)
        batch.insert()

        row = batch.invoices[0]
        row.invoice = chain_b["invoice"].name
        row.membership = chain_b["membership"].name
        row.member = chain_b["member"].name
        row.member_name = chain_b["member"].full_name
        with self.assertRaises(frappe.ValidationError):
            batch.save()

        self.assertFalse(row.mandate_reference, "chain A's mandate survived on chain B's row")
        self.assertFalse(row.iban)
