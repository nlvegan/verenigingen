import time
from datetime import date
from typing import Any, Dict, List, Optional

import frappe
from frappe import _
from frappe.exceptions import QueryDeadlockError, QueryTimeoutError
from frappe.model.document import Document
from frappe.utils import (
    add_months,
    add_to_date,
    fmt_money,
    get_link_to_form,
    getdate,
    nowdate,
    strip_html,
    today,
)
from rq.timeouts import JobTimeoutException

from verenigingen.repositories.dues_schedule_repository import DuesScheduleRepository
from verenigingen.services.billing.agreed_dues import AgreedDuesUnclear
from verenigingen.services.billing.billing_period_calculator import (
    membership_type_has_no_dues_schedule,
    no_dues_schedule_message,
)
from verenigingen.services.billing.dues_schedule_lifecycle_service import (
    LIVE_SCHEDULE_STATUSES,
    require_schedule_still_live,
)
from verenigingen.services.billing.template_configuration_service import load_template_for_membership_type
from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
    standard_api,
)
from verenigingen.utils.security.constant_time import safe_compare_digest
from verenigingen.utils.security.permission_existence_guard import require_record_permission
from verenigingen.utils.status_transition_guard import (
    MEMBER_SYSTEM_UPDATE,
    MEMBERSHIP_CSV_IMPORT,
    MEMBERSHIP_ENDED_ON,
    in_server_context,
    server_context,
    server_context_value,
)
from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    atomic_status_transition,
    release_savepoint_if_present,
    rollback_to_savepoint,
    safe_savepoint_name,
)
from verenigingen.utils.validation_utilities import DateRangeValidator
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

# How often, and how many seconds apart, a membership row that another session holds is tried.
LOCKED_ROW_ATTEMPTS = 10
LOCKED_ROW_PAUSE = 0.5


LIFETIME_YEARS = 50


def get_lifetime_renewal_date(start_date) -> date:
    """So far ahead that the expiry job never gets there, also for a member who joined 60 years ago (#5033)."""
    return getdate(add_to_date(max(getdate(start_date), getdate(today())), years=LIFETIME_YEARS))


