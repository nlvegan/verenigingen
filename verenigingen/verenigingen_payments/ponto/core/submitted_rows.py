# Copyright (c) 2026, Vegan Netwerk Nederland and contributors
# For license information, please see license.txt

"""
Rules for Ponto Payment Request / Link rows AFTER they were submitted (#1907, #1920, #1848).

Three things live here because both doctypes need the same ones:

1. ``refuse_unless_system_update`` -- ``allow_on_submit`` lets a submitted row change, but
   it cannot say WHO may change it. Without this guard anyone holding write permission
   (Accounts Manager) could set ``status = Executed``, repoint ``payment_entry`` or change
   ``sales_invoice``/``debtor_iban`` through ``frappe.client.set_value``. A change to the
   guarded fields is refused unless the writer set ``doc.flags.ponto_system_update``,
   which only system code does, through ``system_update(doc)``. A caller cannot set it:
   the flag lives on the in-memory document and an API request builds a fresh one.
   A WHITELISTED writer is the exception: ``run_doc_method`` builds the document from the
   client's dict, so such a writer must use ``as_system_update_from_db``, which re-reads the
   row before the flag is taken (``refresh_status`` on both doctypes).

   CONTRACT for any new system writer (the token-proved callback cancel on #1896 is one):
   ``with system_update(doc): doc.status = ...; doc.save(ignore_permissions=True)``. Both
   halves are needed. The flag satisfies this guard; ``ignore_permissions`` is for the
   webhook user, who holds no ``submit`` right, which a docstatus 1 -> 1 save checks (#1920).

2. ``alert_executed_on_cancelled_row`` -- a locally cancelled (docstatus 2) row can still
   be paid at Ponto. The cancelled document is left unchanged; staff are told, once.
"""

import functools
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import cstr, escape_html, flt

from verenigingen.verenigingen_payments.ponto.core.status_maps import is_refused_move

SYSTEM_UPDATE_FLAG = "ponto_system_update"

REQUEST_GUARDED_FIELDS = ("status", "payment_entry")
LINK_GUARDED_FIELDS = (
    "status",
    "payment_entry",
    "sales_invoice",
    "debtor_name",
    "debtor_iban",
    "debtor_bank",
)

ALERT_TITLE = "Ponto payment reported executed for a CANCELLED row"
UNDELIVERED_TITLE = "Ponto executed-on-cancelled-row alert was NOT DELIVERED to anyone"
# Registered in notification_registry.py; recipients are set in Verenigingen Email Configuration.
# The call below repeats the literal because "Sync Registry" discovers keys by grepping for it.
ALERT_KEY = "ponto_executed_on_cancelled_row"
# Starts every alert's Notification Log subject and Error Log message; the dedupe keys on it.
ALERT_MARKER = "PONTO-EXECUTED-ON-CANCELLED-ROW"
# Durable "this alert is still owed" state (#1931 ruling 2026-11-01: keep sending until delivered).
# Two append-only Info comments on the cancelled row: OWED when the alert is first raised, DELIVERED
# once a Notification Log was created. Error Log is pruned (14 days by Frappe's default retention)
# and a Notification Log is user-deletable data, so neither can be the only marker.
OWED_MARK = "PONTO-ALERT-OWED"
DELIVERED_MARK = "PONTO-ALERT-DELIVERED"


def refuse_unless_system_update(doc, guarded_fields):
    """Refuse a change to ``guarded_fields`` on a submitted row unless a system writer set the flag.

    Fails closed: the stored values are read from the database, not from
    ``get_doc_before_save()``, so a missing snapshot cannot let a change through.
    """
    if doc.flags.get(SYSTEM_UPDATE_FLAG):
        return

    stored = frappe.db.get_value(doc.doctype, doc.name, list(guarded_fields), as_dict=True) or {}
    changed = [f for f in guarded_fields if cstr(stored.get(f)) != cstr(doc.get(f))]
    if changed:
        labels = ", ".join(_(doc.meta.get_label(f)) for f in changed)
        frappe.throw(
            _("{0} can only be changed by the Ponto status updates, not edited by hand: {1}").format(
                doc.doctype, labels
            ),
            frappe.PermissionError,
        )


