"""A membership application is its own record and touches no Member until it is approved (#1765).

Both forms stage the application here as a Membership Application Submission. Confirming the email
moves it to Pending Review and suggests a chapter; it creates and changes nothing else. That closes
#1740: an anonymous submission used to overwrite an existing member's name and IBAN.

Security-sensitive: what a Guest sees (the response, the message log, the Error Log) must be the same
whether or not the email belongs to a Member. Only the email that goes out differs.
"""

import hashlib
import json
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.query_builder.functions import Coalesce
from frappe.utils import add_days, escape_html, get_url, now_datetime

from verenigingen.api.membership_application import _handle_existing_member, _only_if_selectable_chapter
from verenigingen.services.member.application.short_application_confirm import (
    CONFIRM_TOKEN_PURPOSE,
    SUBMISSION,
    access_code_refusal,
    access_code_still_enabled,
    chosen_plan_still_on_door,
    confirmable_submission,
    confirmation_days,
    expire,
    plan_removed_refusal,
    purge_days,
    refusal,
    submitted_template_still_valid,
    success,
    to_helper_payload,
)
from verenigingen.services.member.approval.application_helpers import (
    determine_chapter_from_application,
    generate_application_id,
)
from verenigingen.templates.pages.application_status import APPLICATION_STATUS_TOKEN_PURPOSE
from verenigingen.utils.secure_operations import get_system_user_for_operation, secure_user_context
from verenigingen.utils.security.guest_return_tokens import generate_guest_return_token

CONFIRM_PATH = "/word-lid/bevestig"
STATUS_PATH = "/application_status"
# Rows in these states are finished with and hold nothing the association must keep. Approved is kept
# (it is the record of what the member submitted) and so is Pending Review (a reviewer still needs it).
PURGEABLE_STATUSES = ["Unconfirmed", "Expired", "Rejected", "Superseded"]
# Mails the forms send to one address per day, so they cannot be used to flood a mailbox.
MAX_MAILS_PER_ADDRESS_PER_DAY = 3

# (doctype, field holding the referenced doctype, field holding the referenced name): rows that point at an
# application by value, not by a Link field, so nothing blocks or cascades the delete.
REFERENCES_TO_DELETE = (
    ("Comment", "reference_doctype", "reference_name"),
    ("Version", "ref_doctype", "docname"),
    ("ToDo", "reference_type", "reference_name"),
    ("DocShare", "share_doctype", "share_name"),
    ("Document Follow", "ref_doctype", "ref_docname"),
    ("Notification Log", "document_type", "document_name"),
    ("View Log", "reference_doctype", "reference_name"),
    ("Activity Log", "reference_doctype", "reference_name"),
    ("Email Unsubscribe", "reference_doctype", "reference_name"),
)


# A global opt-out that happens to name an application is the address's opt-out, not the application's.
EXTRA_FILTERS = {"Email Unsubscribe": {"global_unsubscribe": 0}}


def stage_application(source: str, email: str, payload: dict, door: str | None = None) -> None:
    """Store an Unconfirmed application and mail the confirmation link, or mail "already a member".

    Returns nothing in every case, so the caller's response cannot depend on who owns the email.
    """
    email = email.strip().lower()
    if not _within_daily_mail_cap(email):
        return  # same response as a sent mail, so the cap says nothing about the address
    existing = frappe.db.get_value(
        "Member", {"email": email}, ["name", "status", "application_status"], as_dict=True
    )
    if existing:
        _action, blocked = _handle_existing_member(existing, payload)
        if blocked:
            return _send_already_member_email(email)
    submission = frappe.get_doc(
        {
            "doctype": SUBMISSION,
            "door": door,
            "email": email,
            "source": source,
            "payload": json.dumps(payload, default=str),
        }
    )
    submission.flags.ignore_permissions = True  # Security: guest write limited to an inert, validated row
    submission.insert()
    _send_confirmation_email(email, submission.name)