class Membership(Document):
    def before_insert(self) -> None:
        """Serialise inserts per member, so two sessions cannot both pass validate_existing_memberships (#4630).

        Here and not next to the check, because naming runs in between and locks the `tabSeries` counter
        until commit: application approval locks the Member first and inserts afterwards, so Member before
        series is the only order that cannot deadlock with it. on_submit writes the Member row anyway; this
        only takes the lock earlier. Lock errors (1205/1213) are deliberately not caught.
        """
        if self.member:
            frappe.db.get_value("Member", self.member, "name", for_update=True)

    def validate(self) -> None:
        self._membership_type_doc = None  # Reset per-validate cache
        self._drop_values_of_amended_membership()
        self._drop_dates_of_old_start(self.amended_from if self.is_new() else self.name)
        self.validate_dates()
        self.validate_membership_type()
        self.validate_existing_memberships()
        self.validate_grace_period()  # Moved from hooks.py
        self.set_renewal_date()  # Calculate renewal date based on start date and membership type
        self.set_grace_period_expiry()  # Set default grace period expiry if needed
        self.set_status()

    def _get_membership_type_doc(self):
        """Get cached Membership Type doc for current validate cycle (avoids 4 redundant DB fetches).

        Uses getattr so callers that invoke validate_dates()/set_renewal_date()
        directly (outside the full validate() cycle that initialises the cache)
        do not hit an AttributeError.
        """
        if getattr(self, "_membership_type_doc", None) is None and self.membership_type:
            self._membership_type_doc = frappe.get_doc("Membership Type", self.membership_type)
        return getattr(self, "_membership_type_doc", None)

    def before_submit(self) -> None:
        """Two drafts of one member can both exist, so the check of the insert is repeated here (#4775).

        Only for a membership that becomes Active: set_status() has already made a historical one
        Cancelled or Expired. The Member lock is the one on_submit writes anyway, only earlier; Frappe has
        locked this draft's own row by now, which is why the check does not wait for the member's rows.
        """
        if self.member and self.status == "Active":
            frappe.db.get_value("Member", self.member, "name", for_update=True)
            self._refuse_second_membership(self._get_open_memberships())

    def on_submit(self) -> None:
        """Create or update dues schedule when membership is submitted"""
        # Skip dues schedule creation if flag is set (used in testing)
        if not getattr(self.flags, "skip_dues_schedule_creation", False):
            self.create_or_update_dues_schedule()

        # Check if parent Member is coordinating updates for performance optimization
        # If so, skip our member updates - parent will do them in one consolidated save
        if self.member:
            try:
                from verenigingen.utils.document_coordination import should_skip_child_updates

                member_doc = frappe.get_doc("Member", self.member)
                if should_skip_child_updates(member_doc, "Membership"):
                    frappe.logger().info(
                        f"Skipping member field updates for {self.member} - "
                        f"coordinated by Member.create_membership_on_approval"
                    )
                    return
            except QueryDeadlockError:
                # 1213 rolled the transaction back; proceeding would update the Member on top of
                # a half-empty submit (#3353, same rule as #3203).
                raise
            except Exception as e:
                # If coordination check fails, proceed with normal updates
                frappe.logger().warning(
                    f"Coordination check failed for {self.member}, proceeding with updates: {e}"
                )

        # No coordination active, update member normally
        self.update_member_current_membership_plan()
        self.update_member_duration()

    def _cancel(self):
        """Lock the member's memberships before Frappe locks only this one (#4864)."""
        _lock_memberships(self.member)
        return super()._cancel()

    def before_cancel(self) -> None:
        """Record what cancel_membership records: much code looks at the status only (#4855).

        A cancellation that was entered before stays as it is, unless it was planned for later: it ends now.
        """
        self.status = "Cancelled"
        if not self.cancellation_date or DateRangeValidator.is_date_in_future(self.cancellation_date):
            self.cancellation_date = today()
            self.cancellation_type = "Immediate"

    def on_cancel(self) -> None:
        """Cancel the member's dues schedule with the membership (#2134), as cancel_membership does."""
        _cancel_linked_dues_schedule(self.name, member=self.member)

    def on_discard(self) -> None:
        """Discard gives a draft docstatus 2 without a cancel, so without before_cancel."""
        self.db_set("status", "Cancelled")

    def on_trash(self) -> None:
        """Clean up Membership Dues Schedules linked to this membership"""
        from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule_hooks import (
            delete_dues_schedule_with_backlink_cleanup,
        )

        dues_schedules = frappe.get_all(
            "Membership Dues Schedule", filters={"membership": self.name}, fields=["name", "member"]
        )

        for schedule in dues_schedules:
            try:
                # #1264: force=True bypasses the ordinary link-integrity check, so
                # a schedule still named by a Sales Invoice's
                # membership_dues_schedule_display was deleted anyway, leaving the
                # invoice with a dangling reference (#1250's shape). Without
                # force, a still-referenced schedule raises LinkExistsError,
                # caught below and logged like any other per-schedule failure --
                # the schedule survives instead of orphaning the invoice.
                #
                # #1264 round 2: a real schedule's OWNING Member always carries
                # its own current_dues_schedule/application_dues_schedule
                # back-link, which would otherwise raise LinkExistsError for
                # every ordinary (non-invoice) case too -- clear it first so
                # only a genuine external reference (the invoice) can still
                # block the delete.
                #
                # #1264 round 3: clearing the back-link and deleting the
                # schedule now happen as one savepoint-wrapped unit, so a
                # refused delete (the invoice case) rolls the back-link
                # clearing back too, instead of leaving the Member's own
                # current_dues_schedule cleared while the schedule survives.
                delete_dues_schedule_with_backlink_cleanup(schedule.name, schedule.member)
                frappe.logger().info(f"Deleted orphaned Membership Dues Schedule {schedule.name}")
            except Exception as e:
                frappe.logger().error(f"Error deleting Membership Dues Schedule {schedule.name}: {str(e)}")

    def create_or_update_dues_schedule(self):
        """Create or update the member's dues schedule with improved error handling"""
        frappe.logger().info(
            f"[DUES SCHEDULE] create_or_update_dues_schedule called for {self.name}, "
            f"member={self.member}, status={self.status}"
        )
        if not self.member or self.status != "Active":
            frappe.logger().warning(
                f"[DUES SCHEDULE] Skipping dues schedule creation: member={self.member}, status={self.status}"
            )
            return

        # Check if the member actually exists in the database
        if not frappe.db.exists("Member", self.member):
            frappe.logger().error(
                f"[DUES SCHEDULE] Orphaned membership {self.name}: member {self.member} does not exist"
            )
            return

        if membership_type_has_no_dues_schedule(self.membership_type):
            self._end_dues_schedule_for_lifetime_type()
            return

        # Check if member has CSV import custom fee set (optimized query)
        custom_fee, custom_fee_reason = frappe.db.get_value(
            "Member", self.member, ["csv_import_custom_fee", "csv_import_custom_fee_reason"]
        ) or (None, None)

        # Check if member already has a dues schedule
        repo = DuesScheduleRepository()
        existing_schedule_info = repo.get_live_schedule(self.member, fields=["name", "membership_type"])
        existing_schedule = existing_schedule_info.name if existing_schedule_info else None

        if existing_schedule:
            require_schedule_still_live(existing_schedule)
            try:
                _hand_over_dues_schedule(existing_schedule, self)
            except (*NON_RESUMABLE_DB_ERRORS, JobTimeoutException):
                raise
            except Exception as e:
                self._handle_dues_schedule_error(e, "update", existing_schedule)
        else:
            # Create new dues schedule from template with enhanced error handling
            try:
                try:
                    if self._reuse_cancelled_dues_schedule(custom_fee):
                        return
                except AgreedDuesUnclear as e:
                    self._ask_staff_about_dues(e)
                    return

                from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule import (
                    MembershipDuesSchedule,
                )

                # Pass custom amount if CSV import fee is set (check for > 0, not just truthy)
                kwargs = {"membership_type": self.membership_type, "membership_name": self.name}
                if custom_fee and custom_fee > 0:
                    kwargs["custom_amount"] = custom_fee
                    kwargs["custom_amount_reason"] = custom_fee_reason or "Imported from CSV"
                    kwargs["custom_amount_approved"] = 1  # Auto-approve for CSV imports

                    # CRITICAL: Clear fields after use to prevent reuse on renewals
                    self._clear_csv_import_fee_fields()

                schedule_name = MembershipDuesSchedule.create_from_template(self.member, **kwargs)

                self._update_member_dues_schedule_link(schedule_name)

                # Log successful creation for monitoring
                frappe.logger().info(
                    f"Successfully created dues schedule {schedule_name} for member {self.member}"
                )

            except Exception as e:
                # Use new service-based retry instead of cache queue
                from verenigingen.services.billing.dues_schedule_creation_service import (
                    DuesScheduleCreationService,
                )

                service = DuesScheduleCreationService()
                result = service.create_schedule_with_retry(
                    member_name=self.member,
                    membership_name=self.name,
                    membership_type=self.membership_type,
                    custom_amount=custom_fee if custom_fee and custom_fee > 0 else None,
                    custom_amount_reason=custom_fee_reason if custom_fee and custom_fee > 0 else None,
                    custom_amount_approved=1 if custom_fee and custom_fee > 0 else 0,
                    retry_count=0,
                )

                if result.success:
                    self._update_member_dues_schedule_link(result.data)

                    # Clear CSV import fields if used
                    if custom_fee and custom_fee > 0:
                        self._clear_csv_import_fee_fields()

                    frappe.logger().info(
                        f"Successfully created dues schedule {result.data} via retry service"
                    )
                elif result.metadata.get("retry_job_id"):
                    # Retry enqueued - show user-friendly message
                    frappe.msgprint(
                        "Dues schedule creation will be retried automatically in the background. "
                        "You can continue working - the system will handle this.",
                        title="Dues Schedule Queued",
                        indicator="orange",
                        alert=True,
                    )
                else:
                    # Permanent failure - show error
                    self._handle_dues_schedule_error(e, "create")

    def _ask_staff_about_dues(self, unclear):
        """The membership stays, without a schedule that bills; staff decide which amount is right (#4908)."""
        from verenigingen.services.billing.dues_schedule_creation_service import DuesScheduleCreationService

        frappe.msgprint(
            _("No dues are invoiced for this membership yet: {0}.").format(
                frappe.utils.escape_html(str(unclear))
            ),
            title=_("Dues Schedule Issue"),
            indicator="orange",
        )
        DuesScheduleCreationService()._create_failure_alert(
            member_name=self.member,
            membership_name=self.name,
            error=str(unclear),
            error_category="validation",
            retry_count=0,
        )

    def _end_dues_schedule_for_lifetime_type(self):
        """A Lifetime membership gets no dues schedule (#4450); a running one of an earlier type ends.

        Only the schedule is cancelled: invoices it already made stay as they are. A member who
        also holds another Active membership of a billable type keeps that membership's schedule.
        """
        frappe.logger().info(
            f"[DUES SCHEDULE] {no_dues_schedule_message(self.membership_type)}; none created for {self.member}"
        )
        result = DuesScheduleRepository().end_live_schedule_for_lifetime_membership(
            self.member, self.name, f"Membership {self.name} is of Lifetime type {self.membership_type}"
        )
        if result and not result.success:
            # Fail the submit rather than leave the earlier schedule invoicing a Lifetime member.
            frappe.throw(
                _("The running dues schedule {0} of this member could not be ended: {1}").format(
                    result.schedule_name, "; ".join(result.errors or [result.message])
                )
            )

    def _reuse_cancelled_dues_schedule(self, custom_fee):
        """Reactivate the schedule a staff/EoP/voluntary ending cancelled instead of adding a second one (#2134).

        The rejoin is re-anchored on this membership's start date, so the gap is never billed.
        """
        from verenigingen.services.member.approval.membership_creation_service import (
            get_membership_creation_service,
        )

        member_doc = frappe.get_doc("Member", self.member)
        membership_type = frappe.get_doc("Membership Type", self.membership_type)
        schedule_name = get_membership_creation_service().reuse_cancelled_schedule(
            member_doc, self, membership_type
        )
        if not schedule_name:
            return False

        self._update_member_dues_schedule_link(schedule_name)
        if custom_fee and custom_fee > 0:
            self._clear_csv_import_fee_fields()
        return True

    def _clear_csv_import_fee_fields(self):
        """Clear CSV import custom fee fields after use to prevent reuse on renewals."""
        frappe.logger().info(
            f"[DUES SCHEDULE] Clearing csv_import_custom_fee after use for member {self.member}"
        )
        frappe.db.set_value(
            "Member",
            self.member,
            {
                "csv_import_custom_fee": 0,  # Set to 0, not None (Currency field)
                "csv_import_custom_fee_reason": "",  # Set to empty string, not None
            },
            update_modified=False,
        )

    def _update_member_dues_schedule_link(self, schedule_name):
        """Update member record with dues schedule link, retrying on timestamp mismatch."""
        member = frappe.get_doc("Member", self.member)
        member.current_dues_schedule = schedule_name
        # Saved in the system-update context to bypass fee override validation
        # (dues_rate was just set by schedule creation)

        # Handle timestamp mismatch by reloading and retrying once
        try:
            with server_context(MEMBER_SYSTEM_UPDATE, subject=self.member):
                member.save()
        except frappe.TimestampMismatchError:
            member.reload()
            member.current_dues_schedule = schedule_name
            with server_context(MEMBER_SYSTEM_UPDATE, subject=self.member):
                member.save()

    def _handle_dues_schedule_error(self, error, operation="create", schedule_name=None):
        """Enhanced error handling for dues schedule operations (simplified - retry handled by service)"""
        error_msg = str(error)

        # Create detailed error log
        log_title = f"Dues Schedule {operation.title()} Failed: {self.member}"
        if len(log_title) > 140:  # Frappe title limit
            log_title = f"Dues Schedule Error: {self.member[:50]}..."

        frappe.log_error(
            f"Dues Schedule {operation.title()} Error Details:\n"
            f"Membership: {self.name}\n"
            f"Member: {self.member}\n"
            f"Membership Type: {self.membership_type}\n"
            f"Operation: {operation}\n"
            f"Schedule: {schedule_name or 'N/A'}\n"
            f"Error: {error_msg}\n"
            f"Timestamp: {frappe.utils.now()}",
            log_title,
        )

        # Show user-friendly message (retry is handled by DuesScheduleCreationService)
        if "minimum_amount" in error_msg.lower() or "template" in error_msg.lower():
            frappe.msgprint(
                f"Warning: Dues schedule {operation} failed due to configuration issue. "
                f"Please check the membership type configuration.",
                title="Dues Schedule Configuration Issue",
                indicator="orange",
                alert=True,
            )
        else:
            frappe.msgprint(
                f"Warning: Could not {operation} dues schedule automatically. "
                f"Administrators have been notified.",
                title="Dues Schedule Issue",
                indicator="orange",
                alert=True,
            )

    # REMOVED: _create_dues_schedule_alert() - replaced by DuesScheduleCreationService._create_failure_alert()

    # REMOVED: _schedule_dues_schedule_retry() - replaced by DuesScheduleCreationService with frappe.enqueue()

    def get_dues_schedule(self):
        """Get the member's dues schedule"""
        if not self.member:
            return None

        repo = DuesScheduleRepository()
        # Don't pass fields param - get full object with all financial fields
        schedule_info = repo.get_active_schedule(self.member)
        return schedule_info.name if schedule_info else None

    def validate_existing_memberships(self):
        """Check if there are any existing active memberships for this member"""
        if self.is_new() and self.member:
            existing_memberships = self._get_open_memberships()

            # Check for overlapping memberships
            if existing_memberships and self.start_date:
                for existing in existing_memberships:
                    # Check if the new membership overlaps with existing ones
                    existing_start = getdate(existing.start_date)
                    existing_renewal = getdate(existing.renewal_date) if existing.renewal_date else None
                    new_start = getdate(self.start_date)

                    # If we have both dates, check for overlap
                    if existing_renewal and hasattr(self, "renewal_date") and self.renewal_date:
                        new_renewal = getdate(self.renewal_date)
                        # Check for overlap
                        if not (new_renewal < existing_start or new_start > existing_renewal):
                            frappe.throw(
                                _(
                                    "This membership period overlaps with an existing active membership for this member"
                                ),
                                title=_("Overlapping Membership"),
                            )

            self._refuse_second_membership(existing_memberships)

    def _get_open_memberships(self) -> list:
        """The member's other submitted memberships that are not finished. Lock the Member row first.

        A locking read: under REPEATABLE READ a plain one answers from the snapshot taken before we waited
        for the Member lock, and misses what the other session committed (#4630). `member` is indexed;
        without that index this would lock the whole table.
        `wait=False`: a form Submit or Cancel holds its membership row while it waits for the Member, which
        this transaction holds. Waiting in the database would deadlock (#4775). Most holders are done in a
        moment, so the read is tried again for a few seconds before QueryTimeoutError goes to the caller.
        That is safe after 1205, which undoes only the read itself; a 1213 has rolled back the whole
        transaction and is never retried. Others can wait that long for the Member and, during an insert,
        for the naming counter; a wait in the database held both for up to `innodb_lock_wait_timeout`.
        """
        for attempt in range(1, LOCKED_ROW_ATTEMPTS + 1):
            try:
                submitted = frappe.db.get_values(
                    "Membership",
                    {"member": self.member, "docstatus": 1, "name": ["!=", self.name or ""]},
                    ["name", "membership_type", "start_date", "renewal_date", "status"],
                    as_dict=True,
                    order_by="modified desc",
                    for_update=True,
                    wait=False,
                )
                break
            except QueryTimeoutError:
                if attempt == LOCKED_ROW_ATTEMPTS:
                    raise
                time.sleep(LOCKED_ROW_PAUSE)
        return [m for m in submitted if m.status not in ("Cancelled", "Expired")]

    def _refuse_second_membership(self, existing_memberships: list) -> None:
        if not existing_memberships:
            return

        membership = existing_memberships[0]
        msg = _("This member already has an active membership:")
        msg += f"<br><b>{membership.name}</b> ({membership.membership_type})"
        msg += f"<br>Status: {membership.status}"
        msg += f"<br>Start Date: {frappe.format(membership.start_date, {'fieldtype': 'Date'})}"
        msg += f"<br>Renewal Date: {frappe.format(membership.renewal_date, {'fieldtype': 'Date'})}"

        if len(existing_memberships) > 1:
            msg += f"<br><br>{_('And')} {len(existing_memberships) - 1} {_('more active memberships.')}"

        # Add view memberships link
        msg += f'<br><br><a href="/app/membership/list?member={self.member}">{_("View All Memberships")}</a>'

        # The only sanctioned override is frappe.flags.allow_multiple_memberships,
        # set exclusively by the ADMIN-gated allow_multiple_memberships() whitelisted
        # server action below. A client-supplied `allow_multiple_memberships` value
        # (form_dict, or the same-named hidden Check field -- both of which a plain
        # document create/save request can set with no elevated permission at all,
        # e.g. via POST /api/v2/document/Membership) must never decide this on its
        # own: that would let any caller who can create a Membership silently defeat
        # an admin-only business rule.
        if not frappe.flags.get("allow_multiple_memberships"):
            msg += f"<br><br>{_('If you want to create multiple memberships for this member, check the Allow Multiple Memberships box.')}"

            frappe.msgprint(
                msg=msg,
                title=_("Existing Membership Found"),
                indicator="orange",
                primary_action={
                    "label": _("Create Anyway"),
                    "server_action": "verenigingen.verenigingen.doctype.membership.membership.allow_multiple_memberships",
                    "args": {"member": self.member},
                },
            )

            frappe.throw(
                _(
                    "Member already has an active membership. Cancel the existing membership before creating a new one."
                ),
                title=_("Duplicate Membership"),
            )

    def _drop_values_of_amended_membership(self):
        """Amend copies every field; with the old cancellation the new one is Cancelled on submit (#4855)."""
        if not (self.is_new() and self.amended_from):
            return
        copied = ["cancellation_date", "cancellation_reason", "cancellation_type"]
        source = frappe.db.get_value("Membership", self.amended_from, copied, as_dict=True)
        if source and _same_date(self.cancellation_date, source.cancellation_date):
            self.update(dict.fromkeys(copied))

    def _drop_dates_of_old_start(self, old_name) -> None:
        """Clear the dates that were calculated from another start date: set_renewal_date fills them (#4854).

        `old_name` is this membership as it is stored, or the one it amends. A date that was entered on purpose
        stays, so that validate_dates still refuses a wrong one from the API: it differs from the stored date,
        or, for the commitment, from the 12 months that set_commitment_end_date gives.
        """
        old = old_name and frappe.db.get_value(
            "Membership", old_name, ["start_date", "renewal_date", "commitment_end_date"], as_dict=True
        )
        if not (old and old.start_date and self.start_date) or _same_date(self.start_date, old.start_date):
            return
        if _same_date(self.renewal_date, old.renewal_date):
            self.renewal_date = None
        standard = add_to_date(old.start_date, months=12)
        if _same_date(old.commitment_end_date, standard) and _same_date(self.commitment_end_date, standard):
            self.commitment_end_date = None

    def validate_dates(self):
        # Validate renewal date is not before start date
        if self.renewal_date and self.start_date:
            if DateRangeValidator.is_date_before(self.renewal_date, self.start_date):
                frappe.throw(_("Renewal date cannot be before start date"))

        # Check if minimum period enforcement is enabled for this membership type
        membership_type = self._get_membership_type_doc()
        enforce_minimum = membership_type.get("enforce_minimum_period", True) if membership_type else True

        # If cancellation date is set and minimum period is enforced, check if it's at least 1 year after start date
        # but allow exceptions for admins and unsubmitted memberships
        if self.cancellation_date and self.start_date and self.docstatus == 1 and enforce_minimum:
            min_membership_period = add_months(getdate(self.start_date), 12)
            if DateRangeValidator.is_date_before(self.cancellation_date, min_membership_period):
                # Check if user is an admin
                is_admin = Roles.SYSTEM_MANAGER in frappe.get_roles(frappe.session.user)

                if is_admin:
                    # Show warning but allow cancellation
                    frappe.msgprint(
                        _("Warning: Membership is being cancelled before the minimum 1-year period."),
                        indicator="yellow",
                        alert=True,
                    )
                else:
                    frappe.throw(
                        _("Cancellation is only allowed after a minimum membership period of 1 year")
                    )

    def on_update_after_submit(self) -> None:
        """Every save of a submitted membership: an edit by staff, an amendment, the API or a data import."""
        before = self.get_doc_before_save()
        if before and before.membership_type != self.membership_type and self.status == "Active":
            self._set_renewal_date_after_type_change(before.membership_type)

    def _set_renewal_date_after_type_change(self, old_type) -> None:
        """A change to or from a Lifetime type needs another renewal date (#5033): validate() does not run
        for a submitted membership.

        Between two other types the date stays: it says until when the member has paid. From Lifetime, one
        period of the new type starts today.
        """
        if membership_type_has_no_dues_schedule(old_type) == membership_type_has_no_dues_schedule(
            self.membership_type
        ):
            return
        if self.cancellation_date and self.cancellation_type == "End of Period":
            return  # the renewal date is where that cancellation ends
        self._membership_type_doc = None
        self.set_renewal_date(count_from=today())
        self.db_set("renewal_date", self.renewal_date, update_modified=False)  # read-only after submit

    def set_renewal_date(self, count_from=None):
        """Calculate renewal date based on membership type and start date

        `count_from` (a type change) replaces the start date.
        """
        if self.membership_type and self.start_date:
            membership_type = self._get_membership_type_doc()

            # Get duration from membership type (billing_period is optional)
            billing_period = getattr(membership_type, "billing_period", None) or "Annual"
            if billing_period != "Lifetime":
                billing_period_in_months = getattr(membership_type, "billing_period_in_months", None)
                months = self.get_months_from_period(billing_period, billing_period_in_months)

                # Check if minimum period enforcement is enabled for this membership type
                enforce_minimum = (
                    membership_type.get("enforce_minimum_period", True) if membership_type else True
                )

                # Ensure minimum 1-year membership period if enabled
                if months and months < 12 and enforce_minimum:
                    months = 12
                    # Only show message once per session
                    message_key = f"renewal_message_{self.name or 'new'}"
                    if not count_from and not frappe.flags.get(message_key):
                        frappe.msgprint(
                            _(
                                "Note: Membership type has a period less than 1 year. Due to the mandatory minimum period, the renewal date is set to 1 year from start date."
                            ),
                            indicator="yellow",
                        )
                        frappe.flags[message_key] = True

                if months:
                    # For CSV imports with historic start_date, calculate renewal from today
                    # to ensure Active status rather than Expired
                    reference_date = count_from or self.start_date
                    csv_import = in_server_context(MEMBERSHIP_CSV_IMPORT, self.member)
                    if csv_import and getdate(self.start_date) < getdate(today()):
                        reference_date = today()
                        frappe.logger().info(
                            f"[MEMBERSHIP] CSV import with historic start_date {self.start_date}, "
                            f"calculating renewal_date from today: {reference_date}"
                        )

                    self.renewal_date = add_to_date(reference_date, months=months)
                elif billing_period == "Daily":
                    # Handle daily period
                    if enforce_minimum:
                        # Even for daily, enforce 1 year minimum
                        self.renewal_date = add_to_date(count_from or self.start_date, months=12)
                        message_key = f"daily_minimum_message_{self.name or 'new'}"
                        if not count_from and not frappe.flags.get(message_key):
                            frappe.msgprint(
                                _("Note: Daily membership type has minimum 1-year period enforced."),
                                indicator="yellow",
                            )
                            frappe.flags[message_key] = True
                    else:
                        # For daily without minimum period, set renewal to 1 day
                        self.renewal_date = add_to_date(count_from or self.start_date, days=1)
            else:
                # Check if minimum period enforcement is enabled for this membership type
                enforce_minimum = (
                    membership_type.get("enforce_minimum_period", True) if membership_type else True
                )

                # A Lifetime membership does not expire (#5033); its minimum period is in commitment_end_date.
                # An import can carry the day on which such a membership ended.
                self.renewal_date = server_context_value(
                    MEMBERSHIP_ENDED_ON, self.member
                ) or get_lifetime_renewal_date(self.start_date)
                # Only show message once per session
                message_key = f"lifetime_message_{self.name or 'new'}"
                if (
                    enforce_minimum
                    and not count_from
                    and not frappe.flags.get(message_key)
                    and not getattr(self, "_lifetime_message_shown", False)
                ):
                    frappe.msgprint(
                        _(
                            "Note: Although this is a lifetime membership, a 1-year minimum commitment period still applies."
                        ),
                        indicator="info",
                    )
                    frappe.flags[message_key] = True
                    self._lifetime_message_shown = True

        # Set commitment end date (typically 1 year from start for welcome gift eligibility)
        # This is separate from renewal_date as it tracks when members can quit
        self.set_commitment_end_date()

    def set_commitment_end_date(self):
        """
        Set the commitment end date - the minimum period members must remain before quitting.
        This is typically 1 year from start date for members who receive welcome gifts.

        Only sets commitment_end_date if enforce_minimum_period is enabled on the Membership Type.
        """
        if not self.start_date:
            return

        # Check if minimum period enforcement is enabled for this membership type
        if self.membership_type:
            membership_type = self._get_membership_type_doc()
            enforce_minimum = membership_type.get("enforce_minimum_period", True) if membership_type else True
            if not enforce_minimum:
                # Don't set commitment_end_date if minimum period is not enforced
                return

        # Default to 1 year commitment period (welcome gift eligibility requirement)
        # Can be overridden if needed for special cases
        if not self.commitment_end_date:
            self.commitment_end_date = add_to_date(self.start_date, months=12)

    def get_months_from_period(self, period, custom_months=None):
        period_months = {
            "Daily": 0,  # Will be handled specially
            "Monthly": 1,
            "Quarterly": 3,
            "Biannual": 6,
            "Annual": 12,
            "Lifetime": 0,
            "Custom": custom_months or 0,
        }

        return period_months.get(period, 0)

    def validate_membership_type(self):
        # Check if membership type exists and is active
        if self.membership_type:
            membership_type = self._get_membership_type_doc()

            if not membership_type.is_active:
                frappe.throw(_("Membership Type {0} is inactive").format(self.membership_type))

    def validate_grace_period(self):
        """Validation for Membership grace period fields (moved from hooks.py)"""
        from frappe.utils import getdate, today

        # Validate grace period expiry date
        if self.grace_period_status == "Grace Period":
            if not getattr(self, "grace_period_expiry_date", None):
                frappe.throw(_("Grace period expiry date is required when grace period status is set"))

            # Ensure grace period expiry is in the future (allow same day)
            if getdate(self.grace_period_expiry_date) < getdate(today()):
                frappe.throw(_("Grace period expiry date cannot be in the past"))

    def set_status(self):
        """Set the status based on docstatus, dates and cancellation"""
        if self.docstatus == 0:
            self.status = "Draft"
        elif self.docstatus == 2:
            self.status = "Cancelled"
        elif self.cancellation_date and DateRangeValidator.is_date_today_or_past(self.cancellation_date):
            # Membership is cancelled
            self.status = "Cancelled"
        elif self.renewal_date and DateRangeValidator.is_date_in_past(self.renewal_date):
            # Past renewal date - membership expired
            self.status = "Expired"
        else:
            # All good - active membership
            self.status = "Active"

    def set_grace_period_expiry(self):
        """Set grace period expiry date based on settings if grace period status is set"""
        self.grace_period_expiry_date = None
        if self.grace_period_status == "Grace Period" and not self.grace_period_expiry_date:
            # Get default grace period days from settings
            settings = frappe.get_single("Verenigingen Settings")
            default_days = getattr(settings, "default_grace_period_days", 30)

            # Set expiry date to default days from today
            self.grace_period_expiry_date = add_to_date(today(), days=default_days)

            # Optional: Log the auto-setting of grace period
            if not frappe.flags.get("suppress_grace_period_message"):
                frappe.msgprint(
                    _("Grace period expiry date automatically set to {0} days from today ({1})").format(
                        default_days, frappe.format(self.grace_period_expiry_date, {"fieldtype": "Date"})
                    ),
                    indicator="info",
                    alert=True,
                )

    @staticmethod
    def auto_apply_grace_period_if_enabled(member_name):
        """Apply grace period automatically if enabled in settings"""
        settings = frappe.get_single("Verenigingen Settings")

        if not getattr(settings, "grace_period_auto_apply", False):
            return False

        # Find active membership for this member
        membership = frappe.get_value("Membership", {"member": member_name, "status": "Active"}, "name")

        if not membership:
            return False

        # Get membership document
        membership_doc = frappe.get_doc("Membership", membership)

        # Check if already in grace period
        if membership_doc.grace_period_status == "Grace Period":
            return False

        # Apply grace period
        membership_doc.grace_period_status = "Grace Period"
        membership_doc.grace_period_reason = "Automatically applied due to overdue payments"

        # An Active membership is always submitted (docstatus=1), and the
        # grace-period fields are not allow_on_submit, so a plain save() raises
        # UpdateAfterSubmitError. Allow the post-submit field update (same pattern
        # used by cancel_membership / process_membership_statuses).
        membership_doc.flags.ignore_validate_update_after_submit = True

        # Set the expiry date explicitly. set_grace_period_expiry() is normally
        # invoked from validate(), but Frappe runs validate() only for the "save"
        # and "submit" actions -- an update on a submitted (docstatus=1) document is
        # the "update_after_submit" action, which skips validate() entirely. Without
        # this explicit call the grace period would be applied with NO expiry date,
        # so it would never actually expire (and a later re-validate would throw
        # "Grace period expiry date is required").
        frappe.flags.suppress_grace_period_message = True
        membership_doc.set_grace_period_expiry()
        membership_doc.save()
        frappe.flags.suppress_grace_period_message = False

        return True

    # DEPRECATED: Legacy fee calculation method - use dues schedule system instead
    def calculate_effective_amount(self):
        """DEPRECATED: Calculate the effective amount and difference from standard

        This method is deprecated. Use the Membership Dues Schedule system instead.
        Maintained for backward compatibility only.
        """
        frappe.log_error(
            "calculate_effective_amount method is deprecated. Use dues schedule system instead.",
            "Deprecated Function",
        )

        # Get amount from dues schedule template (explicit configuration)
        if self.membership_type:
            template = load_template_for_membership_type(self.membership_type)
            if not template.suggested_amount:
                frappe.throw(
                    f"Dues schedule template '{template.name}' must have a suggested_amount configured"
                )
            return template.suggested_amount
        return 0

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.FINANCIAL)
    def get_billing_amount(self):
        """Get the billing amount for this membership"""
        # Get amount from member's dues schedule if exists
        if self.member:
            repo = DuesScheduleRepository()
            dues_schedule_info = repo.get_active_schedule(self.member, fields=["dues_rate"])
            if dues_schedule_info:
                return dues_schedule_info.dues_rate

        # Fallback to membership type template amount
        if self.membership_type:
            template = load_template_for_membership_type(self.membership_type)
            if not template.suggested_amount:
                frappe.throw(
                    f"Dues schedule template '{template.name}' must have a suggested_amount configured"
                )
            return template.suggested_amount

        return 0

    def update_member_status(self):
        """Update the membership status in the Member document"""
        if self.member:
            try:
                member = frappe.get_doc("Member", self.member)
                member.save()  # This will trigger the update_membership_status method
            except frappe.PermissionError:
                # If user doesn't have permission to update member, skip
                frappe.logger().debug(
                    f"Skipping member status update for {self.member} due to permission error"
                )

    def update_member_current_membership_plan(self):
        """Update the member's current_membership_plan and current_dues_schedule fields when membership becomes active"""
        if not self.member or self.status != "Active":
            return

        try:
            member_doc = frappe.get_doc("Member", self.member)
            member_doc.current_membership_plan = self.name

            # Also update current_dues_schedule to match the member's dues schedule
            dues_schedule_name = frappe.db.get_value(
                "Membership Dues Schedule",
                {"member": self.member, "status": "Active", "is_template": 0},
                "name",
            )
            if dues_schedule_name:
                member_doc.current_dues_schedule = dues_schedule_name

            # System update: bypasses fee override validation
            with server_context(MEMBER_SYSTEM_UPDATE, subject=self.member):
                member_doc.save()
            frappe.logger().info(
                f"Updated current_membership_plan for member {self.member} to {self.name}"
                + (f" and current_dues_schedule to {dues_schedule_name}" if dues_schedule_name else "")
            )
        except QueryDeadlockError:
            # Same reasoning as update_member_duration below (#3203): 1213 rolled everything back.
            raise
        except Exception as e:
            frappe.log_error(
                title="Membership current plan update failed",
                message=f"Failed to update member fields for {self.member}: {str(e)}",
            )
            # Don't fail the membership submission if this update fails

    def update_member_duration(self):
        """Update the member's cumulative membership duration when membership is submitted"""
        if not self.member:
            return

        # The duration is a display string that nothing recalculates, so a lock wait timeout (1205)
        # must not abort the submit (maintainer ruling on #3203). It can leave the Member save
        # half-applied, hence the savepoint: only this update is undone, never the submit's work.
        savepoint = safe_savepoint_name("member_duration", frappe.generate_hash(length=8))
        frappe.db.savepoint(savepoint)
        try:
            from verenigingen.services.member.utils.membership_duration_service import (
                update_member_duration_fields,
            )

            member_doc = frappe.get_doc("Member", self.member)
            result = update_member_duration_fields(member_doc)

            if result.success:
                # System update: bypasses fee override validation
                with server_context(MEMBER_SYSTEM_UPDATE, subject=self.member):
                    member_doc.save()
                duration = result.data.get("duration") if result.data else None
                frappe.logger().info(f"Updated membership duration for {self.member}: {duration}")
            release_savepoint_if_present(savepoint)
        except QueryDeadlockError:
            # 1213 rolled the whole transaction back, savepoints included: rolling back to ours
            # would raise 1305, and submitting on top of it commits a half-empty unit of work
            # (#3203, rule from #2700).
            raise
        except QueryTimeoutError as e:
            # 1205 leaves the transaction and this savepoint intact (innodb_rollback_on_timeout=OFF),
            # so undo the partly-applied Member save and carry on.
            rollback_to_savepoint(savepoint)
            frappe.log_error(
                title="Membership duration update timed out (lock wait)",
                message=f"Rolled back the duration update for {self.member}: {str(e)}",
            )
        except Exception as e:
            frappe.log_error(
                title="Membership duration update failed",
                message=f"Failed to update membership duration for {self.member}: {str(e)}",
            )
            # Don't fail the membership submission if this update fails