def persist_cancelled_status(doc):
    """Write "Cancelled" to a row from its ``on_cancel`` (#1918).

    Frappe has already written docstatus 2 by the time ``on_cancel`` runs, so assigning
    ``doc.status`` there only changed the in-memory document and the table kept the open status
    (the row then still read as payable/pending). ``db_set`` is the fix, as for DirectDebitBatch
    (#1230); ``update_modified=False`` keeps ``modified`` as the cancel time, which the #1931 poll
    window counts from. Executed is final (#1835): it stays Executed.
    """
    if is_refused_move(doc.status, "Cancelled"):
        return
    doc.db_set("status", "Cancelled", update_modified=False)


@contextmanager
def system_update(doc):
    """Mark ``doc`` as being written by system code for the length of the block, then restore it.

    Restores the PREVIOUS value rather than clearing, so a nested writer (the webhook method
    calling create_payment_entry) does not drop the outer writer's flag. Afterwards the
    in-memory document no longer carries the flag, so a later hand edit through the same
    object is refused.
    """
    previous = doc.flags.get(SYSTEM_UPDATE_FLAG)
    doc.flags[SYSTEM_UPDATE_FLAG] = True
    try:
        yield doc
    finally:
        if previous is None:
            doc.flags.pop(SYSTEM_UPDATE_FLAG, None)
        else:
            doc.flags[SYSTEM_UPDATE_FLAG] = previous


def as_system_update(writer):
    """Run a writer (a method, or a function whose first argument is the document) under ``system_update``."""

    @functools.wraps(writer)
    def wrapper(doc, *args, **kwargs):
        with system_update(doc):
            return writer(doc, *args, **kwargs)

    return wrapper


def as_system_update_from_db(writer):
    """Like ``as_system_update``, for a WHITELISTED writer: re-read the document from the database first.

    ``frappe.handler.run_doc_method`` builds the document from the CLIENT's dict, so a client can put
    any value in a guarded field. Taking the flag over that object would persist those values. Reloading
    before the flag is taken drops every client-supplied value; nothing unsaved survives, which is right
    for an action that reads its truth from Ponto.
    """

    @functools.wraps(writer)
    def wrapper(doc, *args, **kwargs):
        if not doc.is_new():
            doc.reload()
        with system_update(doc):
            return writer(doc, *args, **kwargs)

    return wrapper


