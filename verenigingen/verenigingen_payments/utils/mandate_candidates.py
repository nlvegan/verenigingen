"""The one-Active-mandate invariant: resolve it, or supersede it.

Two halves of the same rule live here so that every flow enforcing it shares one
implementation rather than a copy per call site.

`get_invoice_mandate_info` used to resolve the mandate inside its invoice query as

    LEFT JOIN `tabSEPA Mandate` sm ON sm.member = mem.name AND sm.status = 'Active'
    ORDER BY sm.creation DESC
    LIMIT 1

The invoice is given by name, so that `LIMIT 1` was never choosing an invoice -- it
was choosing among however many rows the Active-mandate join produced, newest first.
The result is written straight into the Direct Debit Batch child row (`iban`, `bic`,
`mandate_reference`, `mandate_date`), which is what the SEPA XML is generated from.
So a member holding two Active mandates got whichever IBAN happened to be created
most recently debited, with no record that a choice was made (#584).

`SEPAMandate.validate_single_active_mandate` now blocks the second Active mandate, so
the ambiguous branch should be unreachable. This exists anyway because that guard is
not the only way a mandate becomes Active: `frappe.db.set_value` on `status` bypasses
`validate` entirely, and the guard can be relaxed by a later change. Defence in depth
is cheap here -- refusing costs nothing when the ambiguity cannot occur.

A refusal is NOT "no mandate found". Collapsing the two is the mistake #581/#584's
neighbours keep making: a caller that reads a falsy return as "nothing here" goes on
to create what is missing, and this repo has already billed a member a third period
that way. `MandateChoice` therefore carries the refusal as its own state.
"""

from typing import Optional

import frappe
from frappe import _
from frappe.utils import add_days, formatdate, getdate, today

from verenigingen.services.payment.sepa_mandate_consent import LIFECYCLE_WRITE_FLAG

MANDATE_FIELDS = ["name", "mandate_id", "iban", "bic", "sign_date", "expiry_date", "status"]

# The reminder mail goes out this many days before the end date, and from then on the member can renew.
RENEWAL_DAYS = 30

PURPOSE_FLAGS = ("used_for_memberships", "used_for_donations", "used_for_other")

# The short vocabulary that predates PURPOSE_FLAGS. `has_active_mandate` and
# `Member.has_active_sepa_mandate` take "memberships"/"donations", while the
# resolvers take the column names -- so the same concept had two spellings, and
# passing one function's vocabulary to the other silently applied NO purpose filter
# (`has_active_mandate(m, "used_for_memberships")` answered "any Active mandate
# exists"). One resolver now accepts both and refuses anything else.
PURPOSE_ALIASES = {
    "memberships": "used_for_memberships",
    "donations": "used_for_donations",
    "other": "used_for_other",
}


def resolve_purpose_flag(purpose):
    """Normalise a purpose to a `SEPA Mandate` column name, or raise.

    `None` means "any purpose" and is returned unchanged. Note that this is
    `is None`, not falsiness: `""` and `0` are rejected rather than treated as
    "any purpose", because a caller writing `purpose=cfg.get("purpose") or ""`
    would otherwise get purpose-blind resolution back with no error -- which is
    exactly the bug #597 fixed. Asking for any purpose has to be deliberate.
    """
    if purpose is None:
        return None
    if purpose in PURPOSE_FLAGS:
        return purpose
    if purpose in PURPOSE_ALIASES:
        return PURPOSE_ALIASES[purpose]
    raise ValueError(f"unknown mandate purpose {purpose!r}")


PURPOSE_LABELS = {
    "used_for_memberships": "memberships",
    "used_for_donations": "donations",
    "used_for_other": "other collections",
}


def mandate_past_end_date(expiry_date, on_date=None) -> bool:
    """True when a mandate with this end date may not be collected on `on_date` (default: today).

    The one rule for every route (#4905). The status alone is not enough: a mandate stays Active until
    something saves it or the daily job runs, and it can end between today and the collection date. The
    end date itself is the last valid day, as in `SEPAMandateLifecycleService.set_status_based_on_dates`.
    """
    return bool(expiry_date) and getdate(expiry_date) < getdate(on_date)


