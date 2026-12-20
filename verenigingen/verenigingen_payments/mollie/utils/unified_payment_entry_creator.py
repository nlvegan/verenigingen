"""
Unified Payment Entry Creator

This module provides a single, consistent way to create Payment Entries for both
regular payments and refunds, ensuring proper idempotency and preventing duplicates.

Replaces the separate refund processing logic with unified logic that reuses
the main payment processing patterns.
"""

from typing import Any, Optional

import frappe
from frappe.utils import flt, getdate

from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, insert_and_submit_atomically
from verenigingen.verenigingen_payments.utils.mollie_idempotency_key import (
    FIELDNAME as IDEMPOTENCY_KEY_FIELD,
    refuse_staff_cancelled_forward_payment,
)
from verenigingen.verenigingen_payments.utils.timezone_utils import mollie_timestamp_to_local_date


def create_unified_payment_entry(
    donation_doc,
    mollie_payment_id: str,
    amount: float,
    payment_type: str = "Receive",
    reference_suffix: str = "",
    refund_date: Optional[str] = None,
    description: str = "",
    forward_payment_entry: Optional[str] = None,
) -> Optional[Any]:
    """
    Create a Payment Entry using unified logic for both payments and refunds.

    Args:
        donation_doc: Donation document
        mollie_payment_id: Mollie payment ID (e.g., tr_xxxxx)
        amount: Payment amount (positive for payments, positive for refunds too)
        payment_type: "Receive" for payments, "Pay" for refunds
        reference_suffix: Suffix for reference_no (e.g., "_refund_re_xxxxx")
        refund_date: Date for refunds (if None, uses today)
        description: Additional description for remarks
        forward_payment_entry: For a reversal ("Pay"): the forward Payment Entry being reversed.
            Its own accounts and company are used instead of today's settings (#4353).

    Returns:
        Payment Entry document or None if failed
    """
    try:
        # Get the customer from donor (reuse logic from main payment processing)
        donor_doc = frappe.get_doc("Donor", donation_doc.donor)
        customer = donor_doc.customer

        if not customer:
            frappe.logger().info(f"🔄 No customer linked to donor {donation_doc.donor}, creating one...")
            # Auto-create customer from donor
            customer = donor_doc.get_or_create_customer()
            if not customer:
                frappe.logger().error(f"❌ Failed to create customer for donor {donation_doc.donor}")
                return None
            frappe.logger().info(f"✅ Created customer {customer} for donor {donation_doc.donor}")

        # Build reference number with suffix for refunds
        reference_no = mollie_payment_id + reference_suffix

        # A reversal may already have been booked as a DIFFERENT artefact under this
        # same key -- the payment-webhook sweep books Bank Transaction + Journal
        # Entry, this route books a Payment Entry. The check below only ever looked
        # at Payment Entry, so a refund already booked as a Journal Entry was booked
        # a second time here (#370). Only reversals are affected: a forward payment
        # is not booked by two routes.
        if payment_type == "Pay":
            from .reversal_idempotency import find_booked_reversal

            already = find_booked_reversal(reference_no, flt(amount))
            if already:
                frappe.logger().info(
                    f"⚠️ Reversal {reference_no} already booked as {already[0]} {already[1]} - not booking again"
                )
                return None

        # Check if Payment Entry already exists (UNIFIED IDEMPOTENCY)
        existing_filters = {"payment_type": payment_type, "reference_no": reference_no, "party": customer}
        # A cancelled entry is not "already exists" for either direction: a submit that
        # failed after docstatus 1 was written is cancelled by
        # _discard_unposted_payment_entry, and the retry must book anew rather than be
        # handed that cancelled entry (#2384 reversals, #2406 forward payments).
        existing_filters["docstatus"] = ["!=", 2]
        if payment_type == "Pay":
            # A reversal draft is a submit that failed and whose discard failed too (#2384).
            # Retry the discard, then only a submitted entry counts (#2609): handing the
            # draft back reported "booked" for a refund nobody posted.
            _discard_stranded_reversal_drafts(reference_no, customer)
            if _report_staff_draft_holding_key(reference_no, customer):
                return None
            existing_filters["docstatus"] = 1
        existing_pe = frappe.db.get_value("Payment Entry", existing_filters, "name")
        if not existing_pe:
            if payment_type == "Pay":
                _free_cancelled_reversal_keys(reference_no, customer)
            elif refuse_staff_cancelled_forward_payment(reference_no, amount, "the unified creator"):
                # A cancelled forward entry is never re-booked, a cancelled reversal is (#2406, #2384)
                return None

        if existing_pe:
            frappe.logger().info(f"⚠️ Payment Entry already exists: {existing_pe}")
            return frappe.get_doc("Payment Entry", existing_pe)

        if forward_payment_entry:
            company, donation_account, bank_account = _accounts_of_forward_payment_entry(
                forward_payment_entry
            )
            if not (company and donation_account and bank_account):
                # Refuse rather than fall back to settings (#4353). The webhook then reports an error
                # (Mollie redelivers); the sweep records an error result for the refund.
                frappe.log_error(
                    title="Mollie Reversal Forward Payment Entry Unreadable",
                    message=f"Reversal {reference_no} of payment {mollie_payment_id} not booked: forward "
                    f"Payment Entry {forward_payment_entry} is missing or has no company, paid_from or "
                    f"paid_to.",
                )
                return None
        else:
            company, donation_account, bank_account = _accounts_from_current_settings()

        # Validate required accounts
        if not donation_account or not bank_account:
            frappe.logger().error(f"❌ Missing accounts - donation: {donation_account}, bank: {bank_account}")
            return None

        # Get customer display name
        customer_doc = frappe.get_doc("Customer", customer)
        display_name = customer_doc.customer_name or donor_doc.donor_name or "Unknown"

        # Set cost center using shared resolver
        from verenigingen.verenigingen_payments.mollie.services.shared import get_cost_center_for_donation

        cost_center = get_cost_center_for_donation(donation_doc, company)

        # Set accounts based on payment type
        if payment_type == "Receive":
            # Regular payment: money flows FROM receivable TO bank
            paid_from = donation_account
            paid_to = bank_account
            mode_of_payment = "Mollie"
            base_title = f"{display_name} - {donation_doc.name}"
            base_remarks = f"Payment for {donation_doc.name} via Mollie - {donor_doc.donor_name}"
        else:
            # Refund: money flows FROM bank TO receivable (reverse direction)
            paid_from = bank_account
            paid_to = donation_account
            mode_of_payment = "Mollie Refund"
            base_title = f"REFUND {display_name} - {donation_doc.name}"
            base_remarks = f"Refund for {donation_doc.name} via Mollie - {donor_doc.donor_name}"

        # Add description if provided
        if description:
            base_remarks += f" - {description}"

        # Use refund date or today for both posting and reference dates
        # A raw Mollie UTC timestamp becomes the site-local day (#2162).
        transaction_date = mollie_timestamp_to_local_date(refund_date) or getdate()

        # Determine reversal type and original payment ID for custom fields
        reversal_type_value = None
        original_payment_id = None

        if payment_type == "Pay" and reference_suffix:
            # This is a reversal - extract type from suffix
            if "_refund_" in reference_suffix:
                reversal_type_value = "Refund"
                original_payment_id = mollie_payment_id
            elif "_chargeback_" in reference_suffix:
                reversal_type_value = "Chargeback"
                original_payment_id = mollie_payment_id

        # Create Payment Entry using unified pattern
        pe = frappe.get_doc(
            {
                "doctype": "Payment Entry",
                "payment_type": payment_type,
                "posting_date": transaction_date,  # CRITICAL: Set posting date to actual transaction date
                "party_type": "Customer",
                "party": customer,
                "paid_amount": flt(amount),
                "received_amount": flt(amount),
                "reference_no": reference_no,
                "reference_date": transaction_date,
                "company": company,
                "paid_from": paid_from,
                "paid_to": paid_to,
                "mode_of_payment": mode_of_payment,
                "cost_center": cost_center,
                "title": base_title,
                "remarks": base_remarks,
                "custom_remarks": 1,  # else ERPNext's set_remarks regenerates it on validate (#3088)
                # Custom fields for reversal tracking
                "custom_reversal_type": reversal_type_value,
                "custom_original_payment_id": original_payment_id,
                # Hidden, read-only, no_copy: how a redelivery tells this draft from a staff one (#3253)
                "custom_mollie_reversal_booker_draft": 1 if payment_type == "Pay" else 0,
            }
        )

        # Insert and submit using proper webhook user permissions
        if payment_type == "Receive":
            # One unit: a failed submit leaves no row, so no CANCELLED row either. A cancelled
            # forward row now means "staff cancelled it" and a redelivery is refused (#2406).
            insert_and_submit_atomically(pe)
        else:
            pe.insert()
            try:
                pe.submit()
            except Exception as submit_error:
                _discard_unposted_payment_entry(pe.name, str(submit_error))
                raise

        frappe.logger().info(f"✅ Created {payment_type} Payment Entry: {pe.name}")
        return pe

    except NON_RESUMABLE_DB_ERRORS:
        # A 1213/1205 is not "not booked": the server has thrown the transaction away (1213) or
        # half-applied it (1205). None would read as a business refusal, and the caller would carry
        # on over that state. The Pay path's discard above has already run (a no-op after a 1213).
        # The transaction owner decides what happens next (#4123).
        raise
    except Exception as e:
        frappe.logger().error(f"❌ Failed to create {payment_type} Payment Entry: {str(e)}")
        frappe.log_error(
            title="Unified Payment Entry Creation",
            message=f"Unified Payment Entry creation failed for {donation_doc.name}: {str(e)}",
        )
        return None


