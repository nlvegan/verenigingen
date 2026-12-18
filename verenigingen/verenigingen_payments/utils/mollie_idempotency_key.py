"""Single home for the Mollie Payment Entry idempotency key (#809, #746).

`unified_payment_entry_creator.py` already refuses to book a second Payment Entry for a
`(payment_type, reference_no, party)` it has seen. That is check-then-act: two concurrent
webhook deliveries both read "no row" and both insert. #746 tried to close the race with a
plain unique index on those three columns, which cannot exist -- this app legitimately
reuses `reference_no` across non-Mollie Payment Entries (invoice numbers, payroll batch
references), 221 duplicate groups / 1084 rows on veg11 as of 2026-09-04.

MariaDB has no partial indexes, so the scope is expressed in the DATA instead: this field
carries a key for Mollie-style references and NULL for everything else, and MariaDB does
not enforce uniqueness across NULLs. `Member.user`, `Volunteer.member` and Payment Entry's
own `eboekhouden_mutation_nr` already rely on exactly that (the last one: a live unique
index with 158 NULLs across 3694 rows).

The constraint MUST be declared as a Custom Field rather than created with raw DDL.
`MariaDBTable.alter()` (frappe/database/mariadb/schema.py:97-126, "logic to drop unique
constraint for fields deleted from a doctype") drops any unique index on a column that
DocType/Custom Field metadata does not declare, treating it as an orphan of a deleted
field -- silently, on essentially every `bench migrate`. That is what killed the
generated-column approach #746 prototyped, and it is why this is a field and not an index.

The key is HASHED because Data is `varchar(140)` and `reference_no` (140) + `party` (140)
+ `payment_type` does not fit. The patch's duplicate report groups by the raw columns, so
nothing is lost diagnostically.
"""

import hashlib

import frappe

from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.utils.payment_services.constants import (
    MOLLIE_LIVE_PAYMENT_PREFIX,
    MOLLIE_LIVE_REFUND_PREFIX,
)

FIELDNAME = "custom_mollie_idempotency_key"

# The reference shapes the Mollie writers produce. `unified_payment_entry_creator.py:56`
# builds `reference_no = mollie_payment_id + reference_suffix`, where the suffix is
# "_refund_<id>" / "_chargeback_<id>" -- so a refund and its original share a payment id
# and are separated only by the suffix and `payment_type`. That is why the key is the
# composite and NOT `custom_mollie_payment_id`, which would reject a legitimate refund
# (stamped on forward entries only, by `set_payment_entry_mollie_payment_id`).
#
# Only the LIVE prefixes are adopted. `constants.py` also declares
# MOLLIE_TEST_PAYMENT_PREFIX = "test_", and pulling that in would be actively harmful
# here: this app's own factory defaults a Payment Entry to `reference_no =
# "test_payment_<hash>"` (tests/fixtures/enhanced_test_factory.py), so a "test_" prefix
# would drag every factory-made row into the guard's scope and make the unique index
# refuse ordinary test fixtures. Whether Mollie ever issues a "test_"-prefixed id is
# unverified -- that constants module has no other consumer in the app, so it is not
# evidence either way.
_MOLLIE_PREFIXES = (MOLLIE_LIVE_PAYMENT_PREFIX, MOLLIE_LIVE_REFUND_PREFIX)
_MOLLIE_INFIXES = ("_refund_", "_chargeback_")

# The SQL half of the same predicate, for the backfill patch. `test_mollie_idempotency_key`
# asserts the two halves agree on a corpus; they are two expressions of one rule and will
# drift the moment only one of them is edited.
# NOTE: the `%` wildcards below are literal SQL, so this fragment cannot be used in a
# query that also carries bind parameters -- MySQLdb interpolates with `%` formatting and
# reads them as format specifiers ("unsupported format character"). Every caller here
# embeds it in a parameterless query; escape values with `frappe.db.escape` if that ever
# has to change.
MOLLIE_REFERENCE_SQL_CONDITION = (
    r"(reference_no LIKE 'tr\_%' OR reference_no LIKE 're\_%' "
    r"OR reference_no LIKE '%\_refund\_%' OR reference_no LIKE '%\_chargeback\_%')"
)

# ASCII unit separator: cannot occur in a Mollie id, a payment type or a party name, so
# ("a\x1fb", "c") and ("a", "b\x1fc") cannot collide.
_SEPARATOR = "\x1f"