def alert_executed_on_cancelled_row(doc, ponto_id):
    """Tell staff that Ponto reports a cancelled row as executed. Returns True if ``doc`` is cancelled.

    The caller must then leave the document alone: a docstatus-2 row cannot be saved, and
    booking money against it is a human decision (#1848).

    A cancelled row whose ``payment_entry`` is still live (docstatus 1) was booked before it
    was cancelled. That is already handled, and an alert would send someone to book it again.

    Delivery: ``notify_administrators`` with the registered key ``ponto_executed_on_cancelled_row``,
    so recipients are configurable in Verenigingen Email Configuration and fall back to the
    admin roles. An Error Log row with a distinctive title is the audit trail.

    Once per row, and safe against two deliveries at once: the row is locked first, and the
    two markers (a Notification Log for the document, an Error Log row for it) are read with
    locking reads, so a second delivery sees what the first committed.
    """
    if doc.docstatus != 2:
        return False

    if doc.payment_entry and frappe.db.get_value("Payment Entry", doc.payment_entry, "docstatus") == 1:
        # Nothing is written here: an owed alert is skipped by ``owed_alerts`` while the Payment Entry
        # is live and comes back if that entry is later cancelled (money paid, unbooked again).
        return True

    frappe.db.get_value(doc.doctype, doc.name, "name", for_update=True)
    if _alert_state_exists(doc, DELIVERED_MARK):
        return True
    subject = f"{ALERT_MARKER}: {doc.doctype} {doc.name} was paid at Ponto but is cancelled here"
    notified = frappe.db.get_value(
        "Notification Log",
        {"document_type": doc.doctype, "document_name": doc.name, "subject": ["like", f"{ALERT_MARKER}%"]},
        "name",
        for_update=True,
    )
    logged = frappe.db.exists(
        "Error Log", {"method": ALERT_TITLE, "error": ["like", f"{ALERT_MARKER}: {doc.doctype} {doc.name} %"]}
    )
    if notified:
        _note_alert_state(doc, DELIVERED_MARK, "a Notification Log exists for this alert")
        if logged:
            return True
    else:
        _note_alert_state(
            doc, OWED_MARK, "the alert has not been delivered to anyone yet; it is retried hourly"
        )

    details = (
        f"{ALERT_MARKER}: {doc.doctype} {doc.name} reported EXECUTED by Ponto, but it was cancelled here. "
        f"The cancelled document has NOT been changed and no Payment Entry was made. "
        f"Amount: EUR {flt(doc.amount):,.2f}. Ponto id: {ponto_id}. "
        f"Action required: check the bank, and book the payment by hand if the money moved."
    )
    delivery = {"skipped": "already notified"}
    if not notified:
        from verenigingen.utils.notification_helpers import notify_administrators

        delivery = notify_administrators(
            subject=subject,
            message=f"<p>{escape_html(details)}</p>",
            notification_key="ponto_executed_on_cancelled_row",  # literal: key discovery greps for it
            document_type=doc.doctype,
            document_name=doc.name,
            exclude_users=["Administrator"],  # ruling 2026-11-01: staff alerts never go to Administrator
            staff_alert=True,
        )
        # No notification created: key unseeded or disabled (skipped), no recipient left, or failed.
        # Delivery is retried on every call (the key may be seeded later), but the loud row is
        # written ONCE per document: the poll calls this hourly for a cancelled row (#1931).
        if delivery.get("notifications_created"):
            _note_alert_state(doc, DELIVERED_MARK, "alert delivered")
        elif not _undelivered_logged(doc):
            _log_undelivered(details, delivery)
    if not logged:
        frappe.log_error(title=ALERT_TITLE, message=f"{details}\nNotification: {delivery}")
    return True


def _alert_state_exists(doc, mark):
    # A plain (non-locking) read: two concurrent callers can both write the same marker. That is
    # harmless: the Notification Log read above is still the locking one, and ``owed_alerts``
    # treats any number of OWED / DELIVERED comments as one state.
    return frappe.db.exists(
        "Comment",
        {
            "reference_doctype": doc.doctype,
            "reference_name": doc.name,
            "comment_type": "Info",
            "content": ["like", f"%{mark}%"],
        },
    )


def _note_alert_state(doc, mark, text):
    """Record ``mark`` once on ``doc``. A comment, not a field: the cancelled row's own columns
    (status, payment_entry, modified) are never written; only Frappe's ``_comments`` cache column is."""
    if not _alert_state_exists(doc, mark):
        doc.add_comment("Info", f"{mark}: {text}")


