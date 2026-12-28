"""#3727: a batch whose Payment Entries all stayed DRAFT (the reconciling user cannot submit
Payment Entry) must not be recorded as "Fully Reconciled".

Real flow: a non-admin Accounts User drives ``create_reconciliation``; submit is removed by a
test-owned Custom DocPerm set that COPIES every standard Payment Entry permission and clears
only ``submit`` (any Custom DocPerm row replaces the whole standard set for the doctype).
No fault is injected in the all-draft test. The partly-draft test lets the FIRST entry be
created as Administrator (a wrapper around the service call that switches user for that one
call) so one entry is genuinely submitted. Rows roll back with the test; ``frappe.get_meta``
is pinned to a Meta built from them so the shared meta cache cannot drop the grant.
"""

from unittest.mock import patch

import frappe
from frappe.utils import flt, today

from verenigingen.tests.payment.test_bank_transaction_reconciliation import BTRBase

_SKIP_KEYS = ("name", "owner", "creation", "modified", "modified_by", "parent", "idx", "docstatus")


class TestBatchDraftPaymentEntries3727(BTRBase):
    def tearDown(self):
        frappe.set_user("Administrator")
        super().tearDown()

    def _make_accounts_user_3727(self):
        user = frappe.new_doc("User")
        user.email = f"btr3727-{frappe.generate_hash(length=10)}@example.com"
        user.first_name = "BTR3727"
        user.send_welcome_email = 0
        user.enabled = 1
        user.append("roles", {"role": "Accounts User"})
        user.insert(ignore_permissions=True)
        return user.name

    def _grant_pe_without_submit_3727(self):
        """Replace Payment Entry's permission set by a copy of the standard one minus submit."""
        from frappe.model.meta import load_meta

        # A Custom DocPerm row replaces the WHOLE standard set for the doctype, and this site
        # may already carry some (the shipped set for other roles). Reuse the effective set:
        # clear submit on every existing row, or copy the standard rows when there are none.
        existing = frappe.get_all("Custom DocPerm", filters={"parent": "Payment Entry"}, pluck="name")
        if existing:
            for name in existing:
                frappe.db.set_value("Custom DocPerm", name, "submit", 0)
        else:
            standard = frappe.get_all("DocPerm", filters={"parent": "Payment Entry"}, fields=["*"])
            self.assertTrue(standard, "control: Payment Entry ships standard permissions")
            for row in standard:
                custom = frappe.new_doc("Custom DocPerm")
                for key, value in row.items():
                    if key not in _SKIP_KEYS:
                        custom.set(key, value)
                custom.parent = "Payment Entry"
                custom.submit = 0
                custom.insert(ignore_permissions=True)
        meta = load_meta("Payment Entry")
        self.assertTrue(any(p.role == "Accounts User" for p in meta.permissions))
        self.assertFalse(any(p.get("submit") for p in meta.permissions), "no role may submit now")
        # The grant is rolled back with the test, but the Meta cache is not: a Meta built while
        # submit was cleared stays cached for every later class in the process (#4786: the Ponto
        # end-to-end test then ran as a webhook user that "cannot submit"). Cleanups run after
        # tearDown's rollback, so the rebuilt Meta reads the restored rows.
        self.addCleanup(frappe.clear_cache, doctype="Payment Entry")
        real_get_meta = frappe.get_meta
        return patch(
            "frappe.get_meta",
            lambda doctype, *a, **k: meta if doctype == "Payment Entry" else real_get_meta(doctype, *a, **k),
        )

    def _reconcile_as_user_3727(self, user, bt, match, wrapper=None):
        """Drive ``create_reconciliation`` as ``user``; always restore Administrator."""
        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        frappe.set_user(user)
        try:
            if wrapper is None:
                return self.mgr.create_reconciliation(self._txn_dict(bt), match)
            with patch.object(payment_entry_service, "create_payment_entry_from_invoice", wrapper):
                return self.mgr.create_reconciliation(self._txn_dict(bt), match)
        finally:
            frappe.set_user("Administrator")

    def _batch_fixture_3727(self, amounts):
        items = [
            self._make_member_with_invoice(first_name=f"T3727_{i}", grand_total=amount)
            for i, amount in enumerate(amounts)
        ]
        batch = self._make_batch(items, row_status="Successful")
        bt = self._make_bank_transaction(deposit=sum(amounts), date=today())
        match = {"type": "batch", "reference": batch.name, "confidence": 1.0, "match_reason": "t3727"}
        return bt, match, self._make_accounts_user_3727()

    def _pes_3727(self, bt):
        return frappe.get_all(
            "Payment Entry", filters={"custom_bank_transaction": bt.name}, fields=["name", "docstatus"]
        )

    def _comments_3727(self, bt):
        return [
            c.content
            for c in frappe.get_all(
                "Comment",
                filters={"reference_doctype": "Bank Transaction", "reference_name": bt.name},
                fields=["content"],
            )
        ]

    def test_releasing_the_grant_leaves_payment_entry_submittable_in_the_meta_cache_4786(self):
        """After the grant is rolled back and its cleanups ran, the CACHED Meta (what every
        later class's has_permission reads) must carry submit again."""
        bt, match, user = self._batch_fixture_3727([30.0, 20.0])
        with self._grant_pe_without_submit_3727():
            self._reconcile_as_user_3727(user, bt, match)
        # Every test reads Payment Entry back here, after the grant's patch ended: that read
        # builds the real Meta from the still-uncommitted submit-less rows and caches it.
        self._pes_3727(bt)
        frappe.db.rollback()  # what tearDown does before the cleanups
        self.doCleanups()
        permissions = frappe.get_meta("Payment Entry").permissions
        self.assertTrue(
            any(p.get("submit") for p in permissions),
            f"a cached Payment Entry Meta without submit leaks into later classes: {permissions}",
        )

    def test_all_draft_batch_is_not_fully_reconciled(self):
        bt, match, user = self._batch_fixture_3727([30.0, 20.0])
        with self._grant_pe_without_submit_3727():
            result = self._reconcile_as_user_3727(user, bt, match)
        pes = self._pes_3727(bt)
        self.assertEqual([p.docstatus for p in pes], [0, 0], "control: both entries stayed DRAFT")
        self.assertFalse(result)
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Reconciliation Failed")
        self.assertEqual(flt(bt.allocated_amount), 0.0)
        texts = self._comments_3727(bt)
        self.assertTrue(any("left as DRAFT" in t and pes[0].name in t for t in texts), texts)

    def test_partly_draft_batch_is_not_fully_reconciled(self):
        """One entry submitted, one left DRAFT: the draft must not be counted to close the gap."""
        bt, match, user = self._batch_fixture_3727([30.0, 20.0])
        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        real = payment_entry_service.create_payment_entry_from_invoice
        calls = []

        def first_as_admin(*args, **kwargs):
            calls.append(1)
            if len(calls) > 1:
                return real(*args, **kwargs)
            frappe.set_user("Administrator")
            try:
                return real(*args, **kwargs)
            finally:
                frappe.set_user(user)

        with self._grant_pe_without_submit_3727():
            result = self._reconcile_as_user_3727(user, bt, match, wrapper=first_as_admin)
        pes = self._pes_3727(bt)
        self.assertEqual(sorted(p.docstatus for p in pes), [0, 1], "control: one of each")
        self.assertFalse(result)
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Reconciliation Failed")
        submitted = [p for p in pes if p.docstatus == 1][0]
        self.assertEqual(
            flt(bt.allocated_amount),
            flt(frappe.db.get_value("Payment Entry", submitted.name, "received_amount")),
        )

    def test_control_submitting_user_still_fully_reconciles(self):
        bt, match, _user = self._batch_fixture_3727([30.0, 20.0])
        self.assertTrue(self.mgr.create_reconciliation(self._txn_dict(bt), match))
        self.assertEqual([p.docstatus for p in self._pes_3727(bt)], [1, 1])
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Fully Reconciled")
