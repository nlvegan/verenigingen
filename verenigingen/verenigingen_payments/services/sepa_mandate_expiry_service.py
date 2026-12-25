"""Daily job that sets SEPA mandates past their end date to Expired (#4905).

The status was only worked out again when somebody saved the mandate, so a mandate could stay Active for
months after its end date. Collection does not wait for this job: `mandate_candidates` refuses such a
mandate on its own. This job makes the stored status right, so that lists, links and reports are too.

Each mandate is saved as a document, so the lifecycle service decides on the status, and the member link,
the history and the audit row follow. Only Active mandates: that is the status that says "may be collected".
Staff are told once per mandate, when the member has no other one for the same purpose. Members get no mail.

THE BRAKE. Expired cannot be undone, and a wrong end date (an import, a typing error in many records) looks
just like a right one. So when more than MAX_WITHOUT_CONFIRMATION mandates would expire in one run, nothing
changes and staff are told, and reminded once a week (#4927). It stays that way, also when some dates are
corrected, until staff confirm (`api/sepa_mandate_expiry.py`, a button on the list) or no mandate that they
were told about is left. A confirmation is for the end date that staff saw. When the date has changed since,
the mandate waits again.
"""

import frappe
from frappe import _
from frappe.utils import (
    add_days,
    escape_html,
    formatdate,
    get_url_to_form,
    get_url_to_list,
    getdate,
    now,
    today,
)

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
# With the end date in it: once the date is corrected, the note says nothing about the mandate any more.
HELD_NOTE = "The end date {end_date} has passed. Not set to Expired yet: staff were asked to confirm."
CONFIRMED_NOTE = "The end date {end_date} has passed. Staff confirmed that the mandate can be set to Expired."
MAX_WITHOUT_CONFIRMATION = 10
REMIND_AFTER_DAYS = 7
CONFIRM_LABEL = "Expire Ended Mandates"  # the button in sepa_mandate_list.js
REPORT_REFERENCE = "sepa_mandates_expired"
HELD_REFERENCE = "sepa_mandates_held"
LISTED_IN_REPORT = 100


def expire_ended_mandates() -> dict:
    """Expire every Active mandate whose end date has passed, and tell staff who has none left.

    Commits after each mandate: the first run can find many, and what is done must survive a timeout.
    A mandate that cannot be saved is logged, tried again the next day, and does not stop the others.
    A lock error or a job timeout ends the run. With the brake on, only confirmed mandates are expired.
    """
    ended = ended_mandates()
    waiting = [mandate for mandate in ended if not mandate.confirmed]
    brake = len(waiting) > MAX_WITHOUT_CONFIRMATION or any(
        mandate.held or mandate.confirmed_for_another_date for mandate in waiting
    )
    expired, failed = [], []
    for name, end_date in [(m.name, m.expiry_date) for m in ended if m.confirmed or not brake]:
        try:
            if _expire(name, end_date):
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
    if brake:
        reported += _ask_staff_to_confirm(waiting)
    frappe.db.commit()
    return {
        "expired": expired,
        "failed": failed,
        "reported": reported,
        "held": [mandate.name for mandate in waiting] if brake else [],
    }


def ended_mandates(names=None) -> list:
    """The Active mandates past their end date (or those in `names`), and what staff know about each.

    `held` is the day they were last told about this end date, or None. `confirmed` is for this end date;
    `confirmed_for_another_date` means that the date changed after the confirmation.
    """
    # Frappe reads an empty date in "<" as 0001-01-01, so "is set" is needed too.
    filters = [["status", "=", "Active"], ["expiry_date", "is", "set"], ["expiry_date", "<", today()]]
    if names is not None:
        filters.append(["name", "in", names])
    mandates = frappe.get_all(
        "SEPA Mandate",
        filters=filters,
        fields=["name", "mandate_id", "member", "account_holder_name", "expiry_date", *PURPOSE_FLAGS],
        order_by="expiry_date asc, name asc",
    )
    notes = {mandate.name: {} for mandate in mandates}
    if mandates:
        for note in frappe.get_all(
            "Comment",
            filters={
                "reference_doctype": "SEPA Mandate",
                "reference_name": ["in", list(notes)],
                "comment_type": "Info",
            },
            fields=["reference_name", "content", "modified"],
            order_by="modified asc",
        ):
            notes[note.reference_name][note.content] = getdate(note.modified)
    any_confirmation = CONFIRMED_NOTE.partition("{end_date}")[2]
    for mandate in mandates:
        of_mandate = notes[mandate.name]
        mandate.held = of_mandate.get(_note(HELD_NOTE, mandate))
        mandate.confirmed = _note(CONFIRMED_NOTE, mandate) in of_mandate
        mandate.confirmed_for_another_date = not mandate.confirmed and any(
            content.endswith(any_confirmation) for content in of_mandate
        )
    return mandates


