"""#2694: the bulk importer's "already imported" check must be scoped like #2620's.

``reference_number`` is unique per bank account only (#1267), and a cancelled Bank Transaction
is not an import. The importer took ANOTHER bank account's row for its own import.

Rows are seeded directly (the importer's own writer is what is under test, not the seed).
"""

import frappe

from verenigingen.tests.payment.test_bulk_transaction_importer_sweep import (
    _BulkImporterSweepBase,
    _StubSettlementsClient,
)
from verenigingen.verenigingen_payments.clients.bulk_transaction_importer import BulkTransactionImporter
from verenigingen.verenigingen_payments.utils.bank_utils import get_or_create_unknown_bank


class TestBulkImporterDuplicateScope2694(_BulkImporterSweepBase):
    def setUp(self):
        super().setUp()
        self.imp = BulkTransactionImporter()
        self.imp.settlements_client = _StubSettlementsClient([])

    def _decoy_bank_account_2694(self):
        ba = frappe.new_doc("Bank Account")
        ba.account_name = f"Dup Scope Decoy {self.uid}"
        ba.bank = get_or_create_unknown_bank()
        ba.company = self.company
        ba.bank_account_no = f"NL00DUPS{self.uid}"
        ba.insert()
        self.created_records.append(("Bank Account", ba.name))
        return ba.name

    def _seed_bt_2694(self, bank_account, mollie_id):
        bt = frappe.new_doc("Bank Transaction")
        bt.date = frappe.utils.today()
        bt.bank_account = bank_account
        bt.company = self.company
        bt.currency = "EUR"
        bt.deposit = 25.0
        bt.reference_number = mollie_id
        bt.custom_mollie_payment_id = mollie_id
        bt.insert()
        self.created_records.append(("Bank Transaction", bt.name))
        bt.submit()
        return bt

    def test_check_existing_payment_is_scoped_to_the_account(self):
        pid = f"tr_dupscope_exists_{self.uid}"
        self._seed_bt_2694(self._decoy_bank_account_2694(), pid)
        kw = {"bank_account": self.bank_account, "company": self.company}
        self.assertFalse(self.imp._check_existing_payment_transaction({"id": pid}, **kw))
        self._seed_bt_2694(self.bank_account, pid)
        self.assertTrue(self.imp._check_existing_payment_transaction({"id": pid}, **kw))
