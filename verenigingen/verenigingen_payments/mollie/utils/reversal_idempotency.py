"""
Has this Mollie reversal already been booked -- as ANY artefact?

A refund or chargeback can reach us by more than one route, and the routes book
different doctypes under the *same* reference key:

    payment-webhook sweep   -> Bank Transaction + Journal Entry  (cheque_no)
    refund webhook          -> Payment Entry                     (reference_no)

Each route only ever checked its own doctype, so a refund already booked as a
Journal Entry was booked again as a Payment Entry (#370). The key was never the
problem -- both routes build the identical string. The lookup was.

Note the predicates. This answers "has this reversal been booked?", which is not
the same question as "was the original payment booked?". A draft Journal Entry is
work in flight (it is finished on discovery, #2535); a draft Payment Entry is a
stranded submit and does not count (#2609). A cancelled artefact frees the key. (The forward
"was this payment booked?" predicate is submitted-only, deliberately -- a draft
forward booking is not a payment.)
"""

from typing import Optional, Tuple

import frappe
from frappe.utils import flt

from verenigingen.utils.sql_like import escape_sql_like_wildcards

#: (doctype, field carrying the reversal key)
_REVERSAL_ARTEFACTS = (
    ("Journal Entry", "cheque_no"),
    ("Payment Entry", "reference_no"),
)


#: Appended to a chargeback id for the counter-entry that undoes a reversed chargeback (#638).
COUNTER_SUFFIX = "_reversed"


def has_booked_chargeback(payment_id: str) -> bool:
    """Was any chargeback of this payment booked (as any artefact, not cancelled)?"""
    if not payment_id:
        return False
    prefix = f"{escape_sql_like_wildcards(payment_id)}\\_chargeback\\_%"
    return any(
        frappe.db.exists(doctype, {field: ["like", prefix], "docstatus": ["!=", 2]})
        for doctype, field in _REVERSAL_ARTEFACTS
    )


def build_reversal_key(payment_id: str, reversal_type: str, reversal_id: str) -> str:
    """The one reference string every reversal route must agree on."""
    return f"{payment_id}_{reversal_type}_{reversal_id}"


def total_reversed(payment_id: str) -> float:
    r"""How much of this payment has ALREADY been reversed, as any artefact.

    Every reversal key is ``{payment_id}_{reversal_type}_{reversal_id}``, so this
    is a prefix scan over the same two fields :func:`find_booked_reversal` reads.

    The prefix is escaped because ``_`` and ``%`` are LIKE wildcards and a Mollie
    payment id *contains* an underscore: unescaped, ``tr_abc\_%`` would also
    match reversals of ``trXabc``. MariaDB's default LIKE escape is ``\``.

    Drafts count, cancelled do not. This is deliberately wider than
    :func:`find_booked_reversal` (which counts a draft Payment Entry as not booked,
    #2609). What over-counting costs depends on the caller: the dues guard refuses a
    further reversal (fail-safe, never one above the payment); the donation guard books
    it and flags an over-reversal in the Error Log (#3419), so a stranded draft that is
    then discarded and rebooked raises a false alarm (#3647). Unlike ``find_booked_reversal`` this is a pure read: a
    prefix scan holds no per-reversal amount to check a draft against, so it
    never submits one (#2535).

    Why this exists: the per-delivery "not more than the payment" check is not
    the property anyone means. A refund and a chargeback are different
    ``reversal_type``s, so they get different keys and both book; two reversals
    that each pass a per-delivery check can still sum above the payment. And
    ERPNext will not catch it -- ``journal_entry.validate_reference_doc`` totals
    a Sales Invoice reference by its **credit** column, so a reversal's
    debit-side reference rows total 0.0 and ``validate_invoices``' over-allocation
    guard is skipped entirely (``if total and ...``). Nothing downstream stands
    between a second reversal and a receivable restored above the invoice.
    """
    if not payment_id:
        return 0.0

    escaped = escape_sql_like_wildcards(payment_id)
    prefix = f"{escaped}\\_%"

    amounts = {}
    for doctype, key_field, amount_field in (
        ("Journal Entry", "cheque_no", "total_debit"),
        ("Payment Entry", "reference_no", "paid_amount"),
    ):
        for row in frappe.get_all(
            doctype,
            filters={key_field: ["like", prefix], "docstatus": ["!=", 2]},
            fields=[amount_field, key_field],
        ):
            key = row.get(key_field) or ""
            amounts[key] = amounts.get(key, 0.0) + flt(row.get(amount_field))

    total = 0.0
    for key, amount in amounts.items():
        if not key.endswith(COUNTER_SUFFIX):
            total += amount
        elif key[: -len(COUNTER_SUFFIX)] in amounts:
            # A counter-entry (a chargeback Mollie reversed, #638) gives the amount back -- but only
            # while the chargeback it counters is live. If an operator cancelled that booking and left
            # the counter, subtracting would take the total negative and let a later reversal exceed the
            # payment by that amount (#3419).
            total -= amount

    return flt(total, 2)


def forward_payment_amount(doctype: str, name: str) -> float:
    """What the forward booking took in: the cap a payment's reversals may not exceed (#3419)."""
    field = "paid_amount" if doctype == "Payment Entry" else "total_debit"
    return flt(frappe.db.get_value(doctype, name, field), 2)


def _resolve_draft(reference: str, expected_amount: Optional[float]) -> Optional[str]:
    from verenigingen.verenigingen_payments.services.journal_entry_booking_support import (
        resolve_journal_entry_by_reference,
    )

    return resolve_journal_entry_by_reference(reference, expected_amount)