def is_mollie_style_reference(reference_no) -> bool:
    """True when `reference_no` is one the Mollie writers produce.

    Case-INsensitive, to match the SQL half. `tabPayment Entry.reference_no` has a
    case-insensitive collation, so `'TR_X' LIKE 'tr\\_%'` is true in MariaDB while a
    Python `startswith` on the same value is false. That disagreement is not academic:
    the patch selects rows with the SQL half and derives keys with the Python half, so a
    row could be counted in the duplicate scan and then written NULL in the same run.
    Real Mollie ids are lowercase; this exists so the two halves cannot diverge.
    """
    if not reference_no:
        return False
    lowered = reference_no.lower()
    return lowered.startswith(_MOLLIE_PREFIXES) or any(infix in lowered for infix in _MOLLIE_INFIXES)


def build_idempotency_key(reference_no, payment_type, party):
    """The key for a Mollie-style Payment Entry, or None for every other row.

    None (not "") is the out-of-scope value on purpose: NULL is what exempts a row from
    the unique index. Frappe happens to normalise "" to NULL on a unique field, but
    relying on that would make the exemption depend on a framework detail rather than on
    this function.
    """
    if not is_mollie_style_reference(reference_no):
        return None

    raw = _SEPARATOR.join([reference_no or "", payment_type or "", party or ""])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def set_payment_entry_idempotency_key(doc, method=None):
    """`validate` on Payment Entry: keep the key in step with the fields it derives from.

    Not `before_insert`: `reference_no`, `payment_type` and `party` are all editable on a
    draft, so a key frozen at insert time would guard the tuple the row used to have.

    Not `before_save` either, which is the subtler one. `run_before_save_methods`
    (frappe/model/document.py:1389-1416) dispatches `validate` + `before_save` for
    `_action == "save"` but `validate` + `before_SUBMIT` for `_action == "submit"` -- so a
    `before_save` handler does NOT run on a bare `.submit()`. Measured: mutate
    `reference_no` on a draft and call `.submit()` without an intervening `.save()`, and
    the persisted key stays the hash of the OLD reference -- guarding the wrong tuple
    while permanently reserving a slot the row no longer occupies. `validate` fires on
    both actions, so it is the only single registration that covers them.

    Guarded on the field existing, for the window where this code is live on a site whose
    doctype cache predates the field -- the same shape as #780's and #797's guards. A
    `doc.set()` on a field the DocType lacks is a silent no-op, so without this guard the
    failure would be invisible rather than absent.
    """
    if not doc.meta.has_field(FIELDNAME):
        return

    doc.set(FIELDNAME, build_idempotency_key(doc.reference_no, doc.payment_type, doc.party))


PAYMENT_ID_FIELDNAME = "custom_mollie_payment_id"


def is_forward_mollie_payment_reference(reference_no, payment_type) -> bool:
    """True for the reference of a Receive entry that books one Mollie payment itself.

    Not a refund or a chargeback (their reference is the payment id plus a suffix, on a
    Pay entry): stamping those with the payment id would make the settlement lookup read a
    reversal as the payment it reverses.
    """
    if payment_type != "Receive" or not reference_no:
        return False
    lowered = reference_no.lower()
    return lowered.startswith(MOLLIE_LIVE_PAYMENT_PREFIX) and not any(
        infix in lowered for infix in _MOLLIE_INFIXES
    )


def set_payment_entry_mollie_payment_id(doc, method=None):
    """`validate` on Payment Entry: the ONE place that stamps `custom_mollie_payment_id` on a
    Mollie-booked entry that books to the clearing account (#4008).

    The settlement import skips a payment as already processed only when a submitted
    Payment Entry carries this field (`_is_mollie_payment_processed`). The webhook writers
    set `reference_no` alone, so every payment they booked was invisible to it: the
    settlement tried to book the same invoices again, never reached `fully_reconciled`, and
    booked neither the payout nor the fee. Stamping in each writer would leave the next
    writer unstamped, so it is derived here from `reference_no`, as the idempotency key above
    is, and covers the dues, orphan, factory and unified-creator writers alike.

    An id already present is left alone: the settlement path writes the same id itself.
    Guarded on the field existing, as `set_payment_entry_idempotency_key` is.
    """
    if not doc.meta.has_field(PAYMENT_ID_FIELDNAME) or doc.get(PAYMENT_ID_FIELDNAME):
        return

    if is_forward_mollie_payment_reference(doc.reference_no, doc.payment_type) and _books_to_clearing_account(
        doc.paid_to
    ):
        doc.set(PAYMENT_ID_FIELDNAME, doc.reference_no)


def get_mollie_clearing_account_or_none():
    """The configured clearing account, the one the settlement itself reads, or None."""
    from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

    try:
        return get_mollie_config().get_clearing_account()
    except frappe.ValidationError:
        return None


