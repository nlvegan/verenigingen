# Copyright (c) 2025, Frappe Technologies and contributors
# For license information, please see license.txt

"""
MembershipImportService - Service for creating membership records during CSV import.

Extracts membership creation logic from MijnRood CSV Import DocType
into a dedicated service with proper concurrency handling.
"""

import time
from typing import Any, Dict, Optional

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, fmt_money

from verenigingen.services.billing.agreed_dues import AgreedDuesUnclear, period_label, template_terms
from verenigingen.services.billing.eligibility_checker import EligibilityChecker
from verenigingen.services.customer_handling_service import CustomerHandlingService
from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.services.member.approval.approval_amount import plan_template
from verenigingen.utils.csv.data_transformers import (
    determine_membership_type_for_csv_import,
    get_dues_schedule_template_from_payment_period,
    map_payment_period_to_billing_frequency,
)
from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    release_savepoint_if_present,
    rollback_to_savepoint,
    safe_savepoint_name,
)


def live_schedules(member_name):
    """The member's dues schedules that are not ended, an active one first."""
    rows = frappe.get_all(
        "Membership Dues Schedule",
        filters={"member": member_name, "is_template": 0, "status": ["!=", "Cancelled"]},
        fields=["name", "status", "membership_type", "dues_rate", "billing_frequency", "test_mode"],
        order_by="creation desc",
    )
    return sorted(rows, key=lambda row: row.status != "Active")


def why_not_invoiced(member_name: str) -> Optional[str]:
    """Why the invoice run would never invoice this active member; None if it does, or if nothing is due (#4934)."""
    membership_type = frappe.db.get_value(
        "Membership", {"member": member_name, "docstatus": 1, "status": "Active"}, "membership_type"
    )
    if not membership_type:
        return _("the member has no active membership")
    schedules = live_schedules(member_name)
    if not schedules:
        if frappe.db.get_value("Membership Type", membership_type, "billing_period") == "Lifetime":
            return None
        return _("the member has no active dues schedule, so would never be invoiced")
    schedule = schedules[0]
    result = EligibilityChecker(frappe.get_doc("Membership Dues Schedule", schedule.name)).check_eligibility(
        skip_concurrency_check=True
    )
    # The check accepts a schedule in test mode, but the invoice run leaves it out
    if not schedule.test_mode and (result.can_generate or result.category == "duplicate"):
        return None
    return _("dues schedule {0} (status {1}, type {2}) makes no invoices: {3}").format(
        schedule.name,
        _(schedule.status),
        schedule.membership_type,
        _("it is in test mode") if schedule.test_mode else result.reason,
    )


def billed_otherwise(member_name, row_data) -> Optional[str]:
    """How the member's dues schedule differs from the amount and frequency of the row; None if it does not."""
    schedules = live_schedules(member_name)
    if not schedules:  # none yet, or a Lifetime membership
        return None
    schedule = schedules[0]
    no_amount = row_data.get("dues_rate") in (None, "")  # then only the frequency can differ
    amount = flt(schedule.dues_rate if no_amount else row_data["dues_rate"])
    frequency = map_payment_period_to_billing_frequency(row_data.get("payment_period"), unknown=None)
    if flt(amount, 2) == flt(schedule.dues_rate, 2) and frequency in (None, schedule.billing_frequency):
        return None
    return _("the import says {0} ({1}), but the member would be billed {2} ({3})").format(
        _("no amount") if no_amount else fmt_money(amount),
        _(frequency) if frequency else _("frequency not known"),
        fmt_money(schedule.dues_rate),
        _(schedule.billing_frequency),
    )