def _finish_draft_and_ensure_bank_line(reversal_key: str, expected_amount: Optional[float]) -> Optional[str]:
    """:func:`_resolve_draft`, then rebuild the bank line if THIS call posted a stranded draft (#2608).

    The caller sees "booked" and never reaches a creator, so a reversal finished here
    would otherwise keep a withdrawn (cancelled) Bank Transaction. Event-based on purpose:
    only the draft -> posted transition made by this call acts. A live entry that was
    already posted is never touched, because a missing or unlinked bank line there may be
    staff's decision (unreconcile, cancel, a hand-booked line) or a #2754 half-posted
    entry whose ledger completeness is unknown.
    """
    from verenigingen.verenigingen_payments.services.journal_entry_booking_support import (
        ensure_reversal_bank_transaction,
        find_journal_entry_by_reference,
    )

    stranded = find_journal_entry_by_reference(reversal_key)
    was_draft = bool(stranded) and frappe.db.get_value("Journal Entry", stranded, "docstatus") == 0
    existing = _resolve_draft(reversal_key, expected_amount)
    if was_draft and existing and frappe.db.get_value("Journal Entry", existing, "docstatus") == 1:
        ensure_reversal_bank_transaction(existing, reversal_key)
    return existing


def find_booked_reversal(reversal_key: str, expected_amount: Optional[float]) -> Optional[Tuple[str, str]]:
    """Return ``(doctype, name)`` of an existing booking for this key, or None.

    **Not a pure read:** a Journal Entry that is still a draft is finished here
    (submitted; discarded if the submit wrote a docstatus; reported and kept if
    it wrote nothing or its total differs from ``expected_amount``), so "booked"
    never means "a draft nobody will submit" (#2535).

    Checks every artefact a reversal can be booked as, not just the caller's own.
    ``expected_amount`` is REQUIRED, the reversal amount the caller holds; pass
    ``None`` only when it cannot be known, and a draft is then left unsubmitted.
    """
    if not reversal_key:
        return None

    for doctype, field in _REVERSAL_ARTEFACTS:
        if doctype == "Journal Entry":
            existing = _finish_draft_and_ensure_bank_line(reversal_key, expected_amount)
        else:
            # Submitted only: a draft Payment Entry is a submit that failed and whose discard
            # also failed (#2384), so it is a stranded artefact, not a booking (#2609).
            existing = frappe.db.get_value(doctype, {field: reversal_key, "docstatus": 1}, "name")
        if existing:
            return doctype, existing

    return None


# --------------------------------------------------------------------------
# What did the FORWARD payment book?
# --------------------------------------------------------------------------
#
# The reversal path used to ask "is there a Payment Entry for this payment?" and
# treat "no" as "the payment does not exist". Donations book a Journal Entry, so
# that question answered "no" for every donation and the endpoint reported
# "original payment not found" (#370).
#
# It also used to decide the payment's TYPE by re-running PaymentClassifier over
# the Mollie payment object. That is not stable over time: the donation forward
# path overwrites Donor.mollie_subscription_id / mollie_customer_id on every
# webhook, Member.mollie_subscription_id is cleared on cancellation and
# overwritten on re-subscription, and the keyword rule reads editable settings.
# Chargeback windows run months, so a reversal could classify differently from
# the booking it is meant to reverse. What was booked is already a recorded fact;
# read that instead of re-deriving it.

#: More than one type appears to have booked this payment.
AMBIGUOUS = "ambiguous"


def find_booked_payment(payment_id: str) -> Optional[Tuple[str, str, str]]:
    """What did the forward payment book? ``(payment_type, doctype, name)`` or None.

    ``payment_type`` is ``"donation"``, ``"dues"``, or :data:`AMBIGUOUS`.
    ``doctype``/``name`` identify the artefact that booked it.

    Submitted only, deliberately: a draft forward booking is not a payment. This
    is the opposite of :func:`find_booked_reversal`, which counts a draft Journal Entry
    (it finishes it, #2535) but not a draft Payment Entry (#2609).

    **The Donation record decides donation-ness, not the artefact shape.** Today a
    donation books a Journal Entry and dues book a Payment Entry, so it is
    tempting to read the type straight off the doctype -- but donations booked as
    Payment Entries exist (that was the older donation flow, and the refund /
    chargeback integration fixtures still build one). Reading the artefact alone
    misfiles such a donation as dues and reverses it against a membership
    invoice that money never paid. So: ask whether a Donation claims this
    payment, then ask what booked it.
    """
    if not payment_id:
        return None

    donation = frappe.db.get_value("Donation", {"payment_id": payment_id}, "name")
    journal_entry = frappe.db.get_value("Journal Entry", {"cheque_no": payment_id, "docstatus": 1}, "name")
    payment_entry = frappe.db.get_value(
        "Payment Entry",
        {"reference_no": payment_id, "payment_type": "Receive", "docstatus": 1},
        "name",
    )

    # Booked as BOTH is genuinely ambiguous: we cannot tell which one carries the
    # money without guessing, and guessing is how this bug class started. This is
    # checked BEFORE asking whether a Donation exists -- ambiguity is a property of
    # the bookings, not of the Donation. Behind the `if donation:` split it let the
    # no-Donation case fall through to "prefer the Payment Entry, call it dues",
    # which is precisely the behaviour this branch exists to prevent.
    if journal_entry and payment_entry:
        return (AMBIGUOUS, "Journal Entry", journal_entry)

    if donation:
        if journal_entry:
            return ("donation", "Journal Entry", journal_entry)
        if payment_entry:
            return ("donation", "Payment Entry", payment_entry)
        return None

    if payment_entry:
        return ("dues", "Payment Entry", payment_entry)
    if journal_entry:
        # A donation-shaped booking with no Donation behind it. Report it as a
        # donation so the caller hits its orphaned-booking branch and says so,
        # rather than silently treating it as dues.
        return ("donation", "Journal Entry", journal_entry)

    return None