def owed_alerts(limit):
    """``(doctype, name)`` of rows whose alert is OWED (raised, never delivered), least recently
    retried first. ``modified`` of the OWED comment is bumped after each retry (``mark_retried``),
    so a row that can never be delivered cannot starve the others."""
    rows = frappe.db.sql(
        """
        SELECT o.name, o.reference_doctype, o.reference_name
        FROM `tabComment` o
        WHERE o.comment_type = 'Info' AND o.content LIKE %(owed)s
            AND o.reference_doctype IN %(doctypes)s
            AND NOT EXISTS (
                SELECT 1 FROM `tabComment` d
                WHERE d.comment_type = 'Info' AND d.content LIKE %(delivered)s
                    AND d.reference_doctype = o.reference_doctype AND d.reference_name = o.reference_name
            )
            AND NOT EXISTS (
                SELECT 1 FROM `tabPonto Payment Request` r
                JOIN `tabPayment Entry` pe ON pe.name = r.payment_entry
                WHERE o.reference_doctype = 'Ponto Payment Request' AND r.name = o.reference_name
                    AND pe.docstatus = 1
            )
            AND NOT EXISTS (
                SELECT 1 FROM `tabPonto Payment Link` l
                JOIN `tabPayment Entry` pe ON pe.name = l.payment_entry
                WHERE o.reference_doctype = 'Ponto Payment Link' AND l.name = o.reference_name
                    AND pe.docstatus = 1
            )
        ORDER BY o.modified ASC LIMIT %(limit)s
        """,
        {
            "owed": f"%{OWED_MARK}%",
            "delivered": f"%{DELIVERED_MARK}%",
            "doctypes": ("Ponto Payment Request", "Ponto Payment Link"),
            "limit": int(limit),
        },
    )
    return [frappe._dict(comment=c, doctype=d, name=n) for c, d, n in rows]


def mark_retried(comment):
    frappe.db.set_value("Comment", comment, "modified", frappe.utils.now_datetime(), update_modified=False)


def _undelivered_logged(doc, marker=ALERT_MARKER, title=UNDELIVERED_TITLE):
    # Frappe's scheduled Error Log clearing can prune this row; the next call then writes a new loud
    # one, exactly as for the ALERT_TITLE ``logged`` check above.
    return frappe.db.exists(
        "Error Log",
        {"method": title, "error": ["like", f"{marker}: {doc.doctype} {doc.name} %"]},
    )


def _log_undelivered(details, delivery, key=ALERT_KEY, title=UNDELIVERED_TITLE):
    """Say loudly that the alert reached nobody (key not seeded, disabled, no recipient, delivery failed).

    Fresh installs do not run patches, so the key can have no row and then counts as disabled; the
    Error Log row above would be the only trace and nobody reads it for this. #1848 asks for a loud alert.
    """
    frappe.log_error(
        title=title,
        message=f"{details}\nNOBODY WAS NOTIFIED ({delivery}). Check Verenigingen Email Configuration "
        f"for the notification type '{key}': it must exist, be enabled and have recipients.",
    )


# ---- Ponto says EXECUTED, but the request's account mapping is paused or disabled (#2125) ----
UNBOOKABLE_KEY = "ponto_executed_unbookable"
UNBOOKABLE_MARKER = "PONTO-EXECUTED-UNBOOKABLE"
UNBOOKABLE_TITLE = "Ponto payment executed but cannot be booked"
UNBOOKABLE_UNDELIVERED_TITLE = "Ponto executed-unbookable alert was NOT DELIVERED to anyone"
UNBOOKABLE_DELIVERED_MARK = "PONTO-UNBOOKABLE-DELIVERED"
UNBOOKABLE_BLOCKED_MARK = "PONTO-EXECUTED-BLOCKED"


CONFLICT_MARKER = "PONTO-PAYMENT-ENTRY-CONFLICT"
CONFLICT_TITLE = "Ponto payment executed but a Payment Entry conflicts"
CONFLICT_UNDELIVERED_TITLE = "Ponto payment-entry-conflict alert was NOT DELIVERED to anyone"
CONFLICT_DELIVERED_MARK = "PONTO-CONFLICT-DELIVERED"
CONFLICT_BLOCKED_MARK = "PONTO-PAYMENT-ENTRY-CONFLICT-BLOCKED"

_UNBOOKABLE_KIND = frappe._dict(
    marker=UNBOOKABLE_MARKER,
    title=UNBOOKABLE_TITLE,
    undelivered_title=UNBOOKABLE_UNDELIVERED_TITLE,
    delivered_mark=UNBOOKABLE_DELIVERED_MARK,
    blocked_mark=UNBOOKABLE_BLOCKED_MARK,
    subject="was paid at Ponto but cannot be booked",
)
_CONFLICT_KIND = frappe._dict(
    marker=CONFLICT_MARKER,
    title=CONFLICT_TITLE,
    undelivered_title=CONFLICT_UNDELIVERED_TITLE,
    delivered_mark=CONFLICT_DELIVERED_MARK,
    blocked_mark=CONFLICT_BLOCKED_MARK,
    subject="was paid at Ponto but a Payment Entry conflicts",
)