def on_submit(doc, method=None):
    """
    This is called when a membership document is submitted.
    It simply calls the document's on_submit method.
    """
    # The class already has on_submit method, so this is just a passthrough


def on_cancel(doc, method=None):
    """
    This is called when a membership document is cancelled.
    It simply calls the document's on_cancel method.
    """
    # The class already has on_cancel method, so this is just a passthrough


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def cancel_membership(
    membership_name: str,
    cancellation_date: str = None,
    cancellation_reason: str = None,
    cancellation_type: str = "Immediate",
):
    """
    Cancel a membership with the given details
    - cancellation_date: Date when the cancellation was requested
    - cancellation_reason: Reason for cancellation
    - cancellation_type: "Immediate" or "End of Period"
    """
    if not cancellation_date:
        cancellation_date = nowdate()

    membership = frappe.get_doc("Membership", membership_name)

    # For unsubmitted memberships, allow immediate cancellation without restrictions
    if membership.docstatus == 0:
        frappe.msgprint(_("Draft membership can be cancelled without restrictions"))
        return membership.name

    # Check if minimum period enforcement is enabled for this membership type
    membership_type = (
        frappe.get_doc("Membership Type", membership.membership_type) if membership.membership_type else None
    )
    enforce_minimum = membership_type.get("enforce_minimum_period", True) if membership_type else True

    # Check 1-year minimum period for submitted memberships if enforcement is enabled
    if membership.docstatus == 1 and enforce_minimum:
        min_membership_period = add_months(getdate(membership.start_date), 12)
        if DateRangeValidator.is_date_before(cancellation_date, min_membership_period):
            # Check if user is an admin
            is_admin = Roles.SYSTEM_MANAGER in frappe.get_roles(frappe.session.user)

            if is_admin:
                # Show warning but allow cancellation
                frappe.msgprint(
                    _(
                        "Warning: Membership is being cancelled before the minimum 1-year period. This is allowed for administrators only."
                    ),
                    indicator="yellow",
                    alert=True,
                )
            else:
                frappe.throw(_("Cancellation is only allowed after a minimum membership period of 1 year"))

    # The End of Period of a Lifetime membership is not its renewal date, 50 years ahead: it is the end of
    # the minimum year, or the cancellation date when that is later or there is no minimum (#5033).
    if cancellation_type == "End of Period" and membership_type_has_no_dues_schedule(
        membership.membership_type
    ):
        end = getdate(cancellation_date)
        membership.renewal_date = (
            max(end, getdate(add_months(membership.start_date, 12))) if enforce_minimum else end
        )

    # Set cancellation details
    membership.cancellation_date = cancellation_date
    membership.cancellation_reason = cancellation_reason
    membership.cancellation_type = cancellation_type

    # Immediate cancellation updates status right away
    if cancellation_type == "Immediate":
        membership.status = "Cancelled"
        _cancel_linked_dues_schedule(membership.name, member=membership.member)

    # For end of period, status remains active until renewal date
    membership.flags.ignore_validate_update_after_submit = True
    membership.save()

    frappe.msgprint(_("Membership {0} has been cancelled").format(membership.name))
    return membership.name