def _accounts_from_current_settings():
    """(company, donation receivable, Mollie bank) resolved from the configuration as it is NOW."""
    # Get company and accounts (reuse logic from main payment processing)
    settings = frappe.get_single("Verenigingen Settings")
    company = settings.company or frappe.defaults.get_global_default("company")

    # Get donation receivable account
    donation_account = settings.donation_receivable_account
    if not donation_account:
        donation_account = frappe.get_value("Company", company, "default_receivable_account")

    # Get bank account (Mollie) from the canonical config source, then fall
    # back to a "Mollie" named account, then the company default.
    # mollie_bank_account was migrated off Verenigingen Settings (patch v2_1)
    # to Mollie Settings, so reading it from `settings` here always returned
    # None and silently ignored a configured account.
    from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

    bank_account = get_mollie_config().get_settings().get("mollie_bank_account")
    if not bank_account:
        bank_account = frappe.get_value("Account", {"company": company, "account_name": "Mollie"}, "name")
    if not bank_account:
        bank_account = frappe.get_value("Company", company, "default_bank_account")
    return company, donation_account, bank_account


def _accounts_of_forward_payment_entry(forward_payment_entry: str):
    """(company, receivable, bank) the forward "Receive" entry itself posted to (#4353).

    A "Receive" entry debits ``paid_to`` (the bank) and credits ``paid_from`` (the receivable), so a
    reversal must credit ``paid_to`` and debit ``paid_from``. Re-resolving them from settings would
    credit a different bank account than the forward payment debited if the configuration moved in
    between (maintainer ruling 2026-12-17). Missing entry -> all None: the caller's account guard
    refuses the booking rather than falling back to settings.
    """
    forward = frappe.db.get_value(
        "Payment Entry", forward_payment_entry, ["company", "paid_from", "paid_to"], as_dict=True
    )
    if not forward:
        return None, None, None
    return forward.company, forward.paid_from, forward.paid_to


