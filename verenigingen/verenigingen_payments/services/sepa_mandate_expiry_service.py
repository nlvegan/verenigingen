"""Daily job that sets SEPA mandates past their end date to Expired (#4905).

The status was only worked out again when somebody saved the mandate, so a mandate could stay Active for
months after its end date. Collection does not wait for this job: `mandate_candidates` refuses such a
mandate on its own. This job makes the stored status right, so that lists, links and reports are too.

Each mandate is saved as a document, so the lifecycle service decides on the status, and the member link,
the history and the audit row follow. Only Active mandates: that is the status that says "may be collected".
Staff are told once per mandate, when the member has no other one for the same purpose. Members get no mail.
"""

import frappe
from frappe.utils import escape_html, formatdate, get_url_to_form, today

from verenigingen.utils.notification_helpers import notify_administrators, was_delivered
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.utils.mandate_candidates import (
    PURPOSE_FLAGS,
    PURPOSE_LABELS,
    mandate_past_end_date,
)

# Comments on the mandate. The first is stored together with the new status, so a run that is cut short
# leaves nothing unreported: the next run handles it and turns it into the second.
EXPIRED_NOTE = "Set to Expired automatically: the end date has passed. The message to staff is not sent yet."
EXPIRED_AND_HANDLED_NOTE = "Set to Expired automatically: the end date has passed."
REPORT_REFERENCE = "sepa_mandates_expired"
LISTED_IN_REPORT = 100


def expire_ended_mandates() -> dict:
    """Expire every Active mandate whose end date has passed, and tell staff who has none left.

    Commits after each mandate: the first run can find many, and what is done must survive a timeout.
    A mandate that cannot be saved is logged, tried again the next day, and does not stop the others.
    A lock error or a job timeout ends the run.
    """
    # Frappe reads an empty date in "<" as 0001-01-01, so "is set" is needed too.
    ended = frappe.get_all(
        "SEPA Mandate",
        filters=[
            ["status", "=", "Active"],
            ["expiry_date", "is", "set"],
            ["expiry_date", "<", today()],
        ],
        pluck="name",
        order_by="expiry_date asc, name asc",
    )
    expired, failed = [], []
    for name in ended:
        try:
            if _expire(name):
                expired.append(name)
            frappe.db.commit()
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            # Safe for the whole transaction: every mandate before this one is committed.
            frappe.db.rollback()
            frappe.log_error(
                title="SEPA mandate could not be set to Expired",
                message=f"SEPA Mandate {name} is past its end date: {e}\n\n{frappe.get_traceback()}",
            )
            frappe.db.commit()
            failed.append(name)
    reported = _tell_staff()
    frappe.db.commit()
    return {"expired": expired, "failed": failed, "reported": reported}


def _expire(name) -> bool:
    """Save one mandate, so that the lifecycle service sets it to Expired. False when that is not needed."""
    mandate = frappe.get_doc("SEPA Mandate", name, for_update=True)
    if mandate.status != "Active" or not mandate_past_end_date(mandate.expiry_date):
        return False  # changed since the list was read
    mandate.save()
    errors = mandate.flags.get("lifecycle_errors")
    if errors:
        frappe.throw("; ".join(errors))
    mandate.add_comment("Info", EXPIRED_NOTE)
    # The audit hook logs a deadlock and goes on, but that deadlock undid the save as well.
    if frappe.db.get_value("SEPA Mandate", name, "status") != "Expired":
        raise frappe.QueryDeadlockError(f"the status of SEPA Mandate {name} was not stored")
    return True


def _tell_staff() -> list:
    """One message about the mandates that staff have not heard of yet. Returns the mandates in it."""
    notes = frappe.get_all(
        "Comment",
        filters={"reference_doctype": "SEPA Mandate", "comment_type": "Info", "content": EXPIRED_NOTE},
        fields=["name", "reference_name"],
    )
    if not notes:
        return []
    without = _mandates_without_successor([note.reference_name for note in notes])
    if without:
        try:
            result = notify_administrators(
                subject=f"{len(without)} SEPA mandate(s) ended, and there is no other one",
                message=_report(without),
                notification_key="sepa_monitoring_alert",
                document_type="Notification Log",  # without a document: the bell opens the message itself
                event_reference=f"{REPORT_REFERENCE}:{today()}",
                exclude_users=["Administrator"],
                staff_alert=True,
            )
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:  # swallow-ok: caller-checks (no result: sent again next run)
            reraise_if_job_timeout(e)
            result = None
            frappe.log_error(title="SEPA mandate expiry report failed", message=frappe.get_traceback())
        if not was_delivered(result):
            return []  # nobody was told: the notes stay, and the next run tries again
    frappe.db.set_value(
        "Comment", {"name": ["in", [note.name for note in notes]]}, "content", EXPIRED_AND_HANDLED_NOTE
    )
    return [mandate.name for mandate in without]


def _mandates_without_successor(names) -> list:
    """Those of the Expired mandates for which the member has no usable mandate for the same purpose."""
    mandates = frappe.get_all(
        "SEPA Mandate",
        filters={"name": ["in", names], "status": "Expired"},
        fields=["name", "mandate_id", "member", "account_holder_name", "expiry_date", *PURPOSE_FLAGS],
        order_by="expiry_date desc, name asc",
    )
    members = [mandate.member for mandate in mandates if mandate.member]
    covered = {
        (row.member, purpose)
        for row in frappe.get_all(
            "SEPA Mandate",
            filters={"member": ["in", members or [""]], "status": "Active"},
            fields=["member", "expiry_date", *PURPOSE_FLAGS],
        )
        if not mandate_past_end_date(row.expiry_date)
        for purpose in PURPOSE_FLAGS
        if row[purpose]
    }
    without = []
    for mandate in mandates:
        mandate.missing = [
            PURPOSE_LABELS[purpose]
            for purpose in PURPOSE_FLAGS
            if mandate[purpose] and (mandate.member, purpose) not in covered
        ]
        if mandate.missing:
            without.append(mandate)
    return without


def _report(mandates) -> str:
    names = dict(
        frappe.get_all(
            "Member",
            filters={"name": ["in", [m.member for m in mandates if m.member] or [""]]},
            fields=["name", "full_name"],
            as_list=True,
        )
    )
    lines = []
    for mandate in mandates[:LISTED_IN_REPORT]:
        if mandate.member:
            who = f"{names.get(mandate.member) or mandate.member} ({mandate.member})"
            link = get_url_to_form("Member", mandate.member)
        else:
            who = mandate.account_holder_name or mandate.name
            link = get_url_to_form("SEPA Mandate", mandate.name)
        lines.append(
            f'<li><a href="{escape_html(link)}">{escape_html(who)}</a>: mandate '
            f"{escape_html(mandate.mandate_id)} for {', '.join(mandate.missing)} ended on "
            f"{formatdate(mandate.expiry_date)}</li>"
        )
    if len(mandates) > LISTED_IN_REPORT:
        lines.append(
            f"<li>and {len(mandates) - LISTED_IN_REPORT} more: SEPA Mandates with status Expired</li>"
        )
    return (
        "<p>The end date of these SEPA mandates has passed, and there is no other active mandate for the "
        "same purpose. Nothing is collected by direct debit until there is a new mandate. An expired "
        "mandate cannot be made active again. The members were not told.</p>"
        f"<ul>{''.join(lines)}</ul>"
    )