def alert_executed_unbookable(doc, reason):
    """Tell staff, once, that Ponto executed a payment this row may not book (#2125).

    Same machinery as ``alert_executed_on_cancelled_row``: the row is locked first, a Notification
    Log and an Error Log row are the dedupe markers (read with locking reads), a DELIVERED comment
    survives their pruning, and an alert nobody received is retried on every call but loudly logged
    ONCE. The row itself is never changed; a Comment records why it is blocked.
    """
    details = (
        f"{UNBOOKABLE_MARKER}: {doc.doctype} {doc.name} reported EXECUTED by Ponto "
        f"(EUR {flt(doc.amount):,.2f}, Ponto id {doc.ponto_payment_id}), but its Ponto account "
        f"{doc.ponto_account} cannot be used: {reason}. No Payment Entry was made and the request was "
        "not changed. Action required: resolve the pause (re-check the Bank Account link in Ponto "
        "Settings, then retrieve accounts again). The next status refresh then books the Payment Entry "
        "itself. Do NOT also book the payment by hand; if you already did, enter the request name as "
        "the Payment Entry's Reference No so it is linked instead of booked twice."
    )
    _alert_blocked_once(doc, _UNBOOKABLE_KIND, f"Ponto reports EXECUTED; blocked: {reason}", details)


_VERDICT_FIELDS = ("name", "docstatus", "paid_amount")


def payment_entry_verdict(references, expected, subject, max_amount=None):
    """Classify the Payment Entries that carry one of ``references`` as Reference No (#2125, #4711).

    The one rule for the Ponto Payment Request and the Ponto Payment Link; cancelled entries
    are ignored. ``none`` (book), ``link`` (exactly one submitted entry that matches) or
    ``conflict`` (a draft, several, or one that differs).

    ``expected`` maps Payment Entry fields to the values the matching entry must have;
    ``paid_amount`` there is compared as a number. ``max_amount`` replaces that for a document
    that may book LESS than its amount (a link caps at the invoice's outstanding): the entry
    must then be above zero and at most ``max_amount``. ``subject`` ("request" /
    "link") only words the reasons.
    """
    entries = frappe.get_all(
        "Payment Entry",
        filters={"reference_no": ["in", list(references)], "docstatus": ["in", [0, 1]]},
        fields=sorted({*_VERDICT_FIELDS, *expected}),
        order_by="creation asc, name asc",
    )
    names = [e.name for e in entries]
    if not entries:
        return frappe._dict(action="none", entries=[])
    if any(e.docstatus == 0 for e in entries):
        return frappe._dict(
            action="conflict",
            entries=names,
            reason=_(
                "a draft Payment Entry carries this {0} as its Reference No; booking "
                "beside it would double-book once the draft is submitted"
            ).format(subject),
        )
    if len(entries) > 1:
        return frappe._dict(
            action="conflict",
            entries=names,
            reason=_("more than one submitted Payment Entry carries this {0} as its Reference No").format(
                subject
            ),
        )
    e = entries[0]
    differs = any(flt(e[f]) != flt(v) if f == "paid_amount" else e[f] != v for f, v in expected.items()) or (
        max_amount is not None and not 0 < flt(e.paid_amount) <= flt(max_amount)
    )
    if differs:
        return frappe._dict(
            action="conflict",
            entries=names,
            reason=_(
                "the Payment Entry carrying this {0} as its Reference No differs in "
                "party, paying bank account, amount, payment type, company or currency"
            ).format(subject),
        )
    return frappe._dict(action="link", entries=names)


