# Copyright (c) 2025, Vegan Netwerk Nederland and contributors
# For license information, please see license.txt

"""
Ponto Payment Entry Service

The single creator of ERPNext Payment Entries for Ponto Payment Links.

Called by the webhook handler when a payment link reaches Executed, and by the
Ponto Payment Link controller when a payment is processed from the desk.

Usage:
    from verenigingen.verenigingen_payments.ponto.services.payment_entry_service import (
        create_ponto_payment_entry,
    )

    pe_name = create_ponto_payment_entry(payment_link_doc, invoice_name)
"""

from typing import Optional

import frappe
from frappe import _
from frappe.utils import flt

from verenigingen.verenigingen_payments.ponto.core.submitted_rows import (
    alert_payment_entry_conflict,
    payment_entry_verdict,
)


def link_payment_entry_verdict(payment_link_doc):
    """What is already booked for this Ponto Payment Link (#4711), decided under a row lock.

    The link row is locked FIRST and read as stored (a locking read is a current read, so it
    sees a booking another transaction committed after this one's snapshot): the poll and the
    webhook job both book for one link, and whichever holds the lock decides. Returns
    ``booked`` (the stored link already has its entry; ``entries`` names it), or the shared
    ``payment_entry_verdict`` of the Payment Entries carrying the link's request id (or, for
    entries from an older release, its name) as Reference No: ``none``, ``link``, ``conflict``.
    A match is a submitted Receive entry for the invoice's customer and company, in the link's
    currency, for the link's amount; or for LESS only when the invoice has nothing outstanding
    any more, because the creator books ``min(amount, outstanding)`` and that cap is what then
    explains the smaller figure. A smaller entry while the invoice still owes money (or a zero
    or larger one) is a conflict. If the outstanding amount changed since (a credit note, a
    cancelled payment), a capped entry no longer matches and staff are alerted: the cap cannot be
    reconstructed afterwards. Lock errors (1205/1213) propagate.
    """
    stored = frappe.db.get_value(
        payment_link_doc.doctype, payment_link_doc.name, ["payment_entry"], as_dict=True, for_update=True
    )
    if stored and stored.payment_entry:
        return frappe._dict(action="booked", entries=[stored.payment_entry])
    invoice = payment_link_doc.sales_invoice and frappe.db.get_value(
        "Sales Invoice",
        payment_link_doc.sales_invoice,
        ["customer", "company", "outstanding_amount"],
        as_dict=True,
    )
    references = [r for r in (payment_link_doc.ponto_request_id, payment_link_doc.name) if r]
    if not invoice or not references:
        return frappe._dict(action="none", entries=[])
    expected = {
        "party_type": "Customer",
        "party": invoice.customer,
        "payment_type": "Receive",
        "company": invoice.company,
        "paid_to_account_currency": payment_link_doc.currency,
    }
    settled = flt(invoice.outstanding_amount) <= 0
    if not settled:
        expected["paid_amount"] = payment_link_doc.amount
    return payment_entry_verdict(
        references, expected, "link", max_amount=payment_link_doc.amount if settled else None
    )


def alert_if_link_executed_blocked(payment_link_doc) -> bool:
    """Ponto says EXECUTED but the booking must not go ahead: True when the caller must leave
    the link as it is (#4711).

    ``booked``: nothing to do. ``conflict`` (a draft, several, or a differing entry): staff are
    told once (the shared, deduplicated alert) and the caller returns instead of raising, so
    the alert is not rolled back with the caller's savepoint and the next poll does not write
    a new Error Log row.
    """
    verdict = link_payment_entry_verdict(payment_link_doc)
    if verdict.action == "conflict":
        alert_payment_entry_conflict(payment_link_doc, verdict.reason, verdict.entries)
    return verdict.action in ("booked", "conflict")