def _same_date(first, second) -> bool:
    return (getdate(first) if first else None) == (getdate(second) if second else None)


def _cancel_linked_dues_schedule(membership_name, member=None):
    """Cancel the dues schedule with its membership, unless another one still needs it (#1938, #4864).

    Left Active it keeps billing on the old cadence, and the next Membership for the member only
    re-types it instead of creating its own.
    With ``member`` (every cancellation) the last live Membership takes every live schedule of theirs
    along, whatever its link says (#2134, #4855). While another Membership of the member is live, the
    schedule that bills them stays and follows that one; only a spare one of this Membership ends.
    A Lifetime Membership needs no schedule (#4450), so it keeps none here; an old schedule of a Lifetime
    type that is its own is left alone, as when such a Membership is submitted.
    """
    from verenigingen.services.termination.termination_integration import cancel_dues_schedule_safe

    live = _get_other_live_memberships(member, membership_name) if member else []
    others = [other for other in live if not membership_type_has_no_dues_schedule(other.membership_type)]
    lifetime = {other.name for other in live} - {other.name for other in others}
    # Cancelled ones are dropped here, not in the query: a range on `status` also locks the next
    # member's schedule (#4783).
    # An amendment may have replaced one since our snapshot: the locking read refuses that.
    schedules = _lock_rows_of_member(
        "Membership Dues Schedule",
        member,
        ["name", "membership", "membership_type", "status"],
        {"is_template": 0} if member else {"membership": membership_name},
    )
    # Active first: Membership Dues Schedule.validate refuses any save of a member's schedule while
    # ANOTHER of theirs is Active, so a Paused one only cancels after it.
    schedules.sort(key=lambda schedule: schedule.status or "")
    schedules = [schedule for schedule in schedules if schedule.status != "Cancelled"]
    kept = _schedule_that_stays(schedules, membership_name, others) if others else None
    for schedule in schedules:
        if schedule is kept or (others and schedule.membership != membership_name):
            continue
        if schedule.membership in lifetime and membership_type_has_no_dues_schedule(schedule.membership_type):
            continue
        if not cancel_dues_schedule_safe(schedule.name):
            frappe.throw(
                _("Could not cancel dues schedule {0}; membership not cancelled").format(schedule.name)
            )
    if kept:
        _keep_dues_schedule_for(kept, membership_name, others)