def confirm_application(name, token) -> dict:
    """Confirm from the emailed link. POST only; every refusal looks the same."""
    if getattr(frappe.request, "method", None) != "POST":
        return refusal()
    submission = confirmable_submission(name, token)
    if not submission:
        return refusal()
    refused = _confirm_locked(submission)
    if refused:
        return refused
    return {**success(), "status_url": build_status_url(submission.name)}


def _confirm_locked(submission, manual=None):
    """Move a locked Unconfirmed application to Pending Review, or return the refusal to show (None on
    success). The one confirmation path: the applicant's link and a staff member's manual confirmation (#4248)
    both end here, so neither can skip a check the other makes. `manual` is the staff member's record (who
    and why) stored with the confirmation."""
    payload = json.loads(submission.payload)
    # ruling R15: the door changed
    if not submitted_template_still_valid(submission.source, payload):
        expire(submission.name)
        return refusal()
    if not chosen_plan_still_on_door(submission.source, payload, submission.door):
        expire(submission.name)
        return plan_removed_refusal()
    if not access_code_still_enabled(payload, submission.door):
        expire(submission.name)
        return access_code_refusal()
    existing = frappe.db.get_value(
        "Member", {"email": submission.email}, ["name", "status", "application_status"], as_dict=True
    )
    if existing:
        _action, blocked = _handle_existing_member(existing, payload)
        if blocked:  # ruling R10: became un-applyable since submit; same refusal, nothing created
            expire(submission.name)
            return refusal()
    _record_confirmation(submission, payload, extra=manual)
    supersede_older(submission.email, keep=submission.name)
    return None


def resend_confirmation(name) -> dict:
    """Staff action (#4248): mail the applicant the confirmation link again and restart the confirmation
    window from now. The caller has checked the role. A resend counts toward the daily mail cap, and unlike
    the guest path a capped one is reported: the staff member must know no mail went out."""
    submission = _locked_unconfirmed(name)
    if not submission:
        return _not_unconfirmed()
    if not _within_daily_mail_cap(submission.email):
        return {
            "success": False,
            "message": _("The daily limit of mails to this address is reached. Try again tomorrow."),
        }
    # confirmable_submission and the daily job count the window from here
    submission.db_set("confirmation_sent_on", now_datetime())
    submission.add_comment(
        "Info", _("{0} resent the confirmation link.").format(escape_html(frappe.session.user))
    )
    _send_confirmation_email(submission.email, submission.name)
    return {"success": True, "message": _("Confirmation link sent again.")}


def confirm_application_manually(name, reason) -> dict:
    """Staff action (#4248): confirm without the applicant proving the email. The caller has checked the
    role. Goes through _confirm_locked, so a door that changed since submit or an email that became a member
    refuses exactly as a real confirmation would, with the reason the staff member needs to see."""
    reason = reason.strip() if isinstance(reason, str) else ""
    if not reason:
        frappe.throw(
            _("Give the reason for confirming this application without the applicant's email proof.")
        )
    submission = _locked_unconfirmed(name)
    if not submission:
        return _not_unconfirmed()
    refused = _confirm_locked(
        submission,
        manual={"manually_confirmed_by": frappe.session.user, "manual_confirmation_reason": reason},
    )
    if refused == refusal():  # the guest wording ("invalid or expired") would mislead staff
        return {
            "success": False,
            "message": _(
                "This application can no longer be confirmed: the form's options changed or the applicant "
                "already has a membership. It was marked as expired."
            ),
        }
    if refused:
        return refused
    submission.add_comment(
        "Info",
        _("{0} confirmed the application without the applicant's email proof: {1}").format(
            escape_html(frappe.session.user), escape_html(reason)
        ),
    )
    return {"success": True, "message": _("Application confirmed and ready for review.")}


def _locked_unconfirmed(name):
    """The locked Unconfirmed application of this name, or None: an unknown name and one in another status
    are the same answer."""
    if not (isinstance(name, str) and frappe.db.exists(SUBMISSION, name)):
        return None
    submission = frappe.get_doc(SUBMISSION, name, for_update=True)
    return submission if submission.status == "Unconfirmed" else None