def alert_payment_entry_conflict(doc, reason, entries):
    """Tell staff, once, that Ponto executed a payment whose Payment Entry situation is ambiguous
    (#2125): a same-Reference entry that differs, a draft, or several. Nothing is booked and the
    row is not changed, so the hourly poll does not write a new Error Log row each time.

    A row that is ALREADY Executed (the link, reached from the webhook job) is not polled again:
    nothing retries it, so its text says so and names what staff must do instead."""
    names = ", ".join(entries)
    ponto_id = doc.get("ponto_payment_id") or doc.get("ponto_request_id")
    if doc.get("status") == "Executed":
        outcome = (
            f"No Payment Entry was made and the {doc.doctype} was not changed (it stays Executed with no "
            "Payment Entry). Nothing retries it. Action required: open the Payment Entry named above "
            "and correct it or cancel it, then book the payment against the invoice by hand (or have the "
            "executed-payment job re-run for this link once exactly one matching entry remains)."
        )
    else:
        outcome = (
            f"No Payment Entry was made and the {doc.doctype} was not changed. Action required: open the "
            "Payment Entry named above and either correct it (party, amount, company, currency, "
            "submit a draft) or cancel it, so exactly one matching entry carries this name as "
            "its Reference No. The next status refresh then links it, or books one if none is left."
        )
    details = (
        f"{CONFLICT_MARKER}: {doc.doctype} {doc.name} reported EXECUTED by Ponto "
        f"(EUR {flt(doc.amount):,.2f}, Ponto id {ponto_id}), but it cannot be booked "
        f"safely: {reason}. Conflicting Payment Entr{'y' if len(entries) == 1 else 'ies'}: {names}. {outcome}"
    )
    _alert_blocked_once(doc, _CONFLICT_KIND, f"Ponto reports EXECUTED; blocked: {reason}", details)


def _alert_blocked_once(doc, kind, block_text, details):
    frappe.db.get_value(doc.doctype, doc.name, "name", for_update=True)
    if _alert_state_exists(doc, kind.delivered_mark):
        return
    notified = frappe.db.get_value(
        "Notification Log",
        {
            "document_type": doc.doctype,
            "document_name": doc.name,
            "subject": ["like", f"{kind.marker}%"],
        },
        "name",
        for_update=True,
    )
    logged = frappe.db.exists(
        "Error Log",
        {"method": kind.title, "error": ["like", f"{kind.marker}: {doc.doctype} {doc.name} %"]},
    )
    if notified:
        _note_alert_state(doc, kind.delivered_mark, "a Notification Log exists for this alert")
        if logged:
            return
    _note_alert_state(doc, kind.blocked_mark, block_text)

    delivery = {"skipped": "already notified"}
    if not notified:
        from verenigingen.utils.notification_helpers import notify_administrators

        delivery = notify_administrators(
            subject=f"{kind.marker}: {doc.doctype} {doc.name} {kind.subject}",
            message=f"<p>{escape_html(details)}</p>",
            notification_key="ponto_executed_unbookable",  # literal: key discovery greps for it
            document_type=doc.doctype,
            document_name=doc.name,
            exclude_users=["Administrator"],  # ruling 2026-11-01: staff alerts never go to Administrator
            staff_alert=True,
        )
        if delivery.get("notifications_created"):
            _note_alert_state(doc, kind.delivered_mark, "alert delivered")
        elif not _undelivered_logged(doc, kind.marker, kind.undelivered_title):
            _log_undelivered(details, delivery, UNBOOKABLE_KEY, kind.undelivered_title)
    if not logged:
        frappe.log_error(title=kind.title, message=f"{details}\nNotification: {delivery}")


ORPHAN_TITLE = "Ponto payment ORPHANED by a failed submit"


def submit_with_ponto_compensation(doc, submit, delete_at_ponto):
    """Run ``submit`` (the base ``Document._submit``); if it fails after ``before_submit`` created
    something at Ponto (``doc.flags.ponto_created_id``), delete that again and re-raise (#2294).

    Shared by both controllers' ``_submit`` so the body is not duplicated.
    """
    doc.flags.ponto_created_id = None
    try:
        return submit()
    except Exception:
        if doc.flags.ponto_created_id:
            compensate_failed_submit(doc, doc.flags.ponto_created_id, delete_at_ponto)
        raise