def _note(text, mandate) -> str:
    return text.format(end_date=mandate.expiry_date)


def _expire(name, end_date) -> bool:
    """Save one mandate, so that the lifecycle service sets it to Expired. False when that is not needed.

    `end_date` is the date in the list that decided. With another one, also a passed one, the next run decides.
    """
    mandate = frappe.get_doc("SEPA Mandate", name, for_update=True)
    if (
        mandate.status != "Active"
        or not mandate_past_end_date(mandate.expiry_date)
        or getdate(mandate.expiry_date) != getdate(end_date)
    ):
        return False  # changed since the list was read
    mandate.save()
    errors = mandate.flags.get("lifecycle_errors")
    if errors:
        frappe.throw("; ".join(errors))
    # Who confirmed has seen the mandate on the list, so there is no second message about it.
    confirmed = frappe.db.exists(
        "Comment",
        {
            "reference_doctype": "SEPA Mandate",
            "reference_name": name,
            "comment_type": "Info",
            "content": _note(CONFIRMED_NOTE, mandate),
        },
    )
    mandate.add_comment("Info", EXPIRED_AND_HANDLED_NOTE if confirmed else EXPIRED_NOTE)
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
    if without and not _send(
        f"{len(without)} SEPA mandate(s) ended, and there is no other one", _report(without), REPORT_REFERENCE
    ):
        return []  # nobody was told: the notes stay, and the next run tries again
    frappe.db.set_value(
        "Comment", {"name": ["in", [note.name for note in notes]]}, "content", EXPIRED_AND_HANDLED_NOTE
    )
    return [mandate.name for mandate in without]


def _ask_staff_to_confirm(waiting) -> list:
    """At most one message a run: about the mandates that staff have not heard of yet, or a reminder.

    The reminder names every waiting mandate. It is due when staff last heard of one of them a week ago.
    """
    new = [mandate for mandate in waiting if not mandate.held]
    held = [mandate for mandate in waiting if mandate.held]
    reminder = any(mandate.held <= getdate(add_days(today(), -REMIND_AFTER_DAYS)) for mandate in held)
    listed = waiting if reminder else new
    subject = f"{len(waiting)} SEPA mandates are past their end date: please check and confirm"
    if reminder:
        subject = f"Reminder: {subject}"
    if not listed or not _send(subject, _question(listed, len(waiting), reminder), HELD_REFERENCE):
        return []
    for mandate in new:
        hold(mandate)
    if reminder:
        for mandate in held:
            frappe.db.set_value(
                "Comment",
                {
                    "reference_doctype": "SEPA Mandate",
                    "reference_name": mandate.name,
                    "comment_type": "Info",
                    "content": _note(HELD_NOTE, mandate),
                },
                "modified",
                now(),
                update_modified=False,
            )
    return [mandate.name for mandate in listed]


def hold(mandate) -> None:
    """Note on the mandate that staff were told about this end date and that it waits for their answer."""
    frappe.get_doc("SEPA Mandate", mandate.name).add_comment("Info", _note(HELD_NOTE, mandate))


def confirm(mandate) -> None:
    """Note on the mandate that staff confirmed this end date."""
    frappe.get_doc("SEPA Mandate", mandate.name).add_comment("Info", _note(CONFIRMED_NOTE, mandate))


def reason_not_waiting(name) -> str:
    """Why a mandate that staff saw on the list is not on it any more."""
    mandate = frappe.db.get_value("SEPA Mandate", name, ["status", "expiry_date"], as_dict=True)
    if not mandate:
        return _("it does not exist any more")
    if mandate.status != "Active":
        return _("its status is {0}").format(_(mandate.status))
    if not mandate.expiry_date:
        return _("it has no end date any more")
    return _("it now ends on {0}").format(formatdate(mandate.expiry_date))