class MembershipImportService(StatelessService):
    """Service for creating Membership records during CSV import.

    Handles membership creation with proper concurrency control via
    advisory locks to prevent duplicate memberships when multiple
    imports run concurrently.
    """

    def __init__(self):
        """Initialize the MembershipImportService."""
        super().__init__(service_name="MembershipImportService")

    def create_membership_from_csv(
        self,
        member_doc: Document,
        row_data: Dict[str, Any],
    ) -> Optional[str]:
        """Create Membership record for imported member.

        Uses advisory locking to prevent duplicate memberships when
        multiple imports run concurrently for the same member.

        Args:
            member_doc: Member document to create membership for
            row_data: Dictionary containing CSV row data with fields:
                - member_since: Historic start date
                - dues_rate: Custom dues rate (optional)
                - payment_period: Payment frequency

        Returns:
            Membership name if created, None if the approval pipeline produced no Membership

        Raises:
            Whatever the approval pipeline raised (#2133: e.g. the dues schedule cannot be
            created). Everything this call wrote is rolled back to a savepoint first, so a
            refused row leaves no Membership behind; callers must record the row as failed.
        """
        lock_name = f"membership_create_{member_doc.name}"
        lock_acquired = False
        savepoint = safe_savepoint_name("csv_membership", member_doc.name)
        frappe.db.savepoint(savepoint)

        try:
            # Acquire advisory lock
            lock_result = frappe.db.sql("SELECT GET_LOCK(%s, 5) as acquired", lock_name, as_dict=True)
            lock_acquired = lock_result and lock_result[0].acquired == 1

            if not lock_acquired:
                self.logger.warning(f"Could not acquire lock for membership creation for {member_doc.name}")
                # Wait and check if another process created it
                time.sleep(1)
                existing = self._get_existing_active_membership(member_doc.name)
                if existing:
                    self.logger.info(
                        f"Membership {existing} was created by concurrent process for {member_doc.name}"
                    )
                    release_savepoint_if_present(savepoint)
                    return existing

            # Double-check under lock for existing membership
            existing_membership = self._get_existing_active_membership(member_doc.name)
            if existing_membership:
                self.logger.info(
                    f"Member {member_doc.name} already has active membership "
                    f"{existing_membership}, skipping creation"
                )
                release_savepoint_if_present(savepoint)
                return existing_membership

            # Create membership using unified path
            self.logger.info(f"[CSV IMPORT] Creating membership for {member_doc.name}")
            membership_name = self._create_membership_unified_path(member_doc, row_data)

            if membership_name:
                # Update member's current membership reference
                member_doc.reload()
                member_doc.current_membership_plan = membership_name
                # Reloaded just above: no fee field differs from the stored row, so the fee
                # permission check has nothing to judge here and no server context is needed.
                member_doc.save()

            release_savepoint_if_present(savepoint)
            return membership_name

        except NON_RESUMABLE_DB_ERRORS:
            # 1213/1205: the transaction is already gone (or half-applied). Swallowing
            # this into a `return None` -- the caller then raises its own
            # ValidationError, which every guard keyed on the original error's TYPE
            # (including #700's row-loop guard) cannot see through. Let it propagate.
            raise
        except Exception as e:
            frappe.log_error(
                title="CSV Import - Membership Creation Failed",
                message=f"ERROR in create_membership_from_csv for {member_doc.name}: {str(e)}\n"
                f"{frappe.get_traceback()}",
            )
            # #2133: roll back what the pipeline wrote (the Membership is submitted before the
            # dues schedule step runs) and re-raise, so no caller can mistake a refused row for
            # "nothing to do". Procurios and MijnRood already handle a raised error per row.
            rollback_to_savepoint(savepoint)
            raise

        finally:
            if lock_acquired:
                try:
                    frappe.db.sql("SELECT RELEASE_LOCK(%s)", lock_name)
                except Exception:
                    pass

    def _get_existing_active_membership(self, member_name: str) -> Optional[str]:
        """Check if member already has an active membership."""
        return frappe.db.get_value(
            "Membership",
            {"member": member_name, "docstatus": 1, "status": "Active"},
            "name",
        )

    def _create_membership_unified_path(
        self,
        member_doc: Document,
        row_data: Dict[str, Any],
    ) -> Optional[str]:
        """Create membership using unified normal approval workflow."""
        # Determine membership type
        membership_type = self.determine_membership_type(row_data)

        if not membership_type:
            frappe.throw(f"Could not determine membership type for member: {row_data.get('member_id')}")

        # Set member fields for unified path
        member_doc.selected_membership_type = membership_type

        # Resolve dues schedule template from CSV payment period (Betaalperiode)
        # This uses csv_monthly/quarterly/annual_dues_schedule from Verenigingen Settings
        if row_data.get("payment_period"):
            try:
                template_name = get_dues_schedule_template_from_payment_period(row_data)
                member_doc.application_dues_schedule = template_name
                self.logger.info(
                    f"[CSV IMPORT] Using template '{template_name}' for payment period "
                    f"'{row_data['payment_period']}' for {member_doc.name}"
                )
            except Exception as e:
                self.logger.warning(
                    f"[CSV IMPORT] Could not resolve template for payment period "
                    f"'{row_data.get('payment_period')}': {e}. "
                    f"Falling back to membership type default template."
                )

        self._refuse_amount_of_another_period(member_doc, membership_type, row_data)
        had_schedule = bool(live_schedules(member_doc.name))
        amount_on_member = flt(getattr(member_doc, "dues_rate", None))

        # Use normal approval workflow with CSV-specific parameters
        membership_doc = member_doc.create_membership_on_approval(
            start_date=row_data.get("member_since"),
            create_invoice=False,  # No backfill invoices for historic imports
            custom_dues_rate=row_data.get("dues_rate"),
            custom_rate_reason="Imported from CSV with custom rate",
            is_csv_import=True,  # Flag for proper renewal_date calculation
        )

        if membership_doc:
            if not member_doc.customer:
                # A member without an e-mail address has none, and an invoice needs one (#4934).
                customer = CustomerHandlingService().create_customer_for_member(
                    member_doc, suppress_messages=True
                )
                member_doc.db_set("customer", customer, update_modified=False)
            self._refuse_membership_that_is_billed_otherwise(
                member_doc.name, membership_type, row_data, had_schedule, amount_on_member
            )
            self.logger.info(f"Created membership {membership_doc.name} for member {member_doc.name}")
            return membership_doc.name

        return None

    def _refuse_amount_of_another_period(self, member_doc, membership_type, row_data):
        """The amount of the row belongs to its payment period; the type can be billed on another one (#4908)."""
        frequency = map_payment_period_to_billing_frequency(row_data.get("payment_period"), unknown=None)
        if not (flt(row_data.get("dues_rate")) and frequency):
            return
        template = plan_template(membership_type, member_doc.application_dues_schedule)
        if not template:
            return  # the approval pipeline refuses this type itself
        period, standard_rate = template_terms(template)
        if period[0] == frequency:
            return
        frappe.throw(
            _(
                "{0} pays {1} ({2}), but {3} is billed {4} with standard amount {5}. No membership was made. "
                "Set a dues schedule template of {3} for this payment period in Verenigingen Settings, or make "
                "the membership and its dues schedule by hand."
            ).format(
                member_doc.full_name or member_doc.name,
                fmt_money(row_data["dues_rate"]),
                _(frequency),
                membership_type,
                period_label(period),
                fmt_money(standard_rate),
            ),
            AgreedDuesUnclear,
        )

    def _refuse_membership_that_is_billed_otherwise(
        self, member_name, membership_type, row_data, had_schedule, amount_on_member
    ):
        """The member must be invoiced, with the amount and frequency of the row; the caller rolls back (#4934).

        A membership can have expired while its schedule is still live. The approval pipeline then keeps that
        schedule, whatever its type, status and amount are.
        """
        not_invoiced = why_not_invoiced(member_name)
        problem = not_invoiced or billed_otherwise(member_name, row_data)
        if not problem:
            return
        if had_schedule:
            advice = _(
                "The member already has dues schedule {0}. Make the membership by hand and then correct that "
                "schedule: for type {1}, Active, the agreed amount and frequency"
            ).format(live_schedules(member_name)[0].name, membership_type)
        elif amount_on_member and not not_invoiced:
            advice = _(
                "The amount in the member record (Dues Rate) goes before the import. Import that amount if it is "
                "right; if not, make the membership by hand and correct its dues schedule"
            )
        else:
            advice = _("Correct this and import again, or make the membership and its dues schedule by hand")
        frappe.throw(_("{0}. No membership was made. {1}.").format(problem, advice))

    def determine_membership_type(self, row_data: Dict[str, Any]) -> str:
        """Determine membership type from CSV row data.

        Maps CSV membership type values (like 'aspirant', 'lid') to
        actual Membership Type document names.

        Args:
            row_data: Dictionary containing CSV row data

        Returns:
            Membership Type document name (e.g., 'Regular', 'Aspirant')
        """
        return determine_membership_type_for_csv_import(row_data)

    def get_dues_schedule_template(self, row_data: Dict[str, Any]) -> str:
        """Get dues schedule template based on payment period.

        Args:
            row_data: Dictionary containing payment_period field

        Returns:
            Dues Schedule Template name
        """
        return get_dues_schedule_template_from_payment_period(row_data)


# Module-level singleton accessor
_service_instance: Optional[MembershipImportService] = None


def get_membership_import_service() -> MembershipImportService:
    """Get singleton instance of MembershipImportService."""
    global _service_instance
    if _service_instance is None:
        _service_instance = MembershipImportService()
    return _service_instance
