"""Cancel and re-book the payments of an invoice that an e-Boekhouden overwrite replaces (#4635).

Maintainer ruling 2026-12-22: overwriting a paid invoice cancels the payments that settle it,
replaces the invoice and books each payment again from ITS OWN mutation, as one operation.

This module holds the three steps around the invoice replacement that ``import_single_mutation``
performs, none of which commits (the caller owns the single transaction and its savepoint):

* ``plan_payment_rebook``: read-only. Decides, before anything is touched, whether every document that
  settles the invoice can be booked again from the provider, and fetches each payment mutation.
* ``cancel_planned_payments``: deletes the importer's bank line of each payment and cancels it.
* ``rebook_planned_payments``: books each payment again from the mutation fetched up front and checks
  that it really settles the NEW invoice.
"""

import json

import frappe
from frappe.utils import flt

from verenigingen.e_boekhouden.utils.import_manager import settling_vouchers

# Only these mutation types produce an invoice-settling Payment Entry (customer / supplier payment).
PAYMENT_MUTATION_TYPES = (3, 4)


class RebookFailed(Exception):
    """A payment could not be booked again against the replacement invoice; the caller rolls the unit back."""


def plan_payment_rebook(existing_docs, invoice_mutation_id, api):
    """``(plan, problems)`` for the invoice in ``existing_docs``. Nothing is written.

    ``plan`` has one entry per settling Payment Entry; ``problems`` is empty exactly when every settling
    document can be booked again. Each problem names the document and says why it cannot.
    """
    plan, problems = [], []
    for doctype, name in existing_docs:
        if name and doctype in ("Sales Invoice", "Purchase Invoice"):
            problems.extend(_credit_note_problems(doctype, name))
    for voucher_type, voucher in settling_vouchers(existing_docs):
        if voucher_type != "Payment Entry":
            problems.append(
                f"{voucher_type} {voucher} (not a payment of the importer: there is no mutation to re-import)"
            )
            continue
        item, problem = _plan_one_payment(voucher, invoice_mutation_id, existing_docs, api)
        if problem:
            problems.append(problem)
        else:
            plan.append(item)
    return plan, problems


def _credit_note_problems(doctype, name):
    return [
        f"{doctype} {note} (a credit note against the invoice; its allocation would be lost)"
        for note in frappe.get_all(
            doctype, filters={"return_against": name, "docstatus": ["in", (0, 1)]}, pluck="name"
        )
    ]


def _plan_one_payment(payment_name, invoice_mutation_id, existing_docs, api):
    payment = frappe.db.get_value(
        "Payment Entry",
        payment_name,
        [
            "docstatus",
            "eboekhouden_mutation_nr",
            "unallocated_amount",
            "paid_amount",
            "posting_date",
            "party",
        ],
        as_dict=True,
    )
    label = f"Payment Entry {payment_name}"
    if payment.docstatus != 1:
        return None, f"{label} (a draft: its allocation would be lost)"
    number = str(payment.eboekhouden_mutation_nr or "")
    if not number:
        return None, f"{label} (made by hand: there is no mutation to re-import)"
    if number == str(invoice_mutation_id):
        return None, f"{label} (carries the invoice's own mutation number)"
    other = _other_references(payment_name, {name for _doctype, name in existing_docs})
    if other:
        return None, f"{label} (also settles {', '.join(other)}: booking it again re-allocates all of them)"
    bank_lines, problem = _importer_bank_lines(payment_name, number)
    if problem:
        return None, f"{label} ({problem})"
    mutation, problem = _fetch_payment_mutation(api, number)
    if problem:
        return None, f"{label} ({problem})"
    return {
        "payment": payment_name,
        "mutation_id": number,
        "mutation": mutation,
        "bank_lines": bank_lines,
        "old_unallocated": flt(payment.unallocated_amount),
        "old": _payment_snapshot(payment),
    }, None


def _payment_snapshot(payment):
    """What staff compare a re-booked payment against: amount, date and party."""
    return {
        "paid_amount": flt(payment.paid_amount),
        "posting_date": str(payment.posting_date),
        "party": payment.party,
    }