def _books_to_clearing_account(paid_to) -> bool:
    """Only an entry that debits the clearing account is a payment the settlement's payout
    leg (Dr bank / Cr clearing) can close. One booked straight to the bank would be paid twice:
    left unstamped it stays `no_invoice_match`, which is safe and retryable. Fails closed when
    the clearing account is not configured."""
    clearing = get_mollie_clearing_account_or_none()
    return bool(paid_to and clearing and paid_to == clearing)


FORWARD_REFUSED_KEY = "mollie_forward_payment_staff_cancelled"
FORWARD_REFUSED_TITLE = "Mollie Forward Payment Refused"


def refuse_staff_cancelled_forward_payment(reference_no, amount=None, source="") -> bool:
    """True, after alerting staff, when this payment's forward Payment Entry was CANCELLED and
    nothing live replaced it. The caller must then NOT book (#2406, maintainer ruling 2026-11-11).

    Staff cancelled a Receive entry on purpose; Mollie re-delivering the payment is not a reason
    to book it again, so the writer refuses and leaves the decision to staff. Nothing is raised
    (the caller returns normally, so the webhook is acknowledged and Mollie stops retrying) and
    no key is released: the cancelled row keeps ``custom_mollie_idempotency_key`` and stays the
    audit record. Reversals (Pay) are not covered: they re-book (#2384).

    Staff are told once per payment: a redelivery that finds an alert already delivered to
    someone is refused silently. An alert nobody received (key not seeded, no recipient) is
    retried, and logged again, on the next delivery.
    """
    cancelled = _cancelled_receive_entries_without_live_one(reference_no) if reference_no else []
    if not cancelled:
        return False
    if amount is None:  # the subscription webhook payload carries no amount: use the cancelled entry's
        amount = cancelled[0].paid_amount
    delivered = frappe.db.exists(
        "Staff Alert Event",
        {
            "notification_key": FORWARD_REFUSED_KEY,
            "reference_name": reference_no,
            "delivered_at": ["is", "set"],
        },
    )
    if not delivered:
        _report_forward_refusal(reference_no, amount, source)
    return True


def forward_payment_staff_cancelled(reference_no) -> bool:
    """Read-only twin of ``refuse_staff_cancelled_forward_payment``: no Error Log row, no alert.

    For a caller that already got the writer's refusal (it returned nothing) and must tell it
    apart from a genuine failure.
    """
    return bool(reference_no) and bool(_cancelled_receive_entries_without_live_one(reference_no))


def _cancelled_receive_entries_without_live_one(reference_no):
    entries = frappe.get_all(
        "Payment Entry",
        filters={"reference_no": reference_no, "payment_type": "Receive"},
        fields=["docstatus", "paid_amount"],
    )
    # docstatus 0 counts as live too: a draft is a pending booking staff can still submit, so a
    # redelivery beside one is not a refusal and raises no alert. A submit that fails leaves no
    # draft (the writers insert and submit atomically), so a draft here is staff's own (#2406).
    if any(entry.docstatus != 2 for entry in entries):
        return []
    return entries


def _report_forward_refusal(reference_no, amount, source):
    from frappe.utils import escape_html, flt

    from verenigingen.utils.notification_helpers import notify_administrators

    amount_text = f"EUR {flt(amount):,.2f}" if amount is not None else "an unknown amount"
    details = (
        f"Mollie payment {reference_no} ({amount_text}) was delivered again, but its Payment Entry "
        f"was cancelled by staff. It has NOT been booked again (seen in {source or 'a Mollie writer'}). "
        f"Action required: decide by hand whether the payment should be booked."
    )
    frappe.log_error(title=FORWARD_REFUSED_TITLE, message=details)
    try:
        notify_administrators(
            subject=f"Mollie payment {reference_no} was delivered again after its Payment Entry was cancelled",
            message=f"<p>{escape_html(details)}</p>",
            notification_key="mollie_forward_payment_staff_cancelled",  # literal: key discovery greps for it
            event_reference=reference_no,
            exclude_users=["Administrator"],  # ruling 2026-11-01: staff alerts never go to Administrator
            staff_alert=True,
        )
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as exc:
        # The refusal already holds and is in the Error Log above. The subscription webhook's parse
        # stage calls this outside any handler: raising an ORDINARY alert failure would answer Mollie
        # with a 5xx, and it would retry the delivery that staff already decided not to book. A lock
        # error is different and re-raised above (#4472): the transaction is gone, and a redelivery
        # then finds the refusal again and re-alerts.
        frappe.log_error(
            title=f"{FORWARD_REFUSED_TITLE} Alert Failed",
            message=f"Payment {reference_no}: the staff alert could not be sent ({exc}). {details}",
        )
