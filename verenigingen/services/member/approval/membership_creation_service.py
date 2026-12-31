"""
Membership Creation Service - Handles membership creation during member application approval.

This service extracts the complex 226-line create_membership_on_approval() method from
Member DocType into focused, testable methods.

Key Responsibilities:
    - Validate membership creation parameters
    - Handle CSV import custom fee logic
    - Create or reuse membership records
    - Ensure dues schedules exist
    - Generate membership invoices
    - Consolidate member field updates
    - Handle rollback on failures

Architecture:
    - StatelessService base class with unified logging and metrics
    - Each method handles ONE specific responsibility
    - Clear input/output contracts
    - Comprehensive error handling
    - Maintains rollback/retry logic from original implementation

ERROR HANDLING PATTERN: Exception-Based Pattern
===============================================
All methods raise exceptions on errors: frappe.ValidationError, frappe.PermissionError

Rationale: Internal business logic service called only from Member.create_membership_on_approval().
Exception pattern provides:
- Automatic transaction rollback on errors
- Frappe UI error display integration
- Transactional behavior (all-or-nothing)
- Cleaner code without constant result checking

See: docs/patterns/ERROR_HANDLING_PATTERNS.md
"""

import contextlib

import frappe
from frappe import _
from frappe.utils import add_months, date_diff, flt, getdate, today