def _schedule_that_stays(schedules, membership_name, others):
    """The live schedule of another live membership; without one, that of the membership that ends."""
    other_names = {other.name for other in others}
    live = [s for s in schedules if s.status in LIVE_SCHEDULE_STATUSES]
    return min(
        live,
        key=lambda s: (s.membership not in other_names, s.membership != membership_name),
        default=None,
    )


def _keep_dues_schedule_for(kept, membership_name, others):
    """Hand the schedule to the live membership and tell staff what it bills from now on.

    A fault in the remaining membership never stops the ending of this one: the schedule is then paused.
    """
    owner = next((other for other in others if other.name == kept.membership), others[0])
    require_schedule_still_live(kept.name)
    messages_before = len(frappe.local.message_log)
    try:
        schedule = _hand_over_dues_schedule(kept.name, owner)
    except (*NON_RESUMABLE_DB_ERRORS, JobTimeoutException):
        raise
    except Exception as e:
        del frappe.local.message_log[messages_before:]  # a refusal inside is part of our message
        _pause_dues_schedule_for_staff(kept.name, owner, strip_html(str(e)))
        return

    message = _(
        "Dues schedule {0} (status {1}) was not cancelled: it stays in use for membership {2} ({3}). "
        "The amount stays {4} ({5})."
    ).format(
        get_link_to_form("Membership Dues Schedule", schedule.name),
        _(schedule.status),
        get_link_to_form("Membership", owner.name),
        owner.membership_type,
        fmt_money(schedule.dues_rate, currency=schedule.currency),
        _(schedule.billing_frequency),
    )
    if frappe.db.get_value("Membership", membership_name, "membership_type") != owner.membership_type:
        message += " " + _("The two memberships have different types: check that this amount is right.")
    frappe.msgprint(message, title=_("Dues schedule kept"), indicator="orange")