def _send(subject, message, reference) -> bool:
    try:
        result = notify_administrators(
            subject=subject,
            message=message,
            notification_key="sepa_monitoring_alert",
            document_type="Notification Log",  # without a document: the bell opens the message itself
            event_reference=f"{reference}:{today()}",
            exclude_users=["Administrator"],
            staff_alert=True,
        )
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:  # swallow-ok: caller-checks (not sent: sent again next run)
        reraise_if_job_timeout(e)
        frappe.log_error(title="SEPA mandate expiry report failed", message=frappe.get_traceback())
        return False
    return was_delivered(result)


def _mandates_without_successor(names) -> list:
    """Those of the Expired mandates for which the member has no usable mandate for the same purpose."""
    mandates = frappe.get_all(
        "SEPA Mandate",
        filters={"name": ["in", names], "status": "Expired"},
        fields=["name", "mandate_id", "member", "account_holder_name", "expiry_date", *PURPOSE_FLAGS],
        order_by="expiry_date desc, name asc",
    )
    set_missing_purposes(mandates)
    return [mandate for mandate in mandates if mandate.missing]


def set_missing_purposes(mandates) -> None:
    """Set `missing` on each: its purposes for which the member has no usable mandate."""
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
    for mandate in mandates:
        mandate.missing = [
            PURPOSE_LABELS[purpose]
            for purpose in PURPOSE_FLAGS
            if mandate[purpose] and (mandate.member, purpose) not in covered
        ]


def set_holder_names(mandates) -> None:
    """Set `holder` on each: the member with the member number, or else the account holder."""
    names = dict(
        frappe.get_all(
            "Member",
            filters={"name": ["in", [m.member for m in mandates if m.member] or [""]]},
            fields=["name", "full_name"],
            as_list=True,
        )
    )
    for mandate in mandates:
        if mandate.member:
            mandate.holder = f"{names.get(mandate.member) or mandate.member} ({mandate.member})"
        else:
            mandate.holder = mandate.account_holder_name or mandate.name


def _report(mandates) -> str:
    set_holder_names(mandates)
    lines = []
    for mandate in mandates[:LISTED_IN_REPORT]:
        if mandate.member:
            link = get_url_to_form("Member", mandate.member)
        else:
            link = get_url_to_form("SEPA Mandate", mandate.name)
        lines.append(
            f'<li><a href="{escape_html(link)}">{escape_html(mandate.holder)}</a>: mandate '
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


def _question(listed, total, reminder=False) -> str:
    """The message about the brake: `listed` of the `total` waiting mandates are in it. No IBAN in it."""
    set_holder_names(listed)
    set_missing_purposes(listed)
    lines = []
    for mandate in listed[:LISTED_IN_REPORT]:
        link = get_url_to_form("SEPA Mandate", mandate.name)
        other = "no other mandate" if mandate.missing else "there is another mandate"
        lines.append(
            f'<li>{escape_html(mandate.holder)}: mandate <a href="{escape_html(link)}">'
            f"{escape_html(mandate.mandate_id)}</a> ended on {formatdate(mandate.expiry_date)} ({other})</li>"
        )
    if len(listed) > LISTED_IN_REPORT:
        lines.append(f"<li>and {len(listed) - LISTED_IN_REPORT} more: the button below shows them all</li>")
    if reminder:
        heading = "Still waiting for an answer. This message comes once a week until none is left:"
    elif total > len(listed):
        heading = f"New on the list: You had a message about the other {total - len(listed)} before."
    else:
        heading = "New on the list:"
    return (
        f"<p>{total} SEPA mandates have status Active, but their end date has passed. That is more than usual, "
        "or some of them were already waiting, or an end date changed after it was confirmed. So nothing was "
        "changed: an expired mandate cannot be made "
        "active again. Nothing is collected on these mandates meanwhile. The members were not told.</p>"
        "<p><b>Is an end date wrong?</b> Open the mandate, correct Expiry Date or make it empty, and save. "
        "Saving a mandate without correcting a passed date makes it Expired. After the correction it is "
        "collected again.</p>"
        "<p><b>Are the other dates right?</b> Ask these members for a new mandate if they have none. Then open "
        f'the <a href="{escape_html(get_url_to_list("SEPA Mandate"))}">list of SEPA Mandates</a> and choose '
        f"<b>{CONFIRM_LABEL}</b> in the menu. Until then, no mandate is set to Expired automatically.</p>"
        f"<p>{heading}</p><ul>{''.join(lines)}</ul>"
    )
