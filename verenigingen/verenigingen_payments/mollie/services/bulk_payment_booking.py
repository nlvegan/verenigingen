"""Book several Mollie payments in one go, each in its own transaction (#4935).

A deadlock (1213) undoes the whole transaction. While all payments shared one, a deadlock on a later
payment undid the earlier ones, and staff still read that those were processed.
"""

from contextlib import contextmanager
from html import unescape
from typing import Any, Dict, List, Optional, Set, Tuple

import frappe
from frappe import _
from frappe.utils import strip_html

from verenigingen.utils.transaction_errors import release_savepoint_if_present
from verenigingen.verenigingen_payments.core.resilience.job_timeout import is_job_timeout
from verenigingen.verenigingen_payments.services.bank_transaction_creator import get_bank_transaction_creator

from .payment_type_router import get_payment_router

# With any other answer the payment is undone, so nothing of it is left half done
KEPT_STATUSES = ("success", "already_processed", "skipped")


class _OpenPayment:
    """Notices that the database undid the open payment, also when the code below kept the error.

    A deadlock takes the savepoint with it. So does a commit, and the donation path commits halfway:
    the savepoint is checked just before such a commit, and set again after it.
    """

    SAVEPOINT = "bulk_payment_4935"

    def __init__(self):
        self.undone = False
        self.finished = False
        self.savepoint_is_set = False
        self._set()

    def _set(self):
        frappe.db.savepoint(self.SAVEPOINT)
        self.savepoint_is_set = True
        frappe.db.before_commit.add(self._before_commit)

    def _before_commit(self):
        if not self.finished:
            self.check()
            frappe.db.after_commit.add(self._set)

    def check(self) -> bool:
        if self.savepoint_is_set:
            self.undone = not release_savepoint_if_present(self.SAVEPOINT) or self.undone
            self.savepoint_is_set = False
        return self.undone

    def is_undone(self) -> bool:
        """After an error: the savepoint can be gone, and so can the connection (``_undo`` sees that)."""
        try:
            return self.check()
        except Exception:
            return False

    def go_on(self):
        """A deadlock undid nothing of this payment, so watch it from here again."""
        frappe.db.savepoint(self.SAVEPOINT)
        self.savepoint_is_set = True

    def store(self):
        self.finished = True
        frappe.db.commit()


def only_an_audit_row_was_lost():
    """Called by code that commits, then loses an audit row to a lock error, and goes on (#4699).

    Without this a deadlock there reads as "the database undid the open payment", and the steps that
    follow the booking are undone. Outside ``book_payments`` it does nothing.
    """
    open_payment = getattr(frappe.local, "open_mollie_payment", None)
    if open_payment:
        open_payment.go_on()


def _undo() -> bool:
    """Undo what is open. False if the connection was lost; the next statement then uses a new one."""
    try:
        frappe.db.rollback()
        return True
    except Exception:
        frappe.db.close()
        frappe.db.rollback()
        return False


def _book_one_payment(router, payment_id: str) -> Tuple[Dict[str, Any], Optional[str]]:
    """Store this payment or undo it. Returns the result, and the reason to stop if there is one."""
    open_payment, result, error = None, {}, None
    try:
        open_payment = frappe.local.open_mollie_payment = _OpenPayment()
        result = router.route_payment(payment_id, raise_errors=True)
        if not open_payment.check() and result.get("status") in KEPT_STATUSES:
            open_payment.store()
            return result, None
    except Exception as e:
        error, trace = e, frappe.get_traceback()
    finally:
        frappe.local.open_mollie_payment = None

    undone = open_payment and open_payment.is_undone()
    connected = _undo()
    stopped = None
    if error and is_job_timeout(error):
        stopped = _("The time limit was reached.")
    elif not connected:
        stopped = _("The connection to the database was lost.")
    elif undone:
        stopped = _("Another process changed the same records, so the database undid the open payment.")

    if error:
        frappe.log_error(title="Mollie Bulk Payment Discovery", message=f"Payment {payment_id}: {trace}")
    text = str(error) if error else result.get("error") or result.get("message")
    # Not the names of documents in the result: those were undone
    return {
        "payment_id": payment_id,
        "payment_type": result.get("payment_type", "unknown"),
        "status": "error",
        "error": text or stopped or _("Unknown error"),
    }, stopped


def _booked_payments(payment_ids: List[str]) -> Set[str]:
    """The payments with a submitted Payment Entry, or a submitted Bank Transaction on the Mollie account."""
    creator = get_bank_transaction_creator()
    config = creator.get_mollie_bank_account_config()
    if config.get("error"):
        frappe.throw(
            _("Mollie bank account configuration could not be resolved: {0}").format(config["error"])
        )
    entries = frappe.get_all(
        "Payment Entry", filters={"reference_no": ["in", payment_ids], "docstatus": 1}, pluck="reference_no"
    )
    return {*entries, *creator.find_mollie_bank_transactions(payment_ids, config=config, docstatus=1)}


@contextmanager
def separate_messages():
    """Inside, ``frappe.local.message_log`` has only the messages of this block; after it, the earlier ones.

    A message that stays in the log is sent with the answer. Frappe then closes the page's own dialog, so
    staff would not see the results.
    """
    earlier, frappe.local.message_log = frappe.local.message_log, []
    try:
        yield
    finally:
        frappe.local.message_log = earlier


def _message_texts(error: Optional[str]) -> List[str]:
    """The messages as plain text, without the one that repeats the error."""

    def plain(message) -> str:
        if isinstance(message, (list, tuple)):
            return " ".join(plain(part) for part in message)
        return unescape(strip_html(str(message)))

    texts = [plain(entry["message"]) for entry in frappe.local.message_log]
    return [text for text in texts if text != plain(error)]


def book_payments(payment_ids: List[str]) -> Dict[str, Any]:
    """Book the payments one by one, and answer from what is stored.

    An error of one payment undoes that payment, and the next one is tried. After a deadlock, a lost
    connection or a job timeout the rest is not tried.
    """
    payment_ids = list(dict.fromkeys(payment_ids))
    router = get_payment_router()
    frappe.db.commit()  # what the request did before this is not undone with a payment

    details, stopped = [], None
    for payment_id in payment_ids:
        with separate_messages():
            detail, stopped = _book_one_payment(router, payment_id)
            detail["messages"] = _message_texts(detail.get("error"))
        details.append(detail)
        # The donation path answers Mollie's webhook with 503; the page would then show no result at all
        frappe.local.response.pop("http_status_code", None)
        frappe.local.response_headers.pop("Retry-After", None)
        if stopped:
            break
    details += [{"payment_id": p, "status": "not_tried"} for p in payment_ids[len(details) :]]

    booked = _booked_payments(payment_ids)
    for detail in details:
        detail["booked"] = detail["payment_id"] in booked
        if detail["status"] in ("success", "already_processed") and not detail["booked"]:
            detail.update(status="error", error=_("No submitted booking was found; there can be a draft"))

    statuses = [detail["status"] for detail in details]
    return {
        "total": len(details),
        "processed": statuses.count("success"),
        "errors": statuses.count("error"),
        "skipped": statuses.count("skipped"),
        "already_processed": statuses.count("already_processed"),
        "not_tried": statuses.count("not_tried"),
        "stopped": stopped,
        "details": details,
    }