def _pause_dues_schedule_for_staff(schedule_name, membership, reason):
    """Stop the billing, change nothing else, and say what staff must do. The comment is for the jobs.

    Paused and not Cancelled: a job makes a new schedule at the standard amount for a member without one.
    """
    if frappe.db.get_value("Membership Dues Schedule", schedule_name, "status") == "Active":
        # Not through save(): what made the schedule unfit for the hand-over could refuse that as well.
        frappe.db.set_value("Membership Dues Schedule", schedule_name, "status", "Paused")
    message = _(
        "Dues schedule {0} could not be moved to membership {1} ({2}), so it is stopped and nothing is "
        "invoiced: {3} If that membership is free, leave the schedule as it is. Otherwise fill in that "
        "membership, its type and the right amount in the schedule, and set the status to Active."
    ).format(
        get_link_to_form("Membership Dues Schedule", schedule_name),
        get_link_to_form("Membership", membership.name),
        membership.membership_type,
        reason.rstrip(". ") + ".",
    )
    frappe.get_doc("Membership Dues Schedule", schedule_name).add_comment("Comment", message)
    frappe.msgprint(message, title=_("Dues schedule stopped"), indicator="red")


def _hand_over_dues_schedule(schedule_name, membership):
    """Let the member's schedule follow ``membership``: the link, and the type that invoicing compares.

    The rate and the billing frequency are not touched. All or nothing: if the type is refused, the link
    does not move either.
    """
    savepoint = safe_savepoint_name("hand_over_schedule", frappe.generate_hash(length=8))
    frappe.db.savepoint(savepoint)
    try:
        schedule = frappe.get_doc("Membership Dues Schedule", schedule_name, for_update=True)
        if schedule.membership != membership.name:
            schedule.db_set("membership", membership.name)
        if schedule.membership_type != membership.membership_type:
            _follow_membership_type(schedule, membership.membership_type)
    except (*NON_RESUMABLE_DB_ERRORS, JobTimeoutException):
        raise
    except Exception:
        rollback_to_savepoint(savepoint)
        raise
    release_savepoint_if_present(savepoint)
    return schedule