def invoice_outstanding(existing_docs):
    """The outstanding amount of the invoice in ``existing_docs`` (0.0 when there is none)."""
    for doctype, name in existing_docs:
        if name and doctype in ("Sales Invoice", "Purchase Invoice"):
            return flt(frappe.db.get_value(doctype, name, "outstanding_amount"))
    return 0.0


def _other_references(payment_name, invoice_names):
    references = frappe.get_all(
        "Payment Entry Reference",
        filters={"parent": payment_name},
        fields=["reference_doctype", "reference_name"],
    )
    return sorted(
        {
            f"{ref.reference_doctype} {ref.reference_name}"
            for ref in references
            if ref.reference_name not in invoice_names
        }
    )


def _importer_bank_lines(payment_name, mutation_number):
    """The bank lines linked to the payment, provided each is the importer's own (reference ``EB-<mutation>``,
    linked to this payment only). Booking the payment again creates a new one; a line imported from a bank
    statement or reconciled with other documents would be un-reconciled by the cancel, so it refuses."""
    lines = sorted(
        set(
            frappe.get_all(
                "Bank Transaction Payments", filters={"payment_entry": payment_name}, pluck="parent"
            )
        )
    )
    for line in lines:
        reference = frappe.db.get_value("Bank Transaction", line, "reference_number")
        linked = frappe.get_all("Bank Transaction Payments", filters={"parent": line}, pluck="payment_entry")
        if reference != f"EB-{mutation_number}" or set(linked) != {payment_name}:
            return (
                None,
                f"Bank Transaction {line} is not the importer's own bank line; cancelling the payment would un-reconcile it",
            )
    return lines, None


def _fetch_payment_mutation(api, mutation_number):
    result = api.make_request(f"v1/mutation/{mutation_number}")
    if not result or not result.get("success") or result.get("status_code") != 200:
        return None, f"e-Boekhouden no longer returns mutation {mutation_number}"
    try:
        mutation = json.loads(result.get("data", "{}"))
    except ValueError:
        mutation = None
    if not isinstance(mutation, dict) or str(mutation.get("id")) != mutation_number:
        return None, f"e-Boekhouden returned something else for mutation {mutation_number}"
    if mutation.get("type") not in PAYMENT_MUTATION_TYPES:
        return (
            None,
            f"mutation {mutation_number} is no longer a payment in e-Boekhouden (type {mutation.get('type')})",
        )
    return mutation, None


def cancel_planned_payments(plan):
    """Delete each payment's own bank line and cancel the payment. A failure propagates: the caller's
    savepoint puts every document back."""
    for item in plan:
        for line in item["bank_lines"]:
            bank_line = frappe.get_doc("Bank Transaction", line)
            if bank_line.docstatus == 1:
                bank_line.cancel()
            # Security: migration overwrite - protected by @critical_api on import_single_mutation
            frappe.delete_doc("Bank Transaction", line, force=True, ignore_permissions=True)
        payment = frappe.get_doc("Payment Entry", item["payment"])
        payment.cancel()


def rebook_planned_payments(plan, new_invoice, book):
    """Book every planned payment again and return the report.

    ``book(mutation_id, mutation)`` imports the mutation fetched before anything was deleted (replacing
    the cancelled document that still holds its unique mutation number) and returns the import result.
    """
    report = []
    for item in plan:
        result = book(item["mutation_id"], item["mutation"])
        if not result.get("success") or result.get("document_type") != "Payment Entry":
            raise RebookFailed(_failure_text(item, new_invoice, result))
        _check_settles_new_invoice(item, result["document_name"], new_invoice)
        report.append(_report_row(item, result["document_name"]))
    return report


def _report_row(item, new_payment_name):
    new = _payment_snapshot(
        frappe.db.get_value(
            "Payment Entry", new_payment_name, ["paid_amount", "posting_date", "party"], as_dict=True
        )
    )
    return {
        "mutation_id": item["mutation_id"],
        "cancelled": item["payment"],
        "rebooked": new_payment_name,
        "old": item["old"],
        "new": new,
        "changed": [f for f in ("paid_amount", "posting_date", "party") if item["old"][f] != new[f]],
    }