def mandate_ends_soon(expiry_date) -> bool:
    """True in the last days of a mandate, when the member gets the mail to renew it, and after its end."""
    return bool(expiry_date) and getdate(expiry_date) <= getdate(add_days(today(), RENEWAL_DAYS))


def mandate_in_force_sql(alias: str = "sm", date_param: str = "mandate_date") -> str:
    """SQL twin of `mandate_past_end_date` for a LEFT JOIN: TRUE while the mandate may be used."""
    return f"({alias}.expiry_date IS NULL OR {alias}.expiry_date >= %({date_param})s)"


def ended_mandate_reason(mandate_id, expiry_date) -> str:
    """The reason staff read, wherever a mandate is left out because it ended."""
    if not expiry_date:
        return _("SEPA mandate {0} has expired").format(mandate_id)
    return _("SEPA mandate {0} ended on {1}").format(mandate_id, formatdate(expiry_date))


def unusable_mandate_of_row(mandate_reference, on_date=None) -> str | None:
    """Why the mandate that a batch row names may not be collected on `on_date`, or None when it may.

    The one rule for a row that is already in a batch: only an Active mandate that has not ended (#4905)
    may be used (#3943). Such a row is left out of the file and does not stop the other members.
    """
    if not mandate_reference:
        return _("The row has no SEPA mandate")
    mandate = frappe.db.get_value(
        "SEPA Mandate",
        {"mandate_id": mandate_reference},
        ["name", "member", "status", "expiry_date", "cancelled_date", *PURPOSE_FLAGS],
        as_dict=True,
    )
    if not mandate:
        return _("SEPA mandate {0} does not exist").format(mandate_reference)
    if mandate.status == "Active" and not mandate_past_end_date(mandate.expiry_date, on_date):
        return None
    return _stopped_mandate_reason(mandate_reference, mandate) + _other_mandate_hint(mandate, on_date)


def invoice_to_leave_out(invoice, member, mandate_reference, on_date) -> dict | None:
    """`{"invoice", "reason"}` when a new batch can be made without this invoice, or None (#4927).

    That is when its mandate may not be collected on `on_date`. Only for a mandate of the member who owes the
    invoice: for any other one the caller refuses, and must not say in which state it is.
    """
    if not member or not mandate_reference:
        return None
    if frappe.db.get_value("SEPA Mandate", {"mandate_id": mandate_reference}, "member") != member:
        return None
    reason = unusable_mandate_of_row(mandate_reference, on_date)
    return {"invoice": invoice, "reason": reason} if reason else None


def left_out_message(left_out) -> str:
    """What staff read about the results of `invoice_to_leave_out`: in the answer and in the batch log."""
    if not left_out:
        return ""
    lines = "; ".join(f"{row['invoice']}: {row['reason']}" for row in left_out)
    return _("Not in the batch because of the SEPA mandate: {0}").format(lines)


def _stopped_mandate_reason(mandate_id, mandate) -> str:
    if mandate.status == "Cancelled" and mandate.cancelled_date:
        return _("SEPA mandate {0} was cancelled on {1}").format(
            mandate_id, formatdate(mandate.cancelled_date)
        )
    if mandate.status == "Cancelled":
        return _("SEPA mandate {0} was cancelled").format(mandate_id)
    if mandate.status == "Suspended":
        return _("SEPA mandate {0} is suspended").format(mandate_id)
    if mandate.status == "Draft":
        return _("SEPA mandate {0} is a draft").format(mandate_id)
    return ended_mandate_reason(mandate_id, mandate.expiry_date)