def _follow_membership_type(schedule, membership_type):
    schedule.membership_type = membership_type
    # Get template from membership type if available
    template_name = frappe.get_doc("Membership Type", membership_type).dues_schedule_template
    if template_name:
        template = frappe.get_doc("Membership Dues Schedule", template_name)
        # Validate template has required configuration
        if not template.suggested_amount:
            raise ValueError(
                _("Dues schedule template {0} of membership type {1} has no suggested amount.").format(
                    template_name, membership_type
                )
            )
        schedule.minimum_amount = template.minimum_amount if template.minimum_amount is not None else 0
        schedule.suggested_amount = template.suggested_amount
    schedule.save()


def cancel_dues_schedule_if_end_of_period_cancelled(membership):
    """Stop the schedule of a membership whose End-of-Period cancellation has run its course (#2134).

    Called wherever a period ends: the branch that finishes the cancellation, and both expiry writers
    (this module's job and scheduler.process_expired_memberships), because an End-of-Period cancellation
    that is only reached after the renewal date is marked Expired, never Cancelled.
    """
    if membership.cancellation_date and membership.cancellation_type == "End of Period":
        _cancel_linked_dues_schedule(membership.name, member=membership.member)


def _get_other_live_memberships(member, membership_name) -> list:
    """The member's other submitted memberships that are not finished; Active ones first, then the newest."""
    others = [
        m
        for m in _lock_memberships(member)
        if m.name != membership_name and m.docstatus == 1 and m.status not in ("Cancelled", "Expired")
    ]
    others.sort(key=lambda m: (m.start_date, m.creation), reverse=True)
    return sorted(others, key=lambda m: m.status)


def _lock_memberships(member) -> list:
    """All memberships of the member, read under lock.

    What another session submits or cancels at this moment then counts as what it becomes; a plain read
    answers from our snapshot. All of them before any other lock on one of them: of two people who
    cancel two memberships of one member, the second then waits for the first (#4864).
    """
    return _lock_rows_of_member(
        "Membership", member, ["name", "membership_type", "docstatus", "status", "start_date", "creation"]
    )


def _lock_rows_of_member(doctype, member, fields, filters=None) -> list:
    """The member's rows of ``doctype``, locked by name and in name order, as they are now (#4864).

    A locking read by another column locks what its plan walks, which without an index on that column is
    every row of the table. So the names are read without a lock and each row is locked by its name. A
    last locking read, forced over the member index, sees rows added since our snapshot; a set that
    differs from what we locked is refused. It also holds the gap, so none is added before we commit.
    Without ``member`` (no index to force) the rows are only locked by name.
    """
    filters = dict(filters or {})
    if member:
        filters["member"] = member
    names = sorted(frappe.get_all(doctype, filters=filters, pluck="name"))
    rows = [
        frappe.db.get_value(doctype, name, fields, as_dict=True, for_update=True, order_by=None)
        for name in names
    ]
    if not member:
        return [row for row in rows if row]

    table = frappe.qb.DocType(doctype)
    query = frappe.qb.from_(table).force_index("member_index").select(table.name).for_update()
    for field, value in filters.items():
        query = query.where(table[field] == value)
    if None in rows or set(query.run(pluck=True)) != set(names):
        frappe.throw(
            _(
                "The memberships or dues schedules of member {0} were changed by somebody else at the same moment. Please try again."
            ).format(member)
        )
    return rows


def on_doctype_update():
    """The locking reads of a cancellation force this index (#4864)."""
    frappe.db.add_index("Membership", ["member"], "member_index")


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def sync_membership_payments(membership_name: str = None):
    """
    Sync payment details for a membership or all active memberships
    """
    if membership_name:
        frappe.msgprint(
            _("Payment sync from legacy system is deprecated. Use dues schedule system instead."),
            indicator="orange",
            alert=True,
        )
        return True
    else:
        frappe.msgprint(
            _("Payment sync from legacy system is deprecated. Use dues schedule system instead."),
            indicator="orange",
            alert=True,
        )
        count = 0

        return count


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def process_membership_statuses():
    """
    Scheduled job to update membership statuses based on dates and payments
    - Expire memberships past renewal date
    - Mark memberships as inactive if payment is overdue
    - Auto-renew memberships if configured

    Commits per membership and rolls back on a lock error, which is raised after the loop, as
    scheduler._process_expired_memberships_impl does (#4783).
    """
    # using getdate, today from top-level import

    # Get memberships that need status updates
    memberships = frappe.get_all(
        "Membership",
        filters={"docstatus": 1, "status": ["not in", ["Cancelled", "Expired"]]},
        fields=["name", "renewal_date", "status"],
    )

    today_date = getdate(today())
    first_lock_error = None

    for membership_info in memberships:
        frappe.db.commit()  # keeps the previous one and starts a fresh snapshot, as in the scheduler
        try:
            with atomic_status_transition("membership_status"):
                _process_membership_status(membership_info.name, today_date)

        except Exception as e:
            reraise_if_job_timeout(e)
            if isinstance(e, NON_RESUMABLE_DB_ERRORS):
                frappe.db.rollback()
                first_lock_error = first_lock_error or e
            frappe.log_error(
                f"Error processing membership status for {membership_info.name}: {str(e)}",
                "Membership Status Update Error",
            )
    frappe.db.commit()

    if first_lock_error:
        raise first_lock_error
    return True


