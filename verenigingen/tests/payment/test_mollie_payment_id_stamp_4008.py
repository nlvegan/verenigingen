"""One place stamps `custom_mollie_payment_id` on a Mollie-booked Payment Entry (#4008).

The settlement import dedupes on that field; the webhook writers set `reference_no` only. The
dues writer is driven through the real webhook in `test_mollie_sales_invoice_payment_2244`.
Here: the hook's scope (forward `tr_` Receive entries, never a reversal or a foreign reference),
that it is registered, that a real insert persists it, and the backfill patch.

Probe shortcut (stated): the backfill test blanks the field with raw SQL to stand in for an entry
booked before the fix.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.utils.mollie_idempotency_key import (
    is_forward_mollie_payment_reference,
    set_payment_entry_mollie_payment_id,
)

HOOK = (
    "verenigingen.verenigingen_payments.utils.mollie_idempotency_key.set_payment_entry_mollie_payment_id"
)
PATCH = "verenigingen.patches.v2_2.backfill_mollie_payment_id_on_webhook_entries_4008"


def _pe_4008(reference_no, payment_type="Receive", **extra):
    return frappe.get_doc(
        {"doctype": "Payment Entry", "reference_no": reference_no, "payment_type": payment_type, **extra}
    )


class TestMolliePaymentIdStamp4008(EnhancedTestCase):
    def test_the_hook_is_registered_on_payment_entry_validate(self):
        hooks = frappe.get_hooks("doc_events")["Payment Entry"]
        self.assertIn(HOOK, hooks["validate"])

    def test_a_forward_mollie_receive_entry_is_stamped_with_its_reference(self):
        doc = _pe_4008("tr_Abc123XyZ")
        set_payment_entry_mollie_payment_id(doc)
        self.assertEqual(doc.custom_mollie_payment_id, "tr_Abc123XyZ")

    def test_no_other_reference_or_direction_is_stamped(self):
        # Each is a real shape this app writes: a refund and a chargeback (Pay, suffixed), a
        # Receive row that still carries a suffix, a refund id alone, a Pay entry on a bare
        # payment id, and references that are not Mollie's at all.
        for reference_no, payment_type in (
            ("tr_Abc123XyZ_refund_re_Q1", "Pay"),
            ("tr_Abc123XyZ_chargeback_chb_Q1", "Pay"),
            ("tr_Abc123XyZ_refund_re_Q1", "Receive"),
            ("re_Q1", "Receive"),
            ("tr_Abc123XyZ", "Pay"),
            ("BATCH-001", "Receive"),
            ("test_payment_1a2b3c4d", "Receive"),
            ("", "Receive"),
            (None, "Receive"),
        ):
            with self.subTest(reference_no=reference_no, payment_type=payment_type):
                doc = _pe_4008(reference_no, payment_type)
                set_payment_entry_mollie_payment_id(doc)
                self.assertFalse(doc.custom_mollie_payment_id)

    def test_an_id_already_present_is_left_alone(self):
        doc = _pe_4008("tr_Abc123XyZ", custom_mollie_payment_id="tr_Other")
        set_payment_entry_mollie_payment_id(doc)
        self.assertEqual(doc.custom_mollie_payment_id, "tr_Other")

    def test_a_real_insert_persists_the_stamp_and_a_real_refund_row_stays_clear(self):
        forward_id = f"tr_{frappe.generate_hash(length=10)}"
        forward = self.create_test_payment_entry(reference_no=forward_id)
        refund = self.create_test_payment_entry(
            payment_type="Pay", reference_no=f"{forward_id}_refund_re_{frappe.generate_hash(length=6)}"
        )
        foreign = self.create_test_payment_entry(reference_no=f"INV-{frappe.generate_hash(length=8)}")

        stamped = {
            pe.name: frappe.db.get_value("Payment Entry", pe.name, "custom_mollie_payment_id")
            for pe in (forward, refund, foreign)
        }

        self.assertEqual(stamped[forward.name], forward_id)
        self.assertFalse(stamped[refund.name])
        self.assertFalse(stamped[foreign.name])

    def test_predicate_and_the_patch_sql_agree(self):
        from verenigingen.patches.v2_2.backfill_mollie_payment_id_on_webhook_entries_4008 import (
            FORWARD_MOLLIE_REFERENCE_SQL_CONDITION,
        )

        for reference_no in (
            "tr_Abc123XyZ",
            "TR_UPPER",
            "tr_Abc123XyZ_refund_re_Q1",
            "tr_Abc123XyZ_chargeback_chb_Q1",
            "re_Q1",
            "trXnotmollie",
            "BATCH-001",
        ):
            with self.subTest(reference_no=reference_no):
                matched = frappe.db.sql(
                    f"""
                    SELECT CASE WHEN {FORWARD_MOLLIE_REFERENCE_SQL_CONDITION} THEN 1 ELSE 0 END
                    FROM (SELECT {frappe.db.escape(reference_no)} AS reference_no) AS corpus
                    """
                )[0][0]
                self.assertEqual(bool(matched), is_forward_mollie_payment_reference(reference_no, "Receive"))

    def test_the_backfill_stamps_old_submitted_forward_entries_and_nothing_else(self):
        forward_id = f"tr_{frappe.generate_hash(length=10)}"
        old_forward = self.create_test_payment_entry(reference_no=forward_id, submit=True)
        draft = self.create_test_payment_entry(reference_no=f"tr_{frappe.generate_hash(length=10)}")
        refund = self.create_test_payment_entry(
            payment_type="Pay", reference_no=f"{forward_id}_refund_re_{frappe.generate_hash(length=6)}", submit=True
        )
        foreign = self.create_test_payment_entry(reference_no=f"INV-{frappe.generate_hash(length=8)}", submit=True)
        settled = self.create_test_payment_entry(reference_no=f"tr_{frappe.generate_hash(length=10)}", submit=True)
        # Probe shortcut: an entry booked before the fix has no stamp.
        for pe in (old_forward, draft, refund, foreign):
            frappe.db.sql(
                "UPDATE `tabPayment Entry` SET custom_mollie_payment_id = NULL WHERE name = %s", pe.name
            )
        frappe.db.set_value("Payment Entry", settled.name, "custom_mollie_payment_id", "tr_written_by_settlement")

        frappe.get_attr(f"{PATCH}.execute")()

        value = lambda pe: frappe.db.get_value("Payment Entry", pe.name, "custom_mollie_payment_id")  # noqa: E731
        self.assertEqual(value(old_forward), forward_id)
        self.assertFalse(value(draft), "a draft is not a booked payment")
        self.assertFalse(value(refund))
        self.assertFalse(value(foreign))
        self.assertEqual(value(settled), "tr_written_by_settlement")

    def test_the_patch_is_registered(self):
        from frappe.modules import patch_handler

        from verenigingen.setup import patch_fragments

        patch_fragments.install()
        self.assertIn(PATCH, patch_handler.get_patches_from_app("verenigingen"))