def _discard_stranded_reversal_drafts(reference_no: str, customer: str) -> None:
    """Retry the discard of draft reversal Payment Entries under this key (#2609).

    A draft also keeps ``custom_mollie_idempotency_key`` (unique), so without this the
    rebooking's insert would collide. A draft that still cannot be discarded is reported
    by ``_discard_unposted_payment_entry``.

    Only drafts this creator wrote are discarded (#3253). The idempotency key cannot tell them
    from a staff member's own draft (the Payment Entry ``validate`` hook derives it from
    (reference_no, payment_type, party) for every Mollie-style reference), and
    ``custom_reversal_type`` is a staff-editable Select. ``custom_mollie_reversal_booker_draft``
    is hidden, read-only and no_copy, and only this creator sets it.
    """
    for name in frappe.get_all(
        "Payment Entry",
        filters={
            "payment_type": "Pay",
            "reference_no": reference_no,
            "party": customer,
            "docstatus": 0,
            "custom_mollie_reversal_booker_draft": 1,
        },
        pluck="name",
    ):
        _discard_unposted_payment_entry(name, "stranded draft found on redelivery")


def _report_staff_draft_holding_key(reference_no: str, customer: str) -> bool:
    """True, after logging it, when a draft this creator did not write holds the reversal's key (#3253).

    The draft keeps the unique idempotency key, so the booking's insert would fail with a bare
    IntegrityError. Name the draft so staff know to delete or submit it; the next redelivery
    then books.
    """
    staff_drafts = frappe.get_all(
        "Payment Entry",
        filters={
            "payment_type": "Pay",
            "reference_no": reference_no,
            "party": customer,
            "docstatus": 0,
            "custom_mollie_reversal_booker_draft": 0,
        },
        pluck="name",
    )
    if not staff_drafts:
        return False
    frappe.log_error(
        title="Mollie Reversal Blocked By Draft Payment Entry",
        message=f"Reversal {reference_no} was not booked: draft Payment Entry {', '.join(staff_drafts)} "
        f"already uses this reference for the same customer. Delete it or submit it; the next "
        f"redelivery or manual booking then proceeds.",
    )
    return True