def _process_membership_status(membership_name, today_date):
    """Expire one membership past its renewal date, or finish its End-of-Period cancellation."""
    membership = frappe.get_doc("Membership", membership_name)
    if membership.docstatus != 1 or membership.status in ("Cancelled", "Expired"):
        return  # changed since the caller's list was read

    # Check expiry - if past renewal date
    # Note: Auto-renewal is handled by the billing system, not individual memberships
    if membership.renewal_date and DateRangeValidator.is_date_before(membership.renewal_date, today_date):
        # Mark as expired - renewal is handled by the billing/dues schedule system
        cancel_dues_schedule_if_end_of_period_cancelled(membership)
        membership.status = "Expired"
        membership.flags.ignore_validate_update_after_submit = True
        membership.save()

        frappe.logger().info(f"Marked membership {membership.name} as Expired")

    # Check cancellations with end-of-period dates that have now been reached
    elif membership.cancellation_date and membership.cancellation_type == "End of Period":
        if DateRangeValidator.is_date_today_or_before(membership.renewal_date, today_date):
            cancel_dues_schedule_if_end_of_period_cancelled(membership)
            membership.status = "Cancelled"
            membership.flags.ignore_validate_update_after_submit = True
            membership.save()

            frappe.logger().info(f"Processed end-of-period cancellation for membership {membership.name}")


def verify_signature(data, signature, secret_key=None):
    """
    Verify a signature for webhook data (for donation verification)
    Args:
        data (dict or str): The data to verify
        signature (str): The signature received
        secret_key (str, optional): The secret key to use for verification.
                                   If not provided, will use config value.
    Returns:
        bool: True if signature is valid, False otherwise
    """
    import hashlib
    import hmac

    # using frappe from top-level import

    if not secret_key:
        # Get secret key from configuration
        secret_key = frappe.conf.get("webhook_secret_key")
        if not secret_key:
            frappe.log_error(
                "No webhook_secret_key found in configuration", "Payment Signature Verification Error"
            )
            return False
    # Convert data to string if it's a dict
    if isinstance(data, dict):
        import json

        data = json.dumps(data)
    # Convert to bytes if it's not already
    if isinstance(data, str):
        data = data.encode("utf-8")
    if isinstance(secret_key, str):
        secret_key = secret_key.encode("utf-8")
    # Create signature
    computed_signature = hmac.new(secret_key, data, hashlib.sha256).hexdigest()
    # Compare signatures (using constant-time comparison to prevent timing attacks)
    return safe_compare_digest(computed_signature, signature)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.REPORTING)
def show_all_invoices(membership_name: str):
    """
    Get all invoices related to a membership through direct links or the
    member's customer record.
    """
    require_record_permission("Membership", membership_name)  # #965: tier is not ownership
    membership = frappe.get_doc("Membership", membership_name)
    invoices = []

    # Look for invoices that might be directly linked to the membership.
    # Sales Invoice has no `membership` column (only a `member` custom field), so
    # querying it unconditionally raises "Unknown column 'membership'". Guard on
    # the field's existence so the endpoint degrades to the member/customer lookup
    # below instead of crashing.
    if frappe.get_meta("Sales Invoice").has_field("membership"):
        direct_invoices = frappe.get_all(
            "Sales Invoice",
            filters={
                "docstatus": 1,
                "membership": membership.name,
            },
            fields=["name", "posting_date", "grand_total", "outstanding_amount", "status", "due_date"],
        )
    else:
        direct_invoices = []

    for inv in direct_invoices:
        # Check if this invoice is already in our list (to avoid duplicates)
        if not any(existing["invoice"] == inv.name for existing in invoices):
            invoices.append(
                {
                    "invoice": inv.name,
                    "date": inv.posting_date,
                    "amount": inv.grand_total,
                    "outstanding": inv.outstanding_amount,
                    "status": inv.status,
                    "due_date": inv.due_date,
                    "source": "Direct Link",
                }
            )

    # Look for invoices related to the member
    if membership.member:
        member = frappe.get_doc("Member", membership.member)

        # If the member has a linked customer
        if member.customer:
            customer_invoices = frappe.get_all(
                "Sales Invoice",
                filters={
                    "docstatus": 1,
                    "customer": member.customer,
                    "posting_date": [
                        "between",
                        [membership.start_date, membership.renewal_date or "2099-12-31"],
                    ],
                },
                fields=["name", "posting_date", "grand_total", "outstanding_amount", "status", "due_date"],
            )

            for inv in customer_invoices:
                # Check if this invoice is already in our list (to avoid duplicates)
                if not any(existing["invoice"] == inv.name for existing in invoices):
                    invoices.append(
                        {
                            "invoice": inv.name,
                            "date": inv.posting_date,
                            "amount": inv.grand_total,
                            "outstanding": inv.outstanding_amount,
                            "status": inv.status,
                            "due_date": inv.due_date,
                            "source": "Member/Customer",
                        }
                    )

    # Sort all invoices by date (newest first)
    invoices.sort(key=lambda x: x["date"] or "1900-01-01", reverse=True)

    return invoices


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_member_sepa_mandates(
    doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | str
):
    """Get SEPA mandates for a specific member"""
    # Link-search callers pass `filters` as a dict, but it can also arrive as a
    # JSON string; the body uses .get(), so normalise to a dict here. Declaring
    # the annotation as dict (not str) also stops the v16 typing validator from
    # rejecting the dict that real search calls deliver.
    if isinstance(filters, str):
        import json

        filters = json.loads(filters) if filters else {}
    member = filters.get("member")

    if not member:
        # Try to get member from membership document
        if filters.get("doctype") == "Membership" and filters.get("name"):
            membership = frappe.get_doc("Membership", filters.get("name"))
            member = membership.member

    if not member:
        return []

    # Get active SEPA mandates for this member
    return frappe.db.sql(
        """
        SELECT
            sm.name,
            sm.mandate_id,
            sm.status
        FROM `tabSEPA Mandate` sm
        WHERE
            sm.member = %s
            AND sm.status = 'Active'
            AND sm.used_for_memberships = 1
            AND (sm.name LIKE %s OR sm.mandate_id LIKE %s)
        ORDER BY sm.creation DESC
    """,
        (member, "%" + txt + "%", "%" + txt + "%"),
    )


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def revert_to_standard_amount(membership_name: str, reason: str = None):
    """Revert membership to use standard membership type amount"""

    membership = frappe.get_doc("Membership", membership_name)

    # Check permissions
    if not frappe.has_permission("Membership", "write", membership):
        frappe.throw(_("No permission to modify this membership"))

        # DEPRECATED:     if not membership.uses_custom_amount:
        frappe.throw(_("This membership is already using the standard amount"))

    # DEPRECATED:     old_amount = membership.custom_amount

    # Revert to standard amount
    # DEPRECATED:     membership.uses_custom_amount = 0
    # DEPRECATED:     membership.custom_amount = None
    # DEPRECATED:     membership.amount_reason = reason or "Reverted to standard amount"
    membership.flags.ignore_validate_update_after_submit = True
    membership.save()

    # Get standard amount from template (required configuration)
    template = load_template_for_membership_type(membership.membership_type)

    if not template.suggested_amount:
        frappe.throw(
            f"Dues schedule template for membership type '{membership.membership_type}' must have a suggested_amount configured"
        )
    standard_amount = template.suggested_amount

    return {
        "success": True,
        "old_amount": 0,  # Placeholder for backward compatibility
        "new_amount": standard_amount,
        "message": _("Reverted to standard amount: {0}").format(
            frappe.format_value(standard_amount, {"fieldtype": "Currency"})
        ),
    }


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def allow_multiple_memberships(member: str):
    """Set a flag to allow creating multiple memberships for a member"""
    frappe.flags.allow_multiple_memberships = True
    return True