def _not_unconfirmed() -> dict:
    return {"success": False, "message": _("Only an unconfirmed application can be confirmed or resent.")}


def supersede_older(email: str, keep: str) -> int:
    """Every other Pending Review application of this email is replaced by `keep`."""
    # One locking read of every row of this email, in name order, so two confirms for the same email take
    # the locks in the same order and the second sees the first's result. The status comes from that
    # locked read: staff may have approved or rejected a row since it was staged, and that row is skipped.
    rows = frappe.db.sql(
        f"SELECT name, status FROM `tab{SUBMISSION}` WHERE email = %s ORDER BY name FOR UPDATE",
        (email,),
        as_dict=True,
    )
    superseded = 0
    for row in rows:
        if row.name == keep or row.status != "Pending Review":
            continue
        older = frappe.get_doc(SUBMISSION, row.name)
        older.set_status("Superseded")
        older.db_set("superseded_by", keep)
        superseded += 1
    return superseded


def record_external_application(source: str, email: str, payload: dict, application_id: str) -> str:
    """Insert an application another system already vouched for, straight into Pending Review (#1855).

    The MijnRood sync is the one caller: its applicants confirmed their address upstream and a staff
    member approves each sync event, so no confirmation mail goes out. Everything after the insert is the
    confirm path's own (_record_confirmation, supersede_older), so such an application is reviewed,
    approved and recorded exactly like a form's. Returns the application's name.
    """
    email = email.strip().lower()
    submission = frappe.get_doc(
        {"doctype": SUBMISSION, "email": email, "source": source, "payload": json.dumps(payload, default=str)}
    )
    submission.flags.ignore_permissions = True  # Security: system sync of an authenticated upstream row
    submission.insert()
    _record_confirmation(submission, payload, application_id=application_id)
    supersede_older(email, keep=submission.name)
    return submission.name


def update_pending_application(submission, payload: dict) -> None:
    """Replace the payload of a Pending Review application with a newer one from the same source,
    refreshing what is derived from it (name, type, suggested chapter)."""
    submission.db_set(
        {
            "payload": json.dumps(payload, default=str),
            "applicant_name": _applicant_name(payload),
            "membership_type": _chosen_membership_type(submission.source, payload),
            "chapter": _suggested_chapter(submission, payload),
        }
    )


def _record_confirmation(submission, payload, application_id=None, extra=None):
    submission.db_set(
        {
            "applicant_name": _applicant_name(payload),
            "membership_type": _chosen_membership_type(submission.source, payload),
            "chapter": _suggested_chapter(submission, payload),
            "application_id": application_id or generate_application_id(),
            "confirmed_on": now_datetime(),
            **(extra or {}),
        }
    )
    submission.set_status("Pending Review")


def expire_and_purge_applications() -> dict:
    """Daily job: expire Unconfirmed rows past the confirmation window, delete finished rows untouched for the
    purge age (both from Verenigingen Settings, #4249).

    "Finished" is PURGEABLE_STATUSES; Approved and Pending Review are kept whatever their age. Expiry
    counts from the later of `creation` and a staff resend (`confirmation_sent_on`), the purge from `modified`:
    a rejection or replacement starts its own retention period,
    while Expired keeps the row's old `modified` because _set_status does not touch it. Cut-offs come from
    now_datetime() (site clock, same as the columns). The only Link field pointing at an application is
    another submission's `superseded_by`, which points at a newer row; everything else that references one
    (Comment, Communication, Email Queue, File, Version, ...) is removed with it by _delete_dependents. The
    scheduler commits after the job.
    """
    now = now_datetime()
    deleted = _delete_untouched_since(add_days(now, -purge_days()))
    expired = _expire_created_before(add_days(now, -confirmation_days()))
    return {"expired": expired, "deleted": deleted}


def _delete_untouched_since(cutoff) -> int:
    names = frappe.get_all(
        SUBMISSION, {"status": ["in", PURGEABLE_STATUSES], "modified": ["<", cutoff]}, pluck="name"
    )
    if names:
        _delete_dependents(names)
        frappe.db.delete(SUBMISSION, {"name": ["in", names]})
    return len(names)