def _free_cancelled_reversal_keys(reference_no: str, customer: str) -> None:
    """Release the unique idempotency key held by a cancelled reversal PE (#2384).

    A cancelled reversal frees its key for rebooking (``find_booked_reversal``), but
    the cancelled row keeps ``custom_mollie_idempotency_key``, a unique index, so the
    rebooking's insert would collide. The cancelled row stays as the audit record.
    """
    for name in frappe.get_all(
        "Payment Entry",
        # docstatus 2 only: keeps a live key safe if a future caller reaches this helper
        # without the upstream find_booked_reversal/existing_pe guards.
        filters={"payment_type": "Pay", "reference_no": reference_no, "party": customer, "docstatus": 2},
        pluck="name",
    ):
        frappe.db.set_value("Payment Entry", name, IDEMPOTENCY_KEY_FIELD, None, update_modified=False)


def _discard_unposted_payment_entry(payment_entry_name: str, error_message: str) -> None:
    """Free the reference key held by a Payment Entry whose submit failed (#2384).

    An entry left behind holds the reversal's unique key. A redelivery retries the discard
    (``_discard_stranded_reversal_drafts``, #2609), and ``find_booked_reversal`` no longer
    counts a draft, but a live (docstatus 1) one still reads as "already booked". Where the row ends up depends on
    where submit raised: ``validate``/``before_submit`` leave a draft (0), while
    ``on_submit`` (the GL post) fails AFTER ``docstatus = 1`` was written, with the
    ledger not posted -- the same shape ``discard_unposted_journal_entry`` documents.
    A draft cannot be cancelled, so it is deleted; a written-as-submitted one is
    cancelled, which is auditable. Both free the key.

    A cancelled row still holds ``custom_mollie_idempotency_key`` (a unique index, kept
    for cancelled rows on purpose), which would make the retry's insert fail on
    ``IntegrityError`` -- so the failed attempt's key is cleared once it is cancelled.
    """
    try:
        docstatus = frappe.db.get_value("Payment Entry", payment_entry_name, "docstatus")
        if docstatus == 0:
            frappe.delete_doc("Payment Entry", payment_entry_name, force=True)
        elif docstatus == 1:
            frappe.get_doc("Payment Entry", payment_entry_name).cancel()
    except Exception as cleanup_error:  # failed-write-ok: reported-elsewhere
        frappe.log_error(
            title="Mollie Payment Entry Discard Failed",
            message=f"Could not discard unposted Payment Entry {payment_entry_name}: {cleanup_error}",
        )

    # Re-read: cancel()/delete can raise yet still have changed the row.
    docstatus = frappe.db.get_value("Payment Entry", payment_entry_name, "docstatus")
    if docstatus == 2:
        frappe.db.set_value(
            "Payment Entry", payment_entry_name, IDEMPOTENCY_KEY_FIELD, None, update_modified=False
        )
    if docstatus is not None and docstatus != 2:
        frappe.log_error(
            title="Mollie Payment Entry Still Claims Its Key",
            message=f"Unposted Payment Entry {payment_entry_name} (submit failed: {error_message}) is at "
            f"docstatus={docstatus} and still claims its reference. Redeliveries will report it as "
            f"already booked. Cancel or delete it by hand.",
        )


def create_refund_payment_entry(
    donation_doc,
    mollie_payment_id: str,
    refund_id: str,
    refund_amount: float,
    refund_date: Optional[str] = None,
) -> Optional[Any]:
    """
    Create a refund Payment Entry using unified logic.

    This is a convenience wrapper around create_unified_payment_entry
    specifically for refunds.
    """
    return create_unified_payment_entry(
        donation_doc=donation_doc,
        mollie_payment_id=mollie_payment_id,
        amount=refund_amount,
        payment_type="Pay",
        reference_suffix=f"_refund_{refund_id}",
        refund_date=refund_date,
        description=f"Refund {refund_id} of €{refund_amount:.2f}",
    )
