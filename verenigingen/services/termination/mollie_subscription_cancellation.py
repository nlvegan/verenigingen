"""Stop the member's Mollie dues subscription after a termination (#4861).

Mollie collects a subscription by itself, so without this it goes on after the member has left.

1. While a termination is executed, ``note_subscription`` writes the member's subscription id on the
   request, in the same transaction. Mollie is not called: a rollback must not leave a real
   subscription cancelled, and an outage at Mollie must not stop a termination.
2. After the commit, a job runs ``cancel_noted_subscription`` for that request.
3. Every day ``retry_open_cancellations`` queues the job again for the requests that are still Pending.
   That covers a failure as well as a lost job.

Only requests with a noted subscription are looked at, so terminations from before this change are
never touched. Only the noted id is cancelled: a member who rejoined keeps the new subscription.

"Cancelled" is only recorded when Mollie proves it: the subscription is canceled or completed, Mollie
accepted the cancellation, it is gone right after our cancellation, or the customer was deleted.
"""

from functools import partial

import frappe
from frappe.utils import escape_html
from rq.timeouts import BaseTimeoutException

from verenigingen.utils.notification_helpers import notify_administrators
from verenigingen.utils.staff_alert_events import close_event
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import exception_chain
from verenigingen.verenigingen_payments.utils.mollie_customer_id_list import split_mollie_customer_ids

REQUEST = "Membership Termination Request"
ALERT_KEY = "termination_subscription_not_cancelled"  # as in _alert

PENDING = "Pending"
CANCELLED = "Cancelled"
NOT_CANCELLED = "Not Cancelled"  # trying again would not help: staff must look

LEFT_STATUSES = ("Quit", "Banned", "Deceased")
# Any other status, also "suspended", may still collect or start to collect again.
ENDED_AT_MOLLIE = ("canceled", "completed")

# Answers of _find_subscription, next to a subscription
NOT_FOUND = "not found"
CUSTOMER_DELETED = "customer deleted"

# The job tries every day, but staff are only told at these attempts: now, after a week, after a month.
ATTEMPTS_THAT_ALERT = (1, 7, 30)


# metadata.created_from of the two donation flows in payment_gateways.py
DONATION_ORIGINS = ("direct_subscription", "donation_agreement")


class StaffMustDecide(Exception):
    """The job must not cancel the noted subscription, or cannot find it. Tomorrow will be no different."""


# ---- at the termination ------------------------------------------------------------------------


def note_subscription(request):
    """Note the subscription on the request and queue its cancellation for after the commit.

    The local ``subscription_status`` is not consulted: the MijnRood sync sets it to "canceled" for
    every member who left, without asking Mollie.
    """
    member = frappe.db.get_value(
        "Member", request.member, ["mollie_subscription_id", "mollie_customer_id"], as_dict=True
    )
    subscription_id = (member and member.mollie_subscription_id or "").strip()
    if not subscription_id:
        return
    # An earlier termination of this member takes care of it, or did (#5051)
    if frappe.db.exists(
        REQUEST,
        {
            "name": ["!=", request.name],
            "member": request.member,
            "status": "Executed",
            "mollie_subscription_id": subscription_id,
            "mollie_cancellation_status": ["in", [PENDING, CANCELLED]],
        },
    ):
        return
    # db_set, because these ids have permlevel 1: a save by staff would put the old values back.
    request.db_set(
        {
            "mollie_subscription_id": subscription_id,
            "mollie_customer_id": member.mollie_customer_id,
            "mollie_cancellation_status": PENDING,
        },
        update_modified=False,
    )
    # Not enqueue_after_commit: that contacts Redis right away, so a queue that is down or full would
    # stop the termination. A failure after the commit is logged, and the daily job tries again.
    frappe.db.after_commit.add(partial(_queue, request.name))


def _queue(request_name):
    frappe.enqueue(f"{__name__}.cancel_noted_subscription", request_name=request_name)


# ---- jobs --------------------------------------------------------------------------------------


def retry_open_cancellations():
    """Daily: queue every cancellation that is still open."""
    if not _mollie_is_set_up():
        return
    for name in frappe.get_all(
        REQUEST, filters={"status": "Executed", "mollie_cancellation_status": PENDING}, pluck="name"
    ):
        _queue(name)