def _other_mandate_hint(mandate, on_date) -> str:
    """Names the member's one other mandate that serves all that this one was for, or gives nothing.

    Staff decide: another mandate has its own reference, sign date and sequence type.
    """
    purposes = {flag: 1 for flag in PURPOSE_FLAGS if mandate.get(flag)}
    if not mandate.member or not purposes:
        return ""
    others = frappe.get_all(
        "SEPA Mandate",
        filters={"member": mandate.member, "status": "Active", "name": ["!=", mandate.name], **purposes},
        fields=["mandate_id", "expiry_date"],
    )
    valid = [other for other in others if not mandate_past_end_date(other.expiry_date, on_date)]
    if len(valid) != 1:
        return ""
    return ". " + _("The member also has the valid mandate {0}, which is not used automatically.").format(
        valid[0].mandate_id
    )


def leave_out_ended_mandates(rows, on_date, invoice_field: str, refusal_title: str) -> list:
    """The rows of a collection query whose mandate may be used on `on_date`; the rest is logged once.

    Each row carries `mandate_end_date`. One Error Log per run names every invoice left out. An invoice
    that also has a row with a usable mandate is collected on that one, so it is not in the log.
    """
    usable = [row for row in rows if not mandate_past_end_date(row.get("mandate_end_date"), on_date)]
    collected = {row.get(invoice_field) for row in usable}
    ended = [
        row
        for row in rows
        if mandate_past_end_date(row.get("mandate_end_date"), on_date)
        and row.get(invoice_field) not in collected
    ]
    if not ended:
        return usable
    listed = "\n".join(
        f"- {row.get(invoice_field)}, member {row.get('member') or row.get('member_id')}: "
        + ended_mandate_reason(row.get("mandate_reference"), row.get("mandate_end_date"))
        for row in ended
    )
    frappe.log_error(
        title=refusal_title,
        message=(
            f"{len(ended)} invoice(s) are not collected on {getdate(on_date)}, because the SEPA mandate "
            f"is past its end date. The member needs a new mandate, or pays in another way.\n{listed}"
        ),
    )
    return usable


def blank_ended_mandates(rows, key: str, on_date=None) -> list:
    """For the invoice picker: a row without its ended mandate, with the reason in `mandate_problem`.

    `rows` can hold several mandates per `key`; one that can still be used wins from an ended one.
    """
    usable = {row[key] for row in rows if not mandate_past_end_date(row.expiry_date, on_date)}
    result = []
    for row in rows:
        if mandate_past_end_date(row.expiry_date, on_date):
            if row[key] in usable:
                continue
            row.mandate_problem = ended_mandate_reason(row.mandate_id, row.expiry_date)
            row.iban = row.bic = row.mandate_id = row.sign_date = None
            usable.add(row[key])  # one row per key is enough to give the reason
        result.append(row)
    return result


class MandateChoice:
    """One Active mandate, nothing, or a refusal -- three outcomes, not two.

    `ended` is the newest Active mandate that is past its end date, when no usable one was found.
    """

    def __init__(self, mandate: Optional[dict], candidates: int, ended: Optional[dict] = None):
        self.mandate = mandate
        self.candidates = candidates
        self.ended = ended

    @property
    def ended_reason(self) -> str | None:
        """What to tell staff when the member only has a mandate past its end date, else None."""
        return ended_mandate_reason(self.ended.mandate_id, self.ended.expiry_date) if self.ended else None

    @property
    def is_ambiguous(self) -> bool:
        """True only when more than one Active mandate existed and none was chosen."""
        return self.mandate is None and self.candidates > 1

    def __bool__(self):
        """Deliberately NOT defined by candidate count: truthiness means "usable"."""
        return self.mandate is not None