from verenigingen.services.billing.agreed_dues import (
    APPROVAL_REASON,
    application_rate,
    billing_period,
    last_ended_schedule,
    left_over_schedules,
    rejoin_rate,
    template_terms,
)
from verenigingen.services.billing.billing_period_calculator import (
    membership_type_has_no_dues_schedule,
    no_dues_schedule_message,
)
from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.utils.service_error_handler import create_service_result, handle_service_error
from verenigingen.utils.status_transition_guard import (
    MEMBER_SYSTEM_UPDATE,
    MEMBERSHIP_CSV_IMPORT,
    server_context,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


class MembershipCreationService(StatelessService):
    """Service for creating memberships during member approval workflow"""

    def __init__(self):
        super().__init__(service_name="MembershipCreationService")

    def _validate_membership_creation_inputs(
        self,
        member_doc,
        start_date=None,
        custom_dues_rate=None,
        approval_fields=None,
        is_csv_import=False,
    ):
        """
        Validate all inputs for membership creation.

        Provides comprehensive input validation at service layer for defense-in-depth.

        Args:
            member_doc: Member document instance
            start_date: Custom start date for membership (optional)
            custom_dues_rate: Custom dues rate for CSV imports (optional)
            approval_fields: Dict of approval fields to set (optional)

        Raises:
            frappe.ValidationError: If any validation fails
        """
        # Validate member_doc is a valid document
        if not member_doc:
            frappe.throw(_("Member document is required"))

        if not hasattr(member_doc, "doctype") or member_doc.doctype != "Member":
            frappe.throw(_("Invalid member document provided"))

        if not member_doc.name:
            frappe.throw(_("Member document must be saved before creating membership"))

        # Validate start_date if provided (skip for imports — historic dates are expected)
        if start_date and not is_csv_import:
            from verenigingen.utils.validation_utilities import validate_historical_date_window

            validate_historical_date_window(
                start_date,
                max_years_past=5,
                max_days_future=30,
                field_name="start_date",
                throw_on_error=True,
            )

        # Validate custom_dues_rate if provided
        if custom_dues_rate is not None:
            try:
                rate = float(custom_dues_rate)
                if rate < 0:
                    frappe.throw(
                        _("Custom dues rate must be non-negative. Provided: {0}").format(custom_dues_rate)
                    )
                if rate > 10000:  # Sanity check for reasonable dues amount
                    frappe.throw(
                        _("Custom dues rate seems unreasonably high: {0}. Please verify.").format(
                            custom_dues_rate
                        )
                    )
            except (TypeError, ValueError):
                frappe.throw(
                    _("Custom dues rate must be a valid number. Provided: {0}").format(custom_dues_rate)
                )

        # Validate approval_fields if provided
        if approval_fields is not None and not isinstance(approval_fields, dict):
            frappe.throw(
                _("Approval fields must be a dictionary. Provided type: {0}").format(
                    type(approval_fields).__name__
                )
            )

    def create_membership_on_approval(
        self,
        member_doc,
        start_date=None,
        create_invoice=True,
        custom_dues_rate=None,
        custom_rate_reason=None,
        is_csv_import=False,
        approval_fields=None,
        system_follow_on=False,
        agreed_amount=None,
    ):
        """
        Create membership record when application is approved.

        This is the main orchestration method that coordinates all membership creation steps.

        Args:
            member_doc: Member document instance
            start_date: Custom start date for membership (defaults to today)
            create_invoice: Whether to create invoice (False for historic CSV imports)
            custom_dues_rate: Custom dues rate for CSV imports
            custom_rate_reason: Reason for custom dues rate
            is_csv_import: Flag indicating CSV import with historic date
            approval_fields: Dict of approval fields to set
            system_follow_on: Run the dues schedule and invoice steps (4 and 5) with permission checks
                bypassed, as the acting user.
                Only for a caller that has already authorised the approver (#1930: a chapter board
                approver); every other caller keeps its own permissions for those steps.
            agreed_amount: The amount the reviewer filled in for the approved type; 0 counts, None is "not
                filled in" (#4908)

        Returns:
            Membership: Created or reused membership document

        Raises:
            frappe.ValidationError: If validation fails
            Exception: For other errors during creation
        """
        try:
            self.logger.info(
                f"MembershipCreationService: Starting for {member_doc.name}, "
                f"start_date={start_date}, create_invoice={create_invoice}, "
                f"custom_dues_rate={custom_dues_rate}"
            )

            # Step 0: Validate all inputs (defense-in-depth)
            self._validate_membership_creation_inputs(
                member_doc, start_date, custom_dues_rate, approval_fields, is_csv_import
            )

            # Step 1: Validate membership creation parameters
            membership_type = self._validate_and_get_membership_type(member_doc)

            # Step 2: Handle CSV import custom fee (if applicable)
            if custom_dues_rate:
                self._set_csv_import_custom_fee(member_doc, custom_dues_rate, custom_rate_reason)

            # Step 3: Get existing membership or create new one
            membership = self._get_or_create_membership(
                member_doc, membership_type, start_date, is_csv_import
            )

            # Step 4: Ensure dues schedule exists
            if agreed_amount is None and custom_dues_rate not in (None, ""):
                agreed_amount = custom_dues_rate
            with self._follow_on_privileges(system_follow_on):
                self._ensure_dues_schedule_exists(
                    member_doc, membership, membership_type, agreed_amount, from_application=not is_csv_import
                )

            if not is_csv_import and membership_type_has_no_dues_schedule(membership_type.name):
                approval_fields = {
                    **(approval_fields or {}),
                    **self._settle_lifetime_amount(member_doc, membership_type, agreed_amount),
                }

            # Step 4b: A Fixed date door plan starts the member's periods at its anchor (#3450)
            anchor = self._apply_fixed_date_anchor(member_doc, membership, membership_type)
            if is_csv_import and not anchor:
                self._anchor_import_at_current_period(member_doc, membership)

            # Step 5: Generate invoice (if needed). The invoice covers the period from the anchor. An anchor
            # still ahead never gets here: the approval caller turned create_invoice off for it (see
            # _invoice_due_at_approval), and the scheduler invoices the period that begins there.
            invoice = None
            if create_invoice:
                with self._follow_on_privileges(system_follow_on):
                    invoice = self._create_membership_invoice(
                        member_doc, membership, membership_type, period_start=anchor
                    )

            # Step 6: Consolidate all member field updates
            dues_schedule = self._consolidate_member_updates(
                member_doc, membership, invoice, approval_fields, custom_dues_rate
            )

            # Step 7: Save member with rollback on failure
            self._save_member_with_rollback(member_doc, membership, dues_schedule, invoice, approval_fields)

            self.logger.info(
                f"MembershipCreationService: Successfully created membership for {member_doc.name}"
            )
            return membership

        except frappe.PermissionError:
            # Re-raise unchanged. frappe.PermissionError is raised bare by
            # frappe/model/document.py::raise_no_permission_to, so str(e) is "" and
            # wrapping it produced a literal "Error creating membership: " with
            # nothing after the colon -- the caller could not tell a permission
            # failure from any other, and the doctype and permission type were lost.
            # The type itself is the diagnosis, so preserve it.
            self.logger.error(
                f"MembershipCreationService: permission denied for {member_doc.name} "
                f"as {frappe.session.user}"
            )
            raise
        except NON_RESUMABLE_DB_ERRORS:
            # 1213/1205: the transaction is already gone (or half-applied).
            # `frappe.throw` below would convert it to a ValidationError, which
            # defeats every guard keyed on the original error's TYPE -- including
            # #700's CSV-import row-loop guard, which needs this to still look
            # like a deadlock by the time it gets there.
            raise
        except Exception as e:
            self.logger.error(f"MembershipCreationService: Error for {member_doc.name}: {str(e)}")
            frappe.throw(_("Error creating membership: {0}").format(str(e)))

    def _validate_and_get_membership_type(self, member_doc):
        """
        Validate that member has a selected membership type with a valid dues schedule template.

        Args:
            member_doc: Member document instance

        Returns:
            Document: Membership Type document

        Raises:
            frappe.ValidationError: If no membership type selected or no template configured
        """
        if not member_doc.selected_membership_type:
            frappe.throw(_("No membership type selected for this application"))

        membership_type = frappe.get_doc("Membership Type", member_doc.selected_membership_type)

        # Validate that a dues schedule template is available.
        # Either the membership type has one configured, or the member already has
        # one resolved (e.g. from CSV import via Verenigingen Settings payment period mapping).
        has_application_template = getattr(member_doc, "application_dues_schedule", None)
        if not membership_type.dues_schedule_template and not has_application_template:
            frappe.throw(
                _(
                    "Membership Type '{0}' has no dues schedule template configured. "
                    "Please assign a template to this membership type before approving applications."
                ).format(membership_type.name)
            )

        # Validate that the membership type's template exists (if it has one)
        if membership_type.dues_schedule_template and not frappe.db.exists(
            "Membership Dues Schedule", membership_type.dues_schedule_template
        ):
            frappe.throw(
                _(
                    "Dues schedule template '{0}' configured for membership type '{1}' does not exist. "
                    "Please fix the membership type configuration."
                ).format(membership_type.dues_schedule_template, membership_type.name)
            )

        return membership_type

    def _set_csv_import_custom_fee(self, member_doc, custom_dues_rate, custom_rate_reason):
        """
        Set the transient CSV-import custom dues rate on the in-memory document.

        These csv_import_custom_fee* fields are a short-lived pass-through: they are
        consumed in-memory by _ensure_dues_schedule_exists() to seed the dues
        schedule's custom_amount, then cleared from the DB by
        Membership._clear_csv_import_fee_fields() after use. They are NOT persisted
        on the Member by this flow (the reload() in _consolidate_member_updates()
        discards them). The originating amount is preserved durably on
        application_custom_fee instead - see _consolidate_member_updates().

        Args:
            member_doc: Member document instance
            custom_dues_rate: Custom fee amount
            custom_rate_reason: Reason for custom fee
        """
        # Transient, in-memory only - see docstring for the lifecycle.
        member_doc.csv_import_custom_fee = custom_dues_rate
        member_doc.csv_import_custom_fee_reason = custom_rate_reason or "Imported from CSV"

        self.logger.info(
            f"MembershipCreationService: Set CSV import custom fee {custom_dues_rate} for {member_doc.name}"
        )

    def _get_or_create_membership(self, member_doc, membership_type, start_date, is_csv_import):
        """
        Get existing active membership or create new one.

        Handles retry scenarios where membership was created but approval failed.

        Args:
            member_doc: Member document instance
            membership_type: Membership Type document
            start_date: Membership start date (None = today)
            is_csv_import: Whether this is CSV import

        Returns:
            Document: Membership document (existing or newly created)

        Raises:
            frappe.ValidationError: If existing membership has wrong type/date
        """
        # Check for existing active membership
        existing_membership = frappe.db.get_value(
            "Membership",
            {"member": member_doc.name, "status": "Active", "docstatus": 1},
            ["name", "membership_type", "start_date"],
            as_dict=True,
        )

        if existing_membership:
            return self._handle_existing_membership(member_doc, existing_membership, membership_type)

        # No existing membership - create new one
        return self._create_new_membership(member_doc, membership_type, start_date, is_csv_import)

    def _handle_existing_membership(self, member_doc, existing_membership, membership_type):
        """
        Handle existing membership in retry scenario.

        Args:
            member_doc: Member document instance
            existing_membership: Dict with existing membership data
            membership_type: Membership Type document

        Returns:
            Document: Existing membership if valid for reuse

        Raises:
            frappe.ValidationError: If existing membership cannot be reused
        """
        days_old = date_diff(today(), existing_membership.start_date)
        same_type = existing_membership.membership_type == membership_type.name

        if same_type and days_old <= 1:
            # Existing membership is appropriate - reuse it
            self.logger.info(
                f"MembershipCreationService: Reusing membership {existing_membership.name} "
                f"for {member_doc.name} (retry scenario)"
            )
            return frappe.get_doc("Membership", existing_membership.name)

        # Existing membership is wrong type or too old
        frappe.throw(
            _(
                "Member already has an active membership ({0}) with type '{1}' from {2}. "
                "Please cancel the existing membership before approving with a different type."
            ).format(
                existing_membership.name,
                existing_membership.membership_type,
                frappe.utils.format_date(existing_membership.start_date),
            )
        )

    def _create_new_membership(self, member_doc, membership_type, start_date, is_csv_import):
        """
        Create new membership record.

        Args:
            member_doc: Member document instance
            membership_type: Membership Type document
            start_date: Membership start date (None = today)
            is_csv_import: Whether this is CSV import

        Returns:
            Document: Newly created and submitted membership
        """
        membership = frappe.get_doc(
            {
                "doctype": "Membership",
                "member": member_doc.name,
                "membership_type": membership_type.name,
                "start_date": start_date or today(),
                "status": "Active",
            }
        )

        # CSV import: a back-dated start date still gives a renewal date in the future (proper
        # renewal_date calculation). A server context entered around insert and submit below,
        # never an attribute of the document.
        csv_import_context = (
            server_context(MEMBERSHIP_CSV_IMPORT, subject=member_doc.name)
            if is_csv_import
            else contextlib.nullcontext()
        )

        # Skip the on_submit hook's dues schedule creation — the service layer
        # handles it in _ensure_dues_schedule_exists with proper template resolution
        # (application_dues_schedule, payment_period, etc.).
        membership.flags.skip_dues_schedule_creation = True

        # Use context manager to skip member updates in membership.on_submit()
        # We'll consolidate all updates into one save later for performance
        from verenigingen.utils.document_coordination import skip_child_document_updates

        with (
            csv_import_context,
            skip_child_document_updates(
                member_doc, "Membership", "Consolidating member updates for approval"
            ),
        ):
            membership.insert()
            # reload() guards against #609 (whole-second creation/modified
            # timestamp -> TimestampMismatchError / CannotChangeConstantError on
            # submit(), frappe#38219 precedent). Belt-and-braces alongside the
            # doc_events["*"] on_change normaliser -- see chapter_join.py's
            # matching call for the full rationale.
            membership.reload()
            membership.submit()

        self.logger.info(
            f"MembershipCreationService: Created membership {membership.name} for {member_doc.name}"
        )
        return membership

    def _resolve_dues_template(self, member_doc, membership_type):
        """Resolve which dues schedule template to use for a new member.

        Checks the applicant's selected template (application_dues_schedule) and
        validates it before use. Falls back to the membership type's default template.

        Args:
            member_doc: Member document instance
            membership_type: Membership Type document

        Returns:
            str or None: Template name if applicant selected a valid one, else None (use default)
        """
        selected = getattr(member_doc, "application_dues_schedule", None)
        if not selected:
            return None

        if not frappe.db.exists("Membership Dues Schedule", selected):
            self.logger.warning(
                f"MembershipCreationService: application_dues_schedule '{selected}' "
                f"does not exist, falling back to default"
            )
            return None

        template_fields = frappe.db.get_value(
            "Membership Dues Schedule",
            selected,
            ["is_template", "membership_type"],
            as_dict=True,
        )

        if not template_fields.get("is_template"):
            self.logger.warning(
                f"MembershipCreationService: '{selected}' is not a template, falling back to default"
            )
            return None

        if (
            template_fields.get("membership_type")
            and template_fields["membership_type"] != membership_type.name
        ):
            self.logger.warning(
                f"MembershipCreationService: template '{selected}' belongs to "
                f"'{template_fields['membership_type']}', not '{membership_type.name}', "
                f"falling back to default"
            )
            return None

        self.logger.info(
            f"MembershipCreationService: Using applicant-selected template '{selected}' "
            f"for {member_doc.name}"
        )
        return selected

    def _update_schedule_from_template(self, schedule_name, template_name, rate=None):
        """Update an existing schedule to match a different template.

        Called when the membership on_submit hook auto-created a schedule using the
        default template, but the applicant selected a different one.

        Args:
            schedule_name: Name of the existing schedule to update
            template_name: Name of the template to copy fields from
            rate: The agreed amount; None is the standard amount of the template
        """
        schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)
        self._apply_template_and_amount(schedule, template_name, rate)
        schedule.save()
        self.logger.info(
            f"MembershipCreationService: Updated schedule {schedule_name} " f"from template '{template_name}'"
        )

    def _apply_template_and_amount(self, schedule, template_name, rate=None):
        """Copy the template onto ``schedule`` (unsaved), with ``rate`` or else its standard amount.

        The amount is always written with the frequency: the old number never stays (#4908).
        """
        template = frappe.get_doc("Membership Dues Schedule", template_name)

        copy_fields = [
            "billing_frequency",
            "custom_frequency_number",
            "custom_frequency_unit",
            "contribution_mode",
            "base_multiplier",
            "minimum_amount",
            "suggested_amount",
            "invoice_days_before",
            "billing_day",
            "payment_terms_template",
            "auto_generate",
        ]
        for field in copy_fields:
            value = getattr(template, field, None)
            if value is not None and value != "":
                setattr(schedule, field, value)

        schedule.template_reference = template_name
        schedule.dues_rate = template_terms(template_name)[1] if rate is None else rate

    def _rate_for(self, member_doc, membership_type, template_name, agreed_amount, from_application, last):
        """The amount of the member's schedule under ``template_name`` (rules: agreed_dues, #4908).

        Raises AgreedDuesUnclear instead of choosing an amount nobody agreed on.
        """
        if agreed_amount is not None:
            return flt(agreed_amount)
        period, standard_rate = template_terms(template_name)
        if from_application:
            return application_rate(member_doc, membership_type.name, period, standard_rate, last)
        return rejoin_rate(member_doc, membership_type.name, period, standard_rate)

    def reuse_cancelled_schedule(self, member_doc, membership, membership_type):
        """Reactivate the member's reusable Cancelled schedule for ``membership``; its name, or None (#2134).

        For a Membership that did not come from an application (staff form, API). Raises AgreedDuesUnclear
        when the old agreement does not fit the new membership; nothing is changed then (#4908).
        """
        from verenigingen.services.billing.dues_schedule_lifecycle_service import (
            get_dues_schedule_lifecycle_service,
        )

        schedule_name = get_dues_schedule_lifecycle_service().find_reusable_cancelled_schedule(
            member_doc.name
        )
        if schedule_name:
            self._reactivate_schedule_for_rejoin(
                schedule_name, member_doc, membership, membership_type, from_application=False
            )
        return schedule_name

    def _reactivate_schedule_for_rejoin(
        self,
        schedule_name,
        member_doc,
        membership,
        membership_type,
        agreed_amount=None,
        from_application=True,
    ):
        """Reuse the earlier schedule for the new membership: new template and amount, billed from now.

        The rejoiner who picks no template gets the type's default one, as a new member does.
        """
        template_name = self._resolve_dues_template(member_doc, membership_type) or (
            membership_type.dues_schedule_template
        )
        schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)
        if template_name:
            rate = self._rate_for(
                member_doc, membership_type, template_name, agreed_amount, from_application, last=schedule
            )
            self._apply_template_and_amount(schedule, template_name, rate)
        else:  # only without an application: the old agreement has to fit as it is
            schedule.dues_rate = rejoin_rate(member_doc, membership_type.name, billing_period(schedule), 0)
        # The new Membership may be of another type; invoicing refuses a schedule whose type differs (#2134).
        schedule.membership_type = membership.membership_type

        from verenigingen.services.billing.dues_schedule_lifecycle_service import (
            get_dues_schedule_lifecycle_service,
        )

        get_dues_schedule_lifecycle_service().reactivate_for_rejoin(
            schedule, membership.name, membership.start_date
        )
        schedule.save()
        self.logger.info(
            f"MembershipCreationService: Reactivated dues schedule {schedule_name} for rejoining "
            f"member {member_doc.name} from {membership.start_date}"
        )

    def fixed_date_anchor(self, member_doc, membership_type=None):
        """The coverage anchor approval gives this applicant today (#3450), or None for a Join date plan.

        The plan is the door plan whose template approval resolves for the member, so a reviewer who
        approves under another membership type or template leaves the applicant without an anchor.
        """
        from verenigingen.services.billing.fixed_date_period_anchor import anchor_for_member

        if not (membership_type or member_doc.selected_membership_type):
            return None  # step 1 of the approval refuses this, with its own message
        membership_type = membership_type or frappe.get_doc(
            "Membership Type", member_doc.selected_membership_type
        )
        template_name = self._resolve_dues_template(member_doc, membership_type)
        return anchor_for_member(member_doc, template_name, today())

    def _apply_fixed_date_anchor(self, member_doc, membership, membership_type):
        """Write the anchor on the member's dues schedule and carry it into the membership's renewal date.

        Runs for a created, an existing and a reactivated (rejoin) schedule alike. An anchor still ahead
        also becomes the schedule's next invoice date. Returns the anchor, or None.
        """
        anchor = self.fixed_date_anchor(member_doc, membership_type)
        if not anchor:
            return None
        schedule_name = frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": member_doc.name, "is_template": 0, "status": ["!=", "Cancelled"]},
            "name",
        )
        if not schedule_name:
            return None
        values = {"coverage_anchor_date": anchor}
        if anchor > getdate(today()):
            values["next_invoice_date"] = anchor
        frappe.db.set_value("Membership Dues Schedule", schedule_name, values, update_modified=False)
        if anchor > getdate(membership.start_date):  # only a LATER anchor moves the renewal date
            self._move_renewal_date_to_anchor(membership, anchor)
        return anchor

    def _anchor_import_at_current_period(self, member_doc, membership):
        """Start an imported member's billing at the running period that contains today (#4023).

        The start date gives the member's own day and month; nothing before the period that holds
        the import date is billed, so a start date years back does not become years of catch-up
        invoices. A schedule that already has an anchor (a rejoin) keeps it.
        """
        from verenigingen.services.billing.running_period_anchor import running_period_start_containing

        schedule = frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": member_doc.name, "is_template": 0, "status": ["!=", "Cancelled"]},
            [
                "name",
                "billing_frequency",
                "custom_frequency_number",
                "custom_frequency_unit",
                "coverage_anchor_date",
            ],
            as_dict=True,
        )
        if not schedule or schedule.coverage_anchor_date or not schedule.billing_frequency:
            return
        start = getdate(membership.start_date)
        anchor = running_period_start_containing(
            start,
            today(),
            schedule.billing_frequency,
            schedule.custom_frequency_number,
            schedule.custom_frequency_unit,
        )
        if anchor > start:
            frappe.db.set_value(
                "Membership Dues Schedule",
                schedule.name,
                "coverage_anchor_date",
                anchor,
                update_modified=False,
            )

    @staticmethod
    def _move_renewal_date_to_anchor(membership, anchor):
        """Count the renewal period from the anchor instead of the start date: the same number of months
        the membership's own renewal_date already spans, so every Membership Type rule (minimum year,
        lifetime) keeps applying. renewal_date drives the expiry job and the reminders, and a year from
        approval would end the membership before the period that starts at the anchor is over."""
        start, renewal = getdate(membership.start_date), getdate(membership.renewal_date)
        months = (renewal.year - start.year) * 12 + renewal.month - start.month
        membership.db_set("renewal_date", add_months(anchor, months), update_modified=False)

    @staticmethod
    def _follow_on_privileges(system_follow_on):
        """Permission bypass for one follow-on step when the caller asked for it, else no change."""
        if not system_follow_on:
            return contextlib.nullcontext()
        from verenigingen.utils.secure_operations import authorised_follow_on_steps

        return authorised_follow_on_steps()

    def _ensure_dues_schedule_exists(
        self, member_doc, membership, membership_type, agreed_amount=None, from_application=True
    ):
        """
        Ensure membership dues schedule exists.

        Creates schedule if it doesn't exist. This was previously done in
        membership.on_submit() hook, but that doesn't run for reused memberships.

        Args:
            member_doc: Member document instance
            membership: Membership document
            membership_type: Membership Type document
            agreed_amount: The amount the reviewer or the import gave; 0 counts, None is "not given"
            from_application: False for an import: without an amount only the old agreement can continue
        """
        if membership_type_has_no_dues_schedule(membership_type.name):
            # A Lifetime membership has no schedule (#4450); its amount is on the Member (_settle_lifetime_amount)
            self.logger.info(
                f"MembershipCreationService: {no_dues_schedule_message(membership_type.name)}; "
                f"none created for {member_doc.name}"
            )
            return

        from verenigingen.services.billing.dues_schedule_lifecycle_service import (
            get_dues_schedule_lifecycle_service,
        )

        # A Cancelled schedule a rejoin may reuse (#1741, #2134): the member's last one, and only if none is live
        reusable = get_dues_schedule_lifecycle_service().find_reusable_cancelled_schedule(member_doc.name)
        if reusable:
            self._reactivate_schedule_for_rejoin(
                reusable, member_doc, membership, membership_type, agreed_amount, from_application
            )
            return

        left_over = left_over_schedules(member_doc.name, membership.name) if from_application else []
        if left_over:  # the member left, but the schedule could not be cancelled then: continue it as above
            for extra in left_over[1:]:  # each one would be invoiced
                frappe.db.set_value("Membership Dues Schedule", extra.name, "status", "Cancelled")
            self._reactivate_schedule_for_rejoin(
                left_over[0].name, member_doc, membership, membership_type, agreed_amount
            )
            return

        existing_schedule = frappe.db.get_value(
            "Membership Dues Schedule", {"member": member_doc.name, "is_template": 0}, "name"
        )

        if existing_schedule:
            # Check if applicant selected a different template than what was auto-created
            template_name = self._resolve_dues_template(member_doc, membership_type)
            reviewed = from_application and agreed_amount is not None  # always written, whatever the template
            if reviewed and not template_name:
                template_name = membership_type.dues_schedule_template
            if template_name:
                current_ref = frappe.db.get_value(
                    "Membership Dues Schedule", existing_schedule, "template_reference"
                )
                if reviewed or current_ref != template_name:
                    schedule = frappe.get_doc("Membership Dues Schedule", existing_schedule)
                    rate = self._rate_for(
                        member_doc, membership_type, template_name, agreed_amount, from_application, schedule
                    )
                    self._update_schedule_from_template(existing_schedule, template_name, rate)
            self.logger.info(
                f"MembershipCreationService: Dues schedule {existing_schedule} "
                f"already exists for {member_doc.name}"
            )
            return

        # Create dues schedule
        from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule import (
            MembershipDuesSchedule,
        )

        # Get custom fee from various sources:
        # 1. CSV import custom fee (set by _set_csv_import_custom_fee)
        # 2. Application custom amount (set via dues_rate from custom_contribution_fee)
        csv_custom_fee = getattr(member_doc, "csv_import_custom_fee", None)
        csv_custom_fee_reason = getattr(member_doc, "csv_import_custom_fee_reason", None)

        # Fallback to dues_rate if no CSV custom fee (from application custom amount)
        custom_amount = csv_custom_fee
        custom_amount_reason = csv_custom_fee_reason
        if not custom_amount and getattr(member_doc, "dues_rate", None):
            custom_amount = member_doc.dues_rate
            custom_amount_reason = getattr(member_doc, "fee_override_reason", None)

        # Use applicant's selected template if valid, otherwise fall back to membership type default
        template_name = self._resolve_dues_template(member_doc, membership_type)
        # A new application settles the amount; Member.dues_rate can be left from an earlier membership (#4908)
        agreed_rate = None
        if from_application:
            agreed_rate = self._rate_for(
                member_doc,
                membership_type,
                template_name or membership_type.dues_schedule_template,
                agreed_amount,
                from_application,
                last=None,
            )

        try:
            schedule_name = MembershipDuesSchedule.create_from_template(
                member_doc.name,
                template_name=template_name,
                membership_type=membership_type.name,
                membership_name=membership.name,
                custom_amount=custom_amount,
                custom_amount_reason=custom_amount_reason,
                agreed_rate=agreed_rate,
            )
            self.logger.info(
                f"MembershipCreationService: Created dues schedule {schedule_name} for {member_doc.name}"
                + (f" with custom amount €{custom_amount}" if custom_amount else "")
            )
        except NON_RESUMABLE_DB_ERRORS:
            # 1213/1205: the transaction is already gone (or half-applied). This is
            # the worst of the three swallow points for a CSV-import caller -- the
            # msgprint-and-continue below would report the row as if it succeeded
            # (a warning, not a failure), on a transaction the server has discarded.
            raise
        except frappe.PermissionError:
            # Keep the type: the caller's PermissionError handler logs it and re-raises unchanged.
            raise
        except Exception as e:
            self.logger.error(f"MembershipCreationService: Failed to create dues schedule: {str(e)}")
            frappe.log_error(
                title=f"Dues Schedule Creation Failed: {member_doc.name}",
                message=frappe.get_traceback(),
            )
            # #2133 (maintainer ruling 2026-11-24): an approval without a dues schedule bills nobody, so
            # it FAILS. The caller's savepoint rolls the Member, Membership and application back; the
            # application stays Pending Review until the schedule can be created.
            frappe.throw(
                _(
                    "The approval was not completed because the dues schedule could not be created: {0}"
                ).format(str(e)[:200])
            )

    def _settle_lifetime_amount(self, member_doc, membership_type, agreed_amount):
        """Put what a Lifetime membership costs once on the Member; returns the changed fields (#4908).

        There is no schedule that has it. The Member can still have the amount per month or year of an earlier
        membership: nobody agreed on that for a Lifetime one, so it is cleared.
        """
        from verenigingen.services.member.approval.application_helpers import _OVERRIDE_FIELDS
        from verenigingen.services.member.approval.approval_amount import agreed_amount_fields

        rate = self._rate_for(
            member_doc,
            membership_type,
            self._resolve_dues_template(member_doc, membership_type)
            or membership_type.dues_schedule_template,
            agreed_amount,
            from_application=True,
            last=last_ended_schedule(member_doc.name),
        )
        if agreed_amount is not None:
            fields = {
                **agreed_amount_fields(member_doc, membership_type.name, agreed_amount),
                "dues_rate": agreed_amount,
            }
        elif self._has_agreed_amount(member_doc) and flt(member_doc.dues_rate) == flt(rate):
            return {}
        else:
            fields = dict.fromkeys(_OVERRIDE_FIELDS)
        member_doc.update(fields)
        return fields

    @staticmethod
    def _has_agreed_amount(member_doc):
        """Without a reason of somebody, Member.dues_rate is only the copy of an earlier schedule."""
        return member_doc.fee_override_reason not in (None, "", APPROVAL_REASON)

    def _lifetime_amount(self, member_doc, membership_type):
        """What the member pays once: the amount that was agreed (with a reason; also 0), else the standard."""
        if self._has_agreed_amount(member_doc):
            return flt(member_doc.dues_rate)
        template = self._resolve_dues_template(member_doc, membership_type)
        return template_terms(template or membership_type.dues_schedule_template)[1]

    def _first_invoice_amount(self, member_doc, membership_type):
        """The amount of the dues schedule, so that the first invoice can never differ from it (#5041).

        member_doc can still have the amount of the earlier membership, and the fee service reads an agreed 0
        as "no amount" (#4908).
        """
        if membership_type_has_no_dues_schedule(membership_type.name):
            return self._lifetime_amount(member_doc, membership_type)
        amount = frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": member_doc.name, "is_template": 0, "status": ["!=", "Cancelled"]},
            "dues_rate",
        )
        if amount is not None:
            return amount
        # The service, not member_doc.get_current_membership_fee(): that is a whitelisted
        # @standard_api endpoint, and calling it here ticks a second rate-limit bucket and
        # re-runs the MEDIUM gate inside an already-authorised approval (#2927).
        from verenigingen.services.member.financial.member_fee_calculation_service import (
            get_member_fee_calculation_service,
        )

        return get_member_fee_calculation_service().get_current_membership_fee(member_doc)["amount"]

    def _create_membership_invoice(self, member_doc, membership, membership_type, period_start=None):
        """
        Create membership invoice.

        Args:
            member_doc: Member document instance
            membership: Membership document
            membership_type: Membership Type document

        Returns:
            Document: Sales Invoice document or None if creation fails
        """
        from verenigingen.utils.application_payments import create_membership_invoice

        try:
            amount = self._first_invoice_amount(member_doc, membership_type)
            invoice = create_membership_invoice(
                member_doc, membership, membership_type, amount, period_start=period_start
            )
            self.logger.info(
                f"MembershipCreationService: Created invoice {invoice.name} for {member_doc.name}"
            )
            return invoice
        except Exception as e:
            import traceback as _tb

            _trace = _tb.format_exc()
            self.logger.error(f"MembershipCreationService: Failed to create invoice: {str(e)}\n{_trace}")
            # Persist to the Error Log so a swallowed invoice failure is never
            # invisible. Approval returns success even when invoice creation
            # fails (by design — membership activation must not be blocked), so
            # without a durable record a dropped invoice is silent. Monitoring
            # and the approval integration test both rely on this Error Log row.
            frappe.log_error(
                message=f"MembershipCreationService: Failed to create invoice for {member_doc.name}: {str(e)}\n\n{_trace}",
                title="Membership Invoice Creation Failed",
            )
            frappe.msgprint(
                _("Warning: Invoice creation failed: {0}").format(str(e)), alert=True, indicator="orange"
            )
            return None

    def _consolidate_member_updates(
        self, member_doc, membership, invoice, approval_fields, custom_dues_rate=None
    ):
        """
        Consolidate all member field updates after membership creation.

        Reloads member to get latest data, then sets all fields for single save.

        Args:
            member_doc: Member document instance
            membership: Membership document
            invoice: Sales Invoice document or None
            approval_fields: Dict of approval fields to set
            custom_dues_rate: Imported custom dues rate (CSV import), preserved on
                application_custom_fee for historical reference

        Returns:
            str: Dues schedule name or None
        """
        self.logger.info(
            f"MembershipCreationService: Reloading member {member_doc.name} for consolidated updates"
        )
        member_doc.reload()

        # Preserve the imported custom dues fee for historical reference. The
        # csv_import_custom_fee transient is consumed in-memory and then cleared
        # (see _set_csv_import_custom_fee), so without this the originating amount
        # would be lost. application_custom_fee is the durable home and also serves
        # as a Priority-4 fee source for dues-schedule repair. Guard against
        # clobbering an existing application fee (e.g. a web-application custom
        # contribution already recorded before this service ran).
        if custom_dues_rate and not member_doc.application_custom_fee:
            member_doc.application_custom_fee = custom_dues_rate

        # Set current membership plan
        member_doc.current_membership_plan = membership.name

        # Set current dues schedule
        dues_schedule = frappe.db.get_value(
            "Membership Dues Schedule", {"member": member_doc.name, "is_template": 0}, "name"
        )
        if dues_schedule:
            member_doc.current_dues_schedule = dues_schedule

        # Update membership duration fields
        from verenigingen.services.member.utils.membership_duration_service import (
            update_member_duration_fields,
        )

        update_member_duration_fields(member_doc)

        # Set invoice fields if invoice was created
        if invoice:
            member_doc.application_invoice = invoice.name
            member_doc.application_payment_status = "Pending"

        # Set approval fields if provided
        if approval_fields:
            for field, value in approval_fields.items():
                setattr(member_doc, field, value)

        return dues_schedule

    def _save_member_with_rollback(self, member_doc, membership, dues_schedule, invoice, approval_fields):
        """
        Save member with retry logic and rollback on failure.

        Uses save_with_rollback utility to cancel membership if member save fails.

        SECURITY PATTERN: member_system_update server context
        =====================================================
        This method saves inside ``server_context(MEMBER_SYSTEM_UPDATE)`` to bypass the fee override
        business rule validation. This is an APPROVED pattern for system-initiated workflows.
        The shortcut is a server-side context, never an attribute of the document: a request can
        put any attribute on a document it saves.

        Why This Is Appropriate:
        - Context: System-initiated approval workflow (not user-initiated change)
        - Permissions: Already validated when admin approved application
        - Bypass Type: Business rule only (fee override check), NOT permission validation
        - Compensation: Comprehensive SECURITY_AUDIT logging captures who/when/why/context
        - Rollback: save_with_rollback provides atomicity with membership cancellation

        Why secure_document_operation Is NOT Used:
        - secure_document_operation validates permissions (already done at API layer)
        - save_with_rollback provides rollback coordination (not in secure_document_operation)
        - Combining both would require architectural changes affecting all callers
        - Current pattern: Permission validation at API → Business logic uses rollback coordination

        See: docs/patterns/SYSTEM_UPDATE_PATTERN.md for guidelines

        Args:
            member_doc: Member document instance
            membership: Membership document to rollback if save fails
            dues_schedule: Dues schedule name
            invoice: Invoice document or None
            approval_fields: Approval fields dict
        """
        # The save below runs in the system-update context to bypass fee override validation during
        # the approval workflow. This is a business rule bypass, not a permission bypass.

        # SECURITY_AUDIT: Comprehensive logging compensates for business rule bypass
        if member_doc.dues_rate:
            self.logger.warning(
                f"SECURITY_AUDIT: Fee override validation bypassed via member_system_update "
                f"for member {member_doc.name}, dues_rate={member_doc.dues_rate}, "
                f"user={frappe.session.user}, context=MembershipCreationService.approval_workflow"
            )

        # Define field restoration callback for retry logic
        def restore_member_fields(doc):
            """Restore all member fields after reload during retry"""
            doc.current_membership_plan = membership.name
            if dues_schedule:
                doc.current_dues_schedule = dues_schedule

            # Re-apply duration fields after reload
            from verenigingen.services.member.utils.membership_duration_service import (
                update_member_duration_fields,
            )

            update_member_duration_fields(doc)

            if invoice:
                doc.application_invoice = invoice.name
                doc.application_payment_status = "Pending"

            # Restore approval fields
            if approval_fields:
                for field, value in approval_fields.items():
                    setattr(doc, field, value)

            # Security audit log
            if doc.dues_rate:
                self.logger.warning(
                    f"SECURITY_AUDIT: Fee override validation bypassed via member_system_update "
                    f"for member {doc.name}, dues_rate={doc.dues_rate}, "
                    f"user={frappe.session.user}, context=MembershipCreationService (retry)"
                )

        # Use retry utility with automatic rollback of membership if member save fails
        from verenigingen.utils.document_save_retry import save_with_rollback

        self.logger.info(
            f"MembershipCreationService: Saving member {member_doc.name} with rollback protection"
        )
        with server_context(MEMBER_SYSTEM_UPDATE, subject=member_doc.name):
            save_with_rollback(
                member_doc,
                rollback_docs=[membership],  # Cancel membership if member save fails
                max_retries=1,
                field_restore_callback=restore_member_fields,
            )


def get_membership_creation_service() -> MembershipCreationService:
    """Get instance of MembershipCreationService."""
    return MembershipCreationService()