def cancel_noted_subscription(request_name):
    """Job: cancel the noted subscription at Mollie and record the result. Safe to run twice."""
    request = frappe.db.get_value(
        REQUEST,
        {"name": request_name, "status": "Executed", "mollie_cancellation_status": PENDING},
        ["name", "member", "mollie_subscription_id", "mollie_customer_id"],
        as_dict=True,
    )
    if not request or not _mollie_is_set_up():
        return

    try:
        _refuse_if_used_elsewhere(request)
        outcome = _cancel_at_mollie(request)
    except StaffMustDecide as reason:
        _record_not_cancelled(request, str(reason))
    except Exception as error:  # non-resumable-ok: the next line re-raises them
        _reraise_lock_or_timeout(error)
        _record_failure(request, str(error))
    else:
        _record_cancelled(request, outcome)


def _mollie_is_set_up():
    return bool(frappe.get_single("Mollie Settings").get_active_api_key())


def _reraise_lock_or_timeout(error):
    """MollieClient turns every error into a MolliePaymentError; these must keep their type."""
    for cause in exception_chain(error):
        if isinstance(cause, (*NON_RESUMABLE_DB_ERRORS, BaseTimeoutException)):
            raise cause


# ---- Mollie ------------------------------------------------------------------------------------


def _refuse_if_used_elsewhere(request):
    """Raise StaffMustDecide when the app knows that somebody still wants this subscription."""
    subscription_id = request.mollie_subscription_id
    users = frappe.get_all(
        "Member",
        filters={"mollie_subscription_id": subscription_id, "status": ["not in", LEFT_STATUSES]},
        pluck="name",
    )
    if request.member in users:
        raise StaffMustDecide("the member is active again and still has this subscription")
    if users:
        raise StaffMustDecide(f"member {', '.join(users)} has the same subscription")
    for doctype in ("Donation", "Donor"):
        name = frappe.db.get_value(doctype, {"mollie_subscription_id": subscription_id}, "name")
        if name:
            raise StaffMustDecide(f"it is the subscription of {doctype} {name}")


def _refuse_if_not_dues(subscription, member):
    """Raise StaffMustDecide when Mollie's metadata says that it is not for the dues of this member.

    What the app writes when it creates a subscription:

    - dues, also after an amendment: ``member_id``, ``subscription_type`` "membership_dues" and
      ``reference_doctype``/``reference_docname``;
    - donations: ``created_from`` "direct_subscription" or "donation_agreement", ``donation_id`` (empty
      when there is no Donation yet), and for an agreement ``donor_id``;
    - for a Donor: ``reference_docname`` is the Donor;
    - the debug, bulk and recreation pages: only ``created_via``; the payment API: nothing.

    The last group, and a subscription from before this app, do not say whose they are. Then the member
    record decides: it has this id as the member's own, and no other record in the app has it.
    """
    metadata = subscription.metadata if isinstance(subscription.metadata, dict) else {}
    if (
        metadata.get("donation_id")
        or metadata.get("donor_id")
        or metadata.get("created_from") in DONATION_ORIGINS
        or metadata.get("subscription_type") == "recurring_donation"  # what an older version wrote
    ):
        raise StaffMustDecide("according to Mollie it is a donation subscription")
    for owner in (metadata.get("member_id"), metadata.get("reference_docname")):
        if owner and owner != member:
            raise StaffMustDecide(f"according to Mollie it belongs to {owner}")


def _cancel_at_mollie(request):
    """Cancel the subscription and return what happened. Raises when it may still be active."""
    from verenigingen.verenigingen_payments.mollie.services.subscription_service import SubscriptionService

    customer_ids = split_mollie_customer_ids(request.mollie_customer_id)
    if not customer_ids:
        raise ValueError("the member has no Mollie customer id")

    service = SubscriptionService()
    # A member can have several customer ids; the subscription is under one of them.
    problem = None
    searched = []
    for customer_id in customer_ids:
        try:
            subscription = _find_subscription(service, customer_id, request.mollie_subscription_id)
        except Exception as error:  # non-resumable-ok: the next line re-raises them
            _reraise_lock_or_timeout(error)
            problem = problem or error
            continue
        if subscription == CUSTOMER_DELETED:
            continue
        if subscription == NOT_FOUND:
            searched.append(customer_id)
            continue
        if subscription.status in ENDED_AT_MOLLIE:
            return f"had already ended at Mollie ({subscription.status})"
        _refuse_if_not_dues(subscription, request.member)
        return _cancel_live_subscription(service, customer_id, request)
    if problem:
        raise problem
    if searched:
        # The ids do not belong together: an import can replace the one and keep the other. So the
        # subscription may go on under another customer. The noted ids do not change, so no retry.
        raise StaffMustDecide(
            f"Mollie does not have {request.mollie_subscription_id} under customer {', '.join(searched)}, "
            f"so it may still collect under another customer"
        )
    return "ended when the customer was deleted at Mollie"