def unambiguous_active_mandate(
    member: str, refusal_title: str, purpose: str = "used_for_memberships", on_date=None
) -> MandateChoice:
    """The member's single Active SEPA Mandate FOR A PURPOSE, or a refusal.

    The purpose filter is the point, not a refinement. A member may legitimately
    hold an Active membership mandate and an Active donation mandate at once, so a
    query that asks only for "Active" is ambiguous by construction -- and
    `test_payment_history_writer_parity` already records a real divergence caused by
    exactly that: `get_default_mandate` picked the newest Active mandate with no
    purpose filter while the incremental writer filtered on `used_for_memberships`,
    and the two disagreed whenever a member's donation mandate was newer.

    Callers resolving a mandate for a MEMBERSHIP invoice want the default,
    `used_for_memberships`. Pass `purpose=None` only to ask "any Active mandate",
    which is almost never what a collection wants.

    Args:
        member: Member name.
        refusal_title: Error Log title, per flow, so an operator can filter the list
            by WHICH flow refused.
        purpose: One of PURPOSE_FLAGS, or None for no purpose filter.
        on_date: The collection date (default: today). A mandate past its end date then is no candidate.
    """
    if not member:
        return MandateChoice(None, 0)

    filters = {"member": member, "status": "Active"}
    purpose = resolve_purpose_flag(purpose)
    if purpose is not None:
        filters[purpose] = 1

    rows = frappe.get_all(
        "SEPA Mandate",
        filters=filters,
        fields=MANDATE_FIELDS,
        order_by="creation desc",
    )

    ended = next((row for row in rows if mandate_past_end_date(row.expiry_date, on_date)), None)
    rows = [row for row in rows if not mandate_past_end_date(row.expiry_date, on_date)]
    if not rows:
        return MandateChoice(None, 0, ended)
    if len(rows) == 1:
        return MandateChoice(rows[0], 1)

    log_ambiguous_mandate_refusal(member, rows, purpose, refusal_title)
    return MandateChoice(None, len(rows))