def _delete_dependents(names):
    """Remove everything attached to these applications: a retention rule that left the applicant's email
    and the staff's request text behind on a dangling name would defeat itself.

    `frappe.delete_doc` is not used for the application: it only UNLINKS Communications (the row stays,
    with the recipient and the text), parks a full copy of the row in Deleted Document unless told not to,
    and defers the rest of its cleanup to a job after commit. Instead each reference is swept explicitly;
    the set was found by asking information_schema which tables hold the name (see
    test_purging_sweeps_every_kind_of_dependent). Deleting a Communication also takes it off the Contact
    timelines it was linked to: that is the intended retention outcome, the mail is the applicant's data.

    Deliberately NOT swept: Error Log (operator evidence, and Frappe has its own retention for it) and a
    global Email Unsubscribe (re-subscribing a global opt-out would be worse than keeping the name).
    """
    communications = _communications_of(names)
    _delete_files(names, communications)
    _delete_communications(communications)
    _delete_email_queue(names)
    for doctype, doctype_field, name_field in REFERENCES_TO_DELETE:
        frappe.db.delete(
            doctype, {doctype_field: SUBMISSION, name_field: ["in", names], **EXTRA_FILTERS.get(doctype, {})}
        )
    frappe.db.delete("Communication Link", {"link_doctype": SUBMISSION, "link_name": ["in", names]})
    for doctype_field, name_field in (("timeline_doctype", "timeline_name"), ("link_doctype", "link_name")):
        # another document's log row: Frappe clears the pointer rather than delete it
        frappe.db.set_value(
            "Activity Log",
            {doctype_field: SUBMISSION, name_field: ["in", names]},
            {doctype_field: None, name_field: None},
            update_modified=False,
        )


def _communications_of(names):
    filters = {"reference_doctype": SUBMISSION, "reference_name": ["in", names]}
    return frappe.get_all("Communication", filters, pluck="name")


def _delete_files(names, communications):
    """Delete the File rows attached to the applications and to their Communications (a reply's attachment).

    Rows go now, the disk files only after commit, and only when no other File row still uses the url: a
    rollback must not leave a row pointing at a deleted file. A table delete rather than `delete_doc`, which
    would also write an "Attachment Removed" Comment onto the document being removed.
    """
    attached_to = [("File", {"attached_to_doctype": SUBMISSION, "attached_to_name": ["in", names]})]
    if communications:
        attached_to.append(
            ("File", {"attached_to_doctype": "Communication", "attached_to_name": ["in", communications]})
        )
    files = []
    for doctype, filters in attached_to:
        files += frappe.get_all(doctype, filters, ["name", "file_url", "thumbnail_url"])
    if files:
        frappe.db.delete("File", {"name": ["in", [f.name for f in files]]})
        frappe.db.after_commit.add(lambda: _remove_unused_disk_files(files))


def _remove_unused_disk_files(files):
    from frappe.core.doctype.file.utils import delete_file

    for file in files:
        if file.file_url and frappe.db.exists("File", {"file_url": file.file_url}):
            continue  # another File row shares the content
        try:
            for url in (file.file_url, file.thumbnail_url):
                if _is_local_file_url(url):
                    delete_file(url)
        except (
            Exception
        ):  # swallow-ok: the row is already gone; a leftover file is logged, not a failed purge
            frappe.log_error(title="Application purge: file not removed", message=frappe.get_traceback())


def _is_local_file_url(url) -> bool:
    """Only a url under /files/ or /private/files/ names a file of this site. Frappe's delete_file keeps just
    the BASENAME and maps every other path to private/files/<basename>, so an external `https://.../report.pdf`
    would delete an unrelated private file of the same name."""
    return bool(url) and url.startswith(("/files/", "/private/files/"))


def _delete_communications(communications):
    if communications:
        frappe.db.delete("Communication Link", {"parent": ["in", communications]})
        frappe.db.delete("Communication", {"name": ["in", communications]})