def describe_rebook(report, invoice, outstanding_before):
    """Sentences for staff: each re-booked payment that differs from the cancelled one, and an invoice that
    ends with an outstanding amount it did not have. Empty when nothing changed."""
    labels = {"paid_amount": "paid amount", "posting_date": "posting date", "party": "party"}
    notes = []
    for row in report:
        if row["changed"]:
            differences = "; ".join(f"{labels[f]} {row['old'][f]} -> {row['new'][f]}" for f in row["changed"])
            notes.append(
                f"Payment {row['mutation_id']} ({row['cancelled']} -> {row['rebooked']}) differs from the one "
                f"cancelled, following e-Boekhouden: {differences}."
            )
    outstanding_after = flt(frappe.db.get_value(invoice.doctype, invoice.name, "outstanding_amount"))
    if outstanding_after > outstanding_before + 0.005:
        notes.append(
            f"{invoice.doctype} {invoice.name} now has {outstanding_after} outstanding "
            f"(it had {outstanding_before})."
        )
    return notes, {"before": outstanding_before, "after": outstanding_after}


_LINK_CLEANUP_METHOD = "frappe.model.delete_doc.delete_dynamic_links"
_LINK_CLEANUP_STATE = "eb_overwrite_link_cleanup"
_HOLD_WRAPPER_MARK = "_eb_overwrite_link_cleanup_hold"


def _underlying_enqueue():
    """Frappe's own enqueue, looked up at CALL time (``frappe.enqueue`` is a re-export of it, frappe
    ``__init__.py:1634``), so that a test patching it is honoured."""
    from frappe.utils import background_jobs

    return background_jobs.enqueue


def _hold_state():
    """The hold of THIS thread (``frappe.local.flags`` is per thread), or None."""
    try:
        return frappe.local.flags.get(_LINK_CLEANUP_STATE)
    except (AttributeError, RuntimeError):  # no frappe.init in this thread
        return None


def install_enqueue_hold_wrapper():
    """Wrap ``frappe.enqueue`` ONCE per process and never swap it back.

    The wrapper reads the per-thread state at call time and passes straight through (same arguments, same
    return value) unless THIS thread holds ``delete_dynamic_links`` jobs, so threads never see each other's
    holds and there is no install/restore race. Idempotent: a wrapper already in the ``__wrapped__`` chain
    (a module reload, or someone's ``patch(..., wraps=)`` on top of it) is found by its mark and no second
    one is stacked.
    """
    current = frappe.enqueue
    for _depth in range(20):  # bounded: a Mock answers every getattr, so its chain never ends
        if getattr(current, _HOLD_WRAPPER_MARK, False) is True:
            return current
        current = getattr(current, "__wrapped__", None)
        if current is None:
            break

    import functools

    original = frappe.enqueue

    @functools.wraps(original)
    def enqueue_holding_link_cleanup(method, *args, **kwargs):
        state = _hold_state()
        if state is not None and method == _LINK_CLEANUP_METHOD:
            state["jobs"].append((method, args, kwargs))
            return None
        return _underlying_enqueue()(method, *args, **kwargs)

    setattr(enqueue_holding_link_cleanup, _HOLD_WRAPPER_MARK, True)
    frappe.enqueue = enqueue_holding_link_cleanup
    return enqueue_holding_link_cleanup


install_enqueue_hold_wrapper()