def members_with_ambiguous_mandate(
    members, refusal_title: str, purpose: str = "used_for_memberships", on_date=None
) -> set:
    """Which of `members` have no single Active mandate for `purpose` to debit.

    `unambiguous_active_mandate` above asks that question one member at a time,
    which is the right shape for a form and the wrong one for a collection run
    of a thousand invoices. This is the same rule, set-based: ONE query, the same
    refusal, and the same Error Log through `log_ambiguous_mandate_refusal`, so
    an operator reads one message format wherever the refusal came from.

    It exists for the MONTHLY automated producer, which resolves the mandate inside
    its invoice query:

        LEFT JOIN `tabSEPA Mandate` sm
            ON sm.member = mem.name
            AND sm.status = 'Active' AND sm.used_for_memberships = 1

    A join is not a choice. #597/#604's purpose filter bounds a member holding a
    membership mandate AND a donation mandate, but two Active mandates SHARING the
    membership purpose still make that join one-to-many, so one Sales Invoice comes
    back once per mandate -- same invoice, different `mandate_id`, in general a
    different IBAN. Both rows become `Direct Debit Batch Invoice` child rows, i.e.
    two debits for one debt off two accounts; since #606 the batch is rejected
    instead, which takes down the WHOLE run for every other member in it (#627).

    Refusing rather than de-duplicating is the point, and it is the behaviour the app
    has already PROMISED. `patches/v2_2/report_members_with_multiple_active_mandates`
    exists because rows predating #584's guard are deliberately not rewritten -- which
    mandate a member intends to be charged on is a data decision -- and it tells the
    operator, verbatim, that until they cancel the superseded ones "direct debit
    batches will REFUSE to select an IBAN for it (rather than guess)". That was true
    of `get_invoice_mandate_info` and false of both AUTOMATED producers, which fanned
    out instead. So this is not a `frappe.db.set_value` edge case: it is the default
    state of any install upgraded across #584, and the guard cannot be an index either
    -- MariaDB has no partial unique index, as that patch spells out. The guard is also
    an unlocked read-then-throw, so two concurrent activations both pass it.

    THE FILTER SET IS DELIBERATELY LOOSER THAN THE QUERY IT GUARDS, and it is worth
    being exact about the direction, because an earlier draft of this docstring
    claimed parity and was wrong.

    `get_sepa_invoices_with_mandates`' WHERE also carries `sm.iban IS NOT NULL AND
    sm.iban != '' AND sm.mandate_id IS NOT NULL`; this counter carries none of those,
    so a member whose second Active membership mandate has a blank `iban` is counted
    here as two and refused, while that query returns exactly one row. (`is_active` is
    parity: neither mentions it.)

    That looseness is the POINT, not a defect. The account a monthly child row is
    debited on does not come from that query at all --
    `batch_performance_optimizer.get_members_with_mandates_bulk` re-resolves the
    mandate filtering only on member + status + purpose, and used to assign it in a
    last-wins loop with no ORDER BY (#708, fixed). Measured before the fix: 2
    candidates on 2 accounts in, one arbitrarily chosen IBAN out, no refusal and no
    log. So a pair the collection query can tell apart was still a pair the resolver
    could not, and tightening this filter to match the query would have handed it an
    arbitrary IBAN. `get_members_with_mandates_bulk` now calls THIS function itself
    (on the members it was asked for, independent of whatever filtered the caller's
    invoice list) and nulls out `mandate_data` for anyone it names, so a caller that
    reaches the bulk resolver by any route other than
    `get_sepa_invoices_with_mandates` -- direct or future -- gets the same refusal
    rather than relying on this exclusion having already run upstream.

    NOT used by the daily producer, deliberately. There, the row's `iban` comes from
    `mem`, `sm.mandate_id IS NOT NULL` is in the WHERE, and `get_mandate_for_batch_row`
    re-keys on `mandate_id`, which is `unique: 1` -- one row or none, not a choice. A
    looser count there could only over-refuse a member that query resolves cleanly, so
    the daily producer relies on
    `collection_rows.refuse_invoices_with_more_than_one_row` alone.

    That row-level guard is the exact, drift-proof half of this invariant: it observes
    the rows a query actually returned, so it cannot over-refuse and cannot drift. It
    also cannot see the resolver ambiguity above, which is why the monthly path needs
    both.

    Returns the members to EXCLUDE; the caller drops their rows. That loses one
    member's collection for the period, which is why the refusal is logged with the
    mandate ids: it is only defensible if an operator can find out it happened and
    which mandate to cancel.
    """
    wanted = {m for m in members if m}
    if not wanted:
        return set()

    purpose = resolve_purpose_flag(purpose)
    filters = {"member": ["in", sorted(wanted)], "status": "Active"}
    if purpose is not None:
        filters[purpose] = 1

    by_member = {}
    for row in frappe.get_all("SEPA Mandate", filters=filters, fields=["member", *MANDATE_FIELDS]):
        if not mandate_past_end_date(row.expiry_date, on_date):
            by_member.setdefault(row.member, []).append(row)

    refused = set()
    for member, rows in by_member.items():
        if len(rows) > 1:
            log_ambiguous_mandate_refusal(member, rows, purpose, refusal_title)
            refused.add(member)
    return refused


def log_ambiguous_mandate_refusal(member: str, rows, purpose, refusal_title: str) -> None:
    """Record WHY a mandate was not chosen, so a refusal is actionable.

    Shared with `SEPAMandateManager.get_default_mandate`, which reaches the same
    verdict from an already-fetched list rather than from its own query (#597). One
    implementation, so the two flows cannot drift into describing the same state
    differently -- and so `mandate_id (iban)` stays the one format an operator
    learns to read.

    `rows` may hold plain dicts or `MandateInfo` dataclasses; both expose
    `mandate_id` and `iban`.
    """
    # Keyword form: `frappe.log_error`'s signature is `log_error(title, message)`, so
    # the common positional `log_error(f"...long...", "Title")` puts the message in
    # `Error Log.method` (Data, truncated at 140 chars) and no title reaches the title
    # column -- see `invoice_candidates.log_ambiguous_refusal` for the measurement.
    listed = ", ".join(f"{getattr(r, 'mandate_id', None)} ({getattr(r, 'iban', None)})" for r in rows)
    scope = PURPOSE_LABELS.get(purpose, "any purpose")
    frappe.log_error(
        title=refusal_title,
        message=(
            f"Member {member} has {len(rows)} Active SEPA Mandates for {scope}, so no "
            f"IBAN can be chosen for direct debit without guessing. Cancel all but "
            f"one. Candidates: {listed}."
        ),
    )