def _find_subscription(service, customer_id, subscription_id):
    """The subscription, NOT_FOUND under this customer, or CUSTOMER_DELETED. Raises on anything else."""
    from verenigingen.verenigingen_payments.mollie.exceptions import MolliePaymentError

    try:
        return service.client.get_subscription(customer_id, subscription_id)
    except MolliePaymentError as error:
        # 410: the customer was deleted, with its subscriptions.
        if _http_status(error) == 410:
            return CUSTOMER_DELETED
        if _http_status(error) != 404:
            raise
    # Raises when the 404 was about the customer. This Mollie account never had it: probably a wrong
    # API key, and that can be repaired, so it is tried again.
    service.client.get_customer(customer_id)
    return NOT_FOUND


def _http_status(error):
    return getattr(error.original_error, "status", None)


def _cancel_live_subscription(service, customer_id, request):
    subscription_id = request.mollie_subscription_id
    try:
        # record_owner_cancel=False: it stamps the member named in Mollie's metadata, also when that
        # member has another subscription by now. _record_cancelled compares the id first.
        service.cancel_subscription(
            customer_id, subscription_id, reason=f"Termination {request.name}", record_owner_cancel=False
        )
    except Exception as error:  # non-resumable-ok: the next line re-raises them
        _reraise_lock_or_timeout(error)
        # Only the answer may be lost, or somebody else cancelled it just now: ask again. "Not found" is
        # proof here, unlike before: a moment ago the subscription was under this same customer.
        subscription = _find_subscription(service, customer_id, subscription_id)
        gone = subscription in (NOT_FOUND, CUSTOMER_DELETED)
        if not gone and subscription.status not in ENDED_AT_MOLLIE:
            raise
    return "was cancelled at Mollie"


# ---- recording ---------------------------------------------------------------------------------


def _record_cancelled(request, outcome):
    # Member before request row: the lock order of #4630.
    member = frappe.db.get_value(
        "Member",
        request.member,
        ["status", "mollie_subscription_id", "subscription_status", "subscription_cancelled_date"],
        as_dict=True,
        for_update=True,
    )
    doc = _lock_open_request(request)
    if not doc:
        return
    _update_member(request, member)
    note = f"The Mollie subscription for the dues {outcome}. The Mollie mandate was not revoked."
    donations = _donation_subscriptions(request)
    if donations:
        note += f" The donation subscription of the same person was left as it is: {', '.join(donations)}."
    replacement = _unhandled_replacement(request, member)
    if replacement:
        note += _replacement_note(replacement)
        _add_note(doc, "Mollie Subscription Not Cancelled", note, mollie_cancellation_status=NOT_CANCELLED)
        _alert(request, note)
        return
    _add_note(doc, "Mollie Subscription Cancelled", note, mollie_cancellation_status=CANCELLED)
    # After the commit, because the event is stored at once and a rollback would not open it again.
    frappe.db.after_commit.add(partial(close_event, ALERT_KEY, REQUEST, request.name))


def _replacement_note(replacement):
    return (
        f" But the member record now has another subscription, {replacement}, for example after an "
        f"amendment. It was not cancelled, so Mollie may still collect the dues."
    )


def _unhandled_replacement(request, member):
    """The id of another subscription of a member who is still gone, when no termination noted it."""
    if not member or member.status not in LEFT_STATUSES:
        return None
    current = (member.mollie_subscription_id or "").strip()
    if not current or current == request.mollie_subscription_id:
        return None
    noted = frappe.db.exists(REQUEST, {"member": request.member, "mollie_subscription_id": current})
    return None if noted else current