def start_link_cleanup_hold(savepoint):
    """Hold back the ``delete_dynamic_links`` jobs that ``frappe.delete_doc`` queues while an overwrite runs.

    The job removes the Comments, Versions, ToDos, shares of a deleted NAME after the commit. Two harms:
    after a rollback to ``savepoint`` the restored documents lose theirs, and after a success the job
    removes what staff add to a NEW document that reuses the name (Frappe hands the number out again).
    A savepoint rollback cannot unqueue a callback, and dropping every after-commit callback since the
    savepoint (``after_commit.cut``) also dropped the register-once callbacks that other code in the same
    request relies on (the realtime flush, the release of the payment-history drain claims). So the jobs
    never reach the queue until the unit has succeeded. The only thing relied on is that ``delete_doc``
    calls ``frappe.enqueue(<that method>, doctype=, name=, ...)`` (frappe 16.68.0,
    ``frappe/model/delete_doc.py:214``); the hold is per thread state read by the once-installed wrapper.

    Returns True when this call started the hold (the caller must call ``stop_link_cleanup_hold``); a nested
    unit only records its own mark.
    """
    state = _hold_state()
    started = state is None
    if started:
        state = frappe.local.flags[_LINK_CLEANUP_STATE] = {"jobs": [], "marks": {}}
    state["marks"][savepoint] = len(state["jobs"])
    return started


def discard_link_cleanup_since(savepoint):
    """The unit rolled back to ``savepoint``: its deletions never happened, so neither do their jobs."""
    state = _hold_state()
    mark = state["marks"].pop(savepoint, None) if state else None
    if mark is not None:
        del state["jobs"][mark:]


def release_link_cleanup_for_gone_names():
    """The unit succeeded and is about to commit: queue the held jobs, except for a (doctype, name) that
    exists again (the new document reuses the number; its links are not the old document's)."""
    state = _hold_state()
    if not state:
        return
    jobs, state["jobs"] = state["jobs"], []
    for method, args, kwargs in jobs:
        if not frappe.db.exists(kwargs["doctype"], kwargs["name"]):
            _underlying_enqueue()(method, *args, **kwargs)


def stop_link_cleanup_hold():
    """End this thread's hold. Whatever it still holds belongs to a unit that did not succeed: dropped."""
    frappe.local.flags.pop(_LINK_CLEANUP_STATE, None)


def _failure_text(item, new_invoice, result):
    """Wording only: the decision to refuse was already taken by the booking that failed. A payment larger
    than what the replacement invoice leaves open is said so; anything else keeps the importer's words."""
    # The sum of the rows is what the importer books; a top-level ``amount`` is not used by it.
    provider_amount = sum(flt(row.get("amount")) for row in item["mutation"].get("rows") or [])
    open_amount = flt(frappe.db.get_value(new_invoice.doctype, new_invoice.name, "outstanding_amount"))
    if provider_amount > open_amount + 0.005:
        return (
            f"payment mutation {item['mutation_id']}: its payment of {provider_amount} is larger than the "
            f"{open_amount} that the replacement {new_invoice.doctype} {new_invoice.name} leaves open, so it "
            "cannot be booked against it. Correct the amount of the invoice or of the payment in "
            "e-Boekhouden, then overwrite again"
        )
    return (
        f"payment mutation {item['mutation_id']} could not be booked again: "
        f"{result.get('error') or 'it produced no Payment Entry'}"
    )


def _check_settles_new_invoice(item, payment_name, new_invoice):
    """The re-booked payment must be submitted and allocated to the replacement invoice, with nothing more
    left unallocated than before. Anything else is an over-payment or a payment that no longer matches the
    invoice (the provider changed the amount or the party), which must not be booked silently."""
    payment = frappe.get_doc("Payment Entry", payment_name)
    allocated = [ref for ref in payment.references if ref.reference_name == new_invoice.name]
    stray = sorted(
        {ref.reference_name for ref in payment.references if ref.reference_name != new_invoice.name}
    )
    if (
        payment.docstatus != 1
        or not allocated
        or stray
        or flt(payment.unallocated_amount) > item["old_unallocated"] + 0.005
    ):
        raise RebookFailed(
            f"payment mutation {item['mutation_id']} no longer fits {new_invoice.doctype} {new_invoice.name}: "
            f"booked again it would leave {flt(payment.unallocated_amount)} unallocated "
            f"(it had {item['old_unallocated']}) because the invoice or the payment changed in e-Boekhouden"
        )