def _delete_email_queue(names):
    filters = {"reference_doctype": SUBMISSION, "reference_name": ["in", names]}
    queued = frappe.get_all("Email Queue", filters, pluck="name")
    if queued:
        frappe.db.delete("Email Queue Recipient", {"parent": ["in", queued]})
        frappe.db.delete("Email Queue", {"name": ["in", queued]})


def _expire_created_before(cutoff) -> int:
    """Expire Unconfirmed rows whose window began before `cutoff`: the resend if there was one, else creation."""
    table = frappe.qb.DocType(SUBMISSION)
    names = (
        frappe.qb.from_(table)
        .select(table.name)
        .where(table.status == "Unconfirmed")
        .where(Coalesce(table.confirmation_sent_on, table.creation) < cutoff)
        .run(pluck=True)
    )
    for name in names:
        expire(name)
    return len(names)


def _applicant_name(payload) -> str:
    parts = (payload.get("first_name"), payload.get("tussenvoegsel"), payload.get("last_name"))
    return " ".join(part.strip() for part in parts if part and part.strip())


def _chosen_membership_type(source, payload):
    key = "membership_type" if source == "Short Form" else "selected_membership_type"
    return payload.get(key) or None


def _suggested_chapter(submission, payload):
    """Suggesting a chapter needs rights a Guest lacks, so it runs as the system user. The name may come
    straight from the anonymous request, hence the selectable check (#1731); the short form never had one."""
    if submission.source == "Short Form":
        data = to_helper_payload(payload, frappe.get_doc("Membership Application Door", submission.door))
    else:
        data = payload
    # Helpers queue notices in message_log; the guest must only see our own response.
    kept_messages = len(frappe.local.message_log)
    try:
        system_user = get_system_user_for_operation("member_update_during_application")
        with secure_user_context(system_user, f"Chapter suggestion for application {submission.name}"):
            return _only_if_selectable_chapter(determine_chapter_from_application(data))
    finally:
        del frappe.local.message_log[kept_messages:]


def build_status_url(submission_name: str) -> str:
    """The link to the status page, minted for the one applicant who just confirmed (never emailed)."""
    token = generate_guest_return_token(APPLICATION_STATUS_TOKEN_PURPOSE, submission_name)
    return f"{STATUS_PATH}?{urlencode({'id': submission_name, 'token': token})}"


def build_confirm_url(submission_name: str) -> str:
    token = generate_guest_return_token(CONFIRM_TOKEN_PURPOSE, submission_name)
    return f"{CONFIRM_PATH}?{urlencode({'submission': submission_name, 'token': token})}"


def _within_daily_mail_cap(email) -> bool:
    digest = hashlib.sha256(email.encode()).hexdigest()
    key = frappe.cache.make_key(f"short_application_mails:{digest}")
    count = frappe.cache.incrby(key, 1)
    if frappe.cache.ttl(key) == -1:  # first mail, or a request that died before setting it
        frappe.cache.expire(key, 24 * 3600)
    return count <= MAX_MAILS_PER_ADDRESS_PER_DAY


def _send_confirmation_email(email, submission_name):
    link = get_url(build_confirm_url(submission_name))
    frappe.sendmail(
        recipients=[email],
        subject=_("Bevestig je aanmelding"),
        message=_(
            "<p>Bedankt voor je aanmelding. Klik op de link hieronder om je aanmelding te bevestigen. "
            "De link is {1} dagen geldig.</p><p><a href='{0}'>Bevestig mijn aanmelding</a></p>"
            "<p>Heb je je niet aangemeld? Dan kun je deze e-mail negeren.</p>"
        ).format(link, confirmation_days()),
    )


def _send_already_member_email(email):
    frappe.sendmail(
        recipients=[email],
        subject=_("Je aanmelding"),
        message=_(
            "<p>Er is al een lidmaatschap gekoppeld aan dit e-mailadres. "
            "Neem contact met ons op als je hulp nodig hebt.</p>"
        ),
    )