def _record_not_cancelled(request, reason):
    doc = _lock_open_request(request)
    if not doc:
        return
    note = f"The Mollie subscription was not cancelled, and this is not tried again: {reason}."
    member = frappe.db.get_value("Member", request.member, ["status", "mollie_subscription_id"], as_dict=True)
    replacement = _unhandled_replacement(request, member)
    if replacement:
        note += _replacement_note(replacement)
    _add_note(doc, "Mollie Subscription Not Cancelled", note, mollie_cancellation_status=NOT_CANCELLED)
    _alert(request, note)


def _record_failure(request, error):
    doc = _lock_open_request(request)
    if not doc:
        return
    attempts = doc.mollie_cancellation_attempts + 1
    if attempts not in ATTEMPTS_THAT_ALERT:
        doc.db_set("mollie_cancellation_attempts", attempts, update_modified=False)
        return
    note = (
        f"The Mollie subscription could not be cancelled (attempt {attempts}), so Mollie may still collect "
        f"the dues. This is tried again every day. Error: {error}"
    )
    if attempts == ATTEMPTS_THAT_ALERT[-1]:
        note += " This is the last message: please cancel the subscription in the Mollie dashboard."
    _add_note(doc, "Mollie Subscription Not Cancelled", note, mollie_cancellation_attempts=attempts)
    _alert(request, note)


def _lock_open_request(request):
    """The locked request, or None when another run of the job has finished it meanwhile."""
    doc = frappe.get_doc(REQUEST, request.name, for_update=True)
    return doc if doc.mollie_cancellation_status == PENDING else None


def _add_note(doc, action, details, **values):
    """Add only the audit row, not a save(): that would run the hooks and validations of the form."""
    doc.add_audit_entry(action, details, is_system=True)
    doc.audit_trail[-1].db_insert()
    doc.db_set(values)  # also moves `modified`: a form opened before this must not be saved over the row


def _update_member(request, member):
    """Record the cancellation on the member, unless the member has another subscription by now."""
    from verenigingen.verenigingen_payments.mollie.services.subscription_service import SubscriptionService

    if not member or (member.mollie_subscription_id or "").strip() != request.mollie_subscription_id:
        return
    if member.subscription_status in ENDED_AT_MOLLIE and member.subscription_cancelled_date:
        return  # recorded when it was cancelled: keep that date
    SubscriptionService()._update_member_subscription_canceled(
        request.member, request.mollie_subscription_id, f"Termination {request.name}"
    )


def _donation_subscriptions(request):
    """Donations with their own running subscription, by this member's donor or the same customer."""
    donors = frappe.get_all("Donor", filters={"member": request.member}, pluck="name")
    # Never an empty "in": Frappe turns that into a search for the empty string.
    owned_by = {"mollie_customer_id": ["in", split_mollie_customer_ids(request.mollie_customer_id)]}
    if donors:
        owned_by["donor"] = ["in", donors]
    return frappe.get_all(
        "Donation",
        filters={
            "status": "Recurring",
            "mollie_subscription_id": ["is", "set"],
            "recurring_origin_donation": ["is", "not set"],
            "recurring_cancelled_date": ["is", "not set"],
        },
        or_filters=owned_by,
        pluck="name",
        order_by="name asc",
    )


def _alert(request, note):
    try:
        notify_administrators(
            subject=f"Mollie subscription of a member who left was not cancelled ({request.member})",
            message=(
                f"<p>{escape_html(note)}</p><p>Member: {escape_html(request.member)}<br>"
                f"Mollie customer: {escape_html(request.mollie_customer_id or '-')}<br>"
                f"Mollie subscription: {escape_html(request.mollie_subscription_id)}</p>"
            ),
            notification_key="termination_subscription_not_cancelled",  # literal: a check looks for it
            document_type=REQUEST,
            document_name=request.name,
            exclude_users=["Administrator"],  # ruling 2026-11-01: staff alerts never go to Administrator
            staff_alert=True,
        )
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as error:
        _reraise_lock_or_timeout(error)
        frappe.log_error(
            title="Mollie subscription alert not sent", message=f"{request.name}: {note}\n{error}"
        )