class PontoSubmitCompensation:
    """Mixin for the Ponto submittable doctypes: a failed submit deletes what it created at Ponto.

    The doctype names its raising Ponto delete method in ``PONTO_DELETE_METHOD``. It sits before
    ``Document`` in the bases so this ``_submit`` wraps ``Document._submit``.
    """

    PONTO_DELETE_METHOD = ""

    def _submit(self):
        return submit_with_ponto_compensation(self, super()._submit, getattr(self, self.PONTO_DELETE_METHOD))


def compensate_failed_submit(doc, ponto_id, delete_at_ponto):
    """Undo the Ponto create after a submit failed LATER than ``before_submit`` (#2294).

    ``before_submit`` calls Ponto first and Frappe writes the row afterwards, so a failure of
    that write (or of ``on_submit``) leaves a real, unsigned payment at Ponto that no local row
    points at. The caller re-raises the original error; this only cleans up after it.

    ``delete_at_ponto`` is the doctype's own Ponto delete call (the one ``cancel_ponto_payment`` /
    ``cancel_ponto_request`` make on cancel); it raises when Ponto refuses. Then the
    orphan is still there: an Error Log row (MyISAM, so it survives the rollback that follows
    the re-raised error) and the registered staff alert name its Ponto id so someone can delete
    it by hand. No commit here: this runs in the failing request's own transaction.

    The alert is a background job, not an inline ``notify_administrators``: the re-raised error
    makes Frappe roll the request back, which would take an inline Notification Log with it while
    the Staff Alert Event (MyISAM) survived claiming "Delivered" (measured on a real request).
    The Redis push is not part of the database transaction (``enqueue_after_commit`` stays False),
    and the job runs in a worker's own transaction. Same shape as
    ``chapter_security.record_application_security_event``. PRODUCTION NEEDS A WORKER on the
    "short" queue; ``now=frappe.in_test`` runs it inline under test (CI has no workers).

    Never raises: a failure here must not replace the error the caller is about to re-raise.
    """
    try:
        delete_at_ponto()
        return
    except Exception as delete_error:
        reason = str(delete_error)
    details = (
        f"{ORPHAN_TITLE}: {doc.doctype} {doc.name}. Ponto created payment {ponto_id}, the submit then "
        f"failed, and deleting it at Ponto failed too ({reason}). It is unsigned and no local row points at it. "
        f"Action required: delete Ponto id {ponto_id} in Ponto by hand."
    )
    try:
        frappe.log_error(title=ORPHAN_TITLE, message=details)
        frappe.enqueue(
            "verenigingen.verenigingen_payments.ponto.core.submitted_rows.send_ponto_orphan_alert",
            queue="short",
            now=frappe.in_test,
            doctype=doc.doctype,
            name=doc.name,
            ponto_id=ponto_id,
            amount=flt(doc.get("amount")),
            details=details,
        )
    except Exception:
        frappe.log_error(title=f"{ORPHAN_TITLE}: the staff alert itself failed", message=details)


def send_ponto_orphan_alert(doctype, name, ponto_id, amount, details):
    """The background job behind ``compensate_failed_submit``: tell staff which Ponto id to delete."""
    from verenigingen.utils.notification_helpers import notify_administrators

    notify_administrators(
        subject=f"{ORPHAN_TITLE}: {doctype} {name} ({ponto_id})",
        message=f"<p>{escape_html(details)} Amount: EUR {flt(amount):,.2f}.</p>",
        notification_key="ponto_orphaned_payment",  # literal: key discovery greps for it
        document_type=doctype,
        document_name=name,
        exclude_users=["Administrator"],  # ruling 2026-11-01: staff alerts never go to Administrator
        staff_alert=True,
    )