def cancel_active_mandates(member: str, reason: str, purposes=None, new_status: str = "Cancelled") -> dict:
    """Cancel every Active mandate of a member; report what they were used for.

    A member may hold at most one Active mandate PER PURPOSE (#584), so a
    replacement has to cancel the overlapping ones first -- in that order.
    Activating first and tidying up afterwards trips
    `SEPAMandate.validate_single_active_mandate_per_purpose` before the cleanup can
    run.

    `purposes` is the set the REPLACEMENT will serve; pass None to supersede every
    Active mandate regardless of purpose. Note that this is `is None`, not
    falsiness: an EMPTY sequence means "this replacement serves nothing, so nothing
    overlaps it", and the answer to that is to cancel nothing -- not to cancel
    everything. Three of the five call sites compute their purposes with a list
    comprehension over the flags the request set, so `[]` is what a purposeless
    request produces, and reading it as "every purpose" cancelled the member's
    membership AND donation mandates on a request that authorized neither (#617).
    That is the same falsy-vs-None trap `resolve_purpose_flag` documents above
    (#597): asking for any purpose has to be deliberate.

    Returns the cancelled names AND the union of their purpose flags. The union is
    the part that is easy to get wrong: `SEPA Mandate` carries
    `used_for_memberships` / `used_for_donations` / `used_for_other` as independent
    checkboxes, so one mandate can serve several purposes. Replacing a
    memberships mandate with a donations-only one and dropping the first would
    silently stop that member's membership collections. Callers are expected to OR
    the returned flags into the replacement.

    `new_status` exists because `create_and_link_mandate` deliberately SUSPENDS
    rather than cancels -- `enforce_terminal_status` treats Cancelled and Expired as
    irreversible, Suspended as recoverable -- and converging these flows must not
    quietly make a recoverable state terminal. Either satisfies the guard; only
    `Active` does not. A mandate past its end date becomes Expired, whatever
    `new_status` says: it ended by itself (#4905).

    Measured on veg11: all 66 Active mandates are memberships-only, and there are no
    donation-only or dual-purpose mandates -- so this union is defensive today
    rather than load-bearing. It is here because the flag combination is reachable
    (three independent checkboxes) and the failure it prevents is silent.
    """
    wanted = PURPOSE_FLAGS if purposes is None else tuple(purposes)
    for flag in wanted:
        if flag not in PURPOSE_FLAGS:
            raise ValueError(f"unknown mandate purpose {flag!r}")

    active = frappe.get_all(
        "SEPA Mandate",
        filters={"member": member, "status": "Active"},
        fields=["name", "expiry_date", *PURPOSE_FLAGS],
    )
    # Only mandates that OVERLAP the incoming purposes are superseded. Cancelling a
    # member's donation mandate because they re-signed for memberships would end a
    # collection nobody asked to stop.
    cancelled = [row for row in active if any(row.get(flag) for flag in wanted)]

    purposes = {flag: 0 for flag in PURPOSE_FLAGS}
    names = []
    for row in cancelled:
        for flag in PURPOSE_FLAGS:
            if row.get(flag):
                purposes[flag] = 1
        doc = frappe.get_doc("SEPA Mandate", row.name)
        # The member's own self-service replacement runs in the member's session (#3699).
        doc.flags[LIFECYCLE_WRITE_FLAG] = True
        # The save itself makes an ended one Expired. That is no transition of the caller, so not set here.
        ended = mandate_past_end_date(row.expiry_date)
        if not ended:
            doc.status = new_status
            doc.is_active = 0
        if new_status == "Cancelled" and not ended:
            doc.cancelled_date = frappe.utils.today()
            doc.cancellation_reason = reason
        doc.save()
        names.append(row.name)

    return {"names": names, "purposes": purposes}


def carry_forward_purposes(mandate, purposes: dict) -> None:
    """OR a superseded mandate's purpose flags into its replacement."""
    for flag, was_set in (purposes or {}).items():
        if was_set:
            mandate.set(flag, 1)