def create_ponto_payment_entry(payment_link_doc, invoice_name: str) -> Optional[str]:
    """
    Create a Payment Entry for a Ponto payment.

    Args:
        payment_link_doc: Ponto Payment Link document
        invoice_name: Sales Invoice to allocate payment to

    Returns:
        Payment Entry name if created, None otherwise

    Raises:
        Any exception from the Payment Entry creation itself (misconfiguration such
        as no Ponto bank account, or an ERPNext validation failure) - #1362, the
        #1288/#1323 class. A caller (PontoPaymentLink.process_payment_received(),
        webhook_handlers._process_executed_payment()) must see this failure so a
        surrounding transaction boundary (the `atomic_status_transition()` call
        inside refresh_status()/update_status_from_webhook(), or the per-link
        savepoint in webhook_handlers._update_payment_link_status()) can roll
        the "Executed" status write back with it, rather than committing a
        status that says the money was recorded
        when it was not. `frappe.PermissionError` is NOT re-raised only when
        `frappe.session.user == "Guest"`: that is the one already-expected refusal
        (this running inline from a webhook request - see
        process_payment_received()'s docstring and test_guest_cannot_create_the_entry),
        because the async process_executed_payment_job is what actually creates the
        entry for that path, running as the configured webhook user. A PermissionError
        for any OTHER user (in particular that configured webhook user) IS a
        misconfiguration and IS re-raised - #1362 review finding: an unscoped
        PermissionError no-op made a misconfigured service account indistinguishable
        from Guest's expected refusal.
    """
    from frappe.utils import getdate, today

    try:
        # Get invoice document
        invoice_doc = frappe.get_doc("Sales Invoice", invoice_name)

        # A draft (docstatus 0) does NOT carry outstanding_amount == 0 - it carries its
        # full grand_total (calculate_outstanding_amount runs on every save that is not
        # cancelled). So this must be checked BEFORE the outstanding_amount <= 0 "already
        # paid" branch below, or a draft falls through as a normal unpaid invoice and is
        # handed to the allocator, which ERPNext then refuses at Payment Entry submit
        # time ("... must be submitted", payment_entry.py:725-727). #856/#209.
        if invoice_doc.docstatus != 1:
            frappe.logger().warning(
                f"Sales Invoice {invoice_name} is not submitted (docstatus: "
                f"{invoice_doc.docstatus}) - refusing to allocate a payment, needs manual review"
            )
            return None

        if invoice_doc.outstanding_amount <= 0:
            frappe.logger().info(
                f"Sales Invoice {invoice_name} already paid (outstanding: {invoice_doc.outstanding_amount})"
            )
            return None

        # Get settings
        settings = frappe.get_single("Verenigingen Settings")
        company = invoice_doc.company or settings.company

        # Get Ponto bank account from settings. ponto_bank_account_parent lives
        # on Verenigingen Payments Settings.
        from verenigingen.utils.settings_utils import get_payments_settings

        ponto_bank_account = getattr(get_payments_settings(), "ponto_bank_account_parent", None)
        # The setting is labelled "Ponto Bank Account Parent Group" and is described as
        # the group under which Ponto accounts are created, so it is a GROUP account.
        # Nothing on the way in rejects one: get_default_bank_cash_account()
        # (erpnext journal_entry.py) skips its default-resolution block entirely when
        # handed an explicit `account` and no mode_of_payment - which is this path, since
        # get_bank_cash_account passes the SALES INVOICE's mode_of_payment, not the
        # Payment Entry's - and returns that account's currency and type without ever
        # checking is_group, company or account_type. It then becomes paid_to. The group
        # is not refused until GLEntry.validate ("Account ... is a group account") -
        # i.e. inside on_submit, after the Payment Entry row already exists. Fall
        # through to the non-group lookups below instead.
        if ponto_bank_account and frappe.get_cached_value("Account", ponto_bank_account, "is_group"):
            frappe.logger().warning(
                f"ponto_bank_account_parent ({ponto_bank_account}) is a group account and "
                "cannot receive a payment; falling back to a concrete Ponto account"
            )
            ponto_bank_account = None
        if not ponto_bank_account:
            # Try to find a Ponto account. `frappe.db.get_value` with no `order_by`
            # defaults to `creation DESC`, so with more than one non-group match this
            # would silently pick whichever was created most recently, with no signal
            # an operator could see (#1434). Refuse instead of guessing, and name the
            # setting that resolves it - do NOT fall through to the company default
            # below either, which would just be another arbitrary pick.
            #
            # `disabled: 0` excludes accounts that can never actually receive a
            # posting: ERPNext refuses to create GL entries against a disabled
            # Account at all (general_ledger.validate_disabled_accounts), so a
            # disabled `%Ponto%` account - e.g. an old clearing account left
            # behind after a re-configuration - is not a real candidate and must
            # not force a refusal that blocks the one genuinely usable match.
            ponto_accounts = frappe.get_all(
                "Account",
                filters={
                    "company": company,
                    "account_name": ["like", "%Ponto%"],
                    "is_group": 0,
                    "disabled": 0,
                },
                pluck="name",
            )
            if len(ponto_accounts) > 1:
                frappe.throw(
                    _(
                        "Multiple Ponto bank accounts match '%Ponto%' for company {0}: {1}. "
                        "Set Verenigingen Payments Settings.ponto_bank_account_parent to the "
                        "correct one before this payment can be recorded."
                    ).format(company, ", ".join(ponto_accounts)),
                    title=_("Ambiguous Ponto Bank Account"),
                )
            ponto_bank_account = ponto_accounts[0] if ponto_accounts else None
        if not ponto_bank_account:
            ponto_bank_account = frappe.get_cached_value("Company", company, "default_bank_account")

        if not ponto_bank_account:
            # Misconfiguration, not a legitimate no-op: the bank has confirmed the
            # money moved (status is or is about to become "Executed"), and there is
            # nowhere configured to post it. Must raise so the caller's transaction
            # boundary rolls the status write back instead of committing "Executed"
            # with no Payment Entry and no signal that anything is wrong (#1362).
            frappe.throw(
                _(
                    "No Ponto bank account is configured for company {0}. Set "
                    "Verenigingen Payments Settings.ponto_bank_account_parent, create an "
                    "Account named containing 'Ponto', or set the company's default bank "
                    "account before this payment can be recorded."
                ).format(company),
                title=_("Ponto Bank Account Not Configured"),
            )

        # Calculate allocation amount. Capped at what the invoice still owes: ERPNext
        # rejects a reference allocating more than the outstanding amount.
        amount = flt(payment_link_doc.amount)
        allocation_amount = min(amount, flt(invoice_doc.outstanding_amount))

        # Delegate to PaymentEntryCreationService so this path shares one payment-entry
        # contract with the rest of the app. The service sets custom_remarks alongside
        # the remarks text, without which Payment Entry.validate() regenerates the field
        # and the payment-link reference below never reaches the saved document.
        from decimal import Decimal

        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        payment_entry = payment_entry_service.create_payment_entry_from_invoice(
            invoice_name=invoice_name,
            amount=Decimal(str(allocation_amount)),
            posting_date=getdate(today()),
            reference_no=payment_link_doc.ponto_request_id or payment_link_doc.name,
            reference_date=getdate(today()),
            mode_of_payment="Bank Transfer",
            bank_account=ponto_bank_account,
            remarks=(
                f"Ponto payment via payment link {payment_link_doc.name}. "
                f"Description: {payment_link_doc.description or 'N/A'}"
            ),
            custom_fields=({"custom_member": payment_link_doc.member} if payment_link_doc.member else None),
        )

        frappe.logger().info(
            f"Created Payment Entry {payment_entry.name} for Ponto Payment Link {payment_link_doc.name} "
            f"(amount: {allocation_amount}, invoice: {invoice_name})"
        )

        return payment_entry.name

    except frappe.PermissionError:
        if frappe.session.user == "Guest":
            # Legitimate no-op, not a misconfiguration: reached inline as Guest when
            # this runs synchronously inside the webhook request (see
            # PontoPaymentLink.process_payment_received()'s docstring). The real
            # creation for that path happens via the async
            # process_executed_payment_job, running as the configured webhook user.
            # test_guest_cannot_create_the_entry pins this.
            frappe.logger().warning(
                f"Ponto Payment Entry creation refused by permissions for {payment_link_doc.name} (Guest)"
            )
            return None
        # Any OTHER user lacking permission - in particular the configured webhook
        # user the async process_executed_payment_job runs as - is a genuine
        # misconfiguration, not an expected no-op (#1362 review finding). Scoping
        # the no-op to Guest specifically matters: without it, a webhook user whose
        # role lost "create Payment Entry" would silently return None forever
        # (Executed, no PE, no Error Log, only a warning-level log dropped at
        # production log level - see CLAUDE.md's "Known traps"), indistinguishable
        # from Guest's expected refusal.
        frappe.logger().error(
            f"Ponto Payment Entry creation refused by permissions for {payment_link_doc.name} "
            f"(user: {frappe.session.user})"
        )
        frappe.log_error(
            title=f"Ponto Payment Entry creation failed: {payment_link_doc.name}",
            message=f"Permission denied for user {frappe.session.user}",
        )
        raise
    except Exception as e:
        # Everything else is a genuine failure (misconfiguration or an ERPNext
        # validation error) and must not be swallowed - #1362, the #1288/#1323 class.
        # log_error() is written before the caller's transaction boundary rolls back
        # (Error Log is MyISAM and non-transactional, so it survives), and the raise
        # is what lets that boundary actually roll the status write back.
        frappe.logger().error(f"Failed to create Payment Entry for {payment_link_doc.name}: {e}")
        frappe.log_error(
            title=f"Ponto Payment Entry creation failed: {payment_link_doc.name}",
            message=str(e),
        )
        raise
