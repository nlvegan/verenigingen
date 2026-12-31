# ===== File: verenigingen/api/termination_api.py =====
import frappe

# Import security framework
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def get_termination_preview(member_name: str):
    """
    Public API to get termination impact preview
    """
    from verenigingen.utils.termination_utils import validate_termination_readiness

    return validate_termination_readiness(member_name)


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def execute_safe_termination(
    member_name: str, termination_type, termination_date=None, request_name: str = None
):
    """
    Execute termination using safe integration methods
    """
    try:
        # Validate mandatory fields
        if not member_name or not member_name.strip():
            return {"success": False, "error": "Member name is required"}

        if not termination_type or not termination_type.strip():
            return {"success": False, "error": "Termination type is required"}

        # Validate member exists
        if not frappe.db.exists("Member", member_name):
            return {"success": False, "error": f"Member {member_name} does not exist"}

        # Check permissions first
        from verenigingen.permissions import can_terminate_member

        if not can_terminate_member(member_name):
            return {"success": False, "error": "You don't have permission to terminate this member"}

        from verenigingen.services.termination.refund_task import create_refund_tasks_safe, task_action
        from verenigingen.services.termination.termination_integration import (
            MEMBER_TERMINATED_REASON,
            report_unwithdrawn_access,
            termination_user_protection,
        )
        from verenigingen.utils.termination_integration import (
            cancel_membership_safe,
            cancel_outstanding_invoices_safe,
            cancel_sepa_mandate_safe,
            deactivate_user_account_safe,
            end_board_positions_safe,
            suspend_team_memberships_safe,
            update_customer_safe,
            update_member_status_safe,
        )

        if not termination_date:
            termination_date = frappe.utils.today()

        results = {"success": True, "actions_taken": [], "errors": []}

        # Take the member's row lock BEFORE the first step, for the reason spelled out in
        # TerminationExecutionService.execute_system_updates -- this is the second
        # implementation of that termination and it takes the same two kinds of lock.
        #
        # Here the inversion was unconditional rather than data-dependent: this path has
        # no DisableChapterMemberships equivalent at all, so nothing locks a Member row
        # before step 3 ends board positions (Volunteer), and step 6's member.save() was
        # always the first Member lock. Measured in tests/unit/test_history_lock_order.py.
        # #459.
        #
        # frappe.db.exists above guarantees the row is there, so this really locks
        # something; get_value on a missing name would emit WHERE name='' and silently
        # lock nothing.
        frappe.db.get_value("Member", member_name, "name", for_update=True)

        # Continue processing termination
        member = frappe.get_doc("Member", member_name)

        # 1. Cancel active memberships
        active_memberships = frappe.get_all(
            "Membership",
            filters={"member": member_name, "status": ["in", ["Active", "Pending"]], "docstatus": 1},
            fields=["name"],
        )

        for membership in active_memberships:
            if cancel_membership_safe(
                membership.name, termination_date, f"Member terminated - Request: {request_name or 'Direct'}"
            ):
                results["actions_taken"].append(f"Cancelled membership {membership.name}")
            else:
                results["errors"].append(f"Failed to cancel membership {membership.name}")

        # 1b. Cancel the dues schedules that did not go with a membership (#4864)
        from verenigingen.services.termination.termination_integration import (
            cancel_member_dues_schedules_safe,
        )

        cancelled, failed = cancel_member_dues_schedules_safe(member_name)
        results["actions_taken"].extend(f"Cancelled dues schedule {name}" for name in cancelled)
        results["errors"].extend(f"Failed to cancel dues schedule {name}" for name in failed)

        # 2. Cancel SEPA mandates
        active_mandates = frappe.get_all(
            "SEPA Mandate",
            filters={"member": member_name, "status": "Active", "is_active": 1},
            fields=["name", "mandate_id"],
        )

        for mandate in active_mandates:
            if cancel_sepa_mandate_safe(
                mandate.name, f"Member terminated - Request: {request_name or 'Direct'}", termination_date
            ):
                results["actions_taken"].append(f"Cancelled SEPA mandate {mandate.mandate_id}")
            else:
                results["errors"].append(f"Failed to cancel SEPA mandate {mandate.mandate_id}")

        # 2b. Cancel the member's open dues invoices (#4648): the default, as on the request. The one
        # request-less call has no flag to read and cancels; a request that opted out is honoured.
        if _cancels_open_invoices(request_name):
            invoice_results = cancel_outstanding_invoices_safe(
                member.customer,
                f"Member terminated - Request: {request_name or 'Direct'}",
                member_name=member_name,
            )
            if invoice_results.get("invoices_cancelled"):
                results["actions_taken"].append(
                    f"Cancelled {invoice_results['invoices_cancelled']} open dues invoice(s)"
                )
            for left in invoice_results.get("left_alone", []):
                # an action, not an error: leaving an invoice alone is the safe outcome
                results["actions_taken"].append(f"Left invoice {left['invoice']} untouched: {left['reason']}")
            results["errors"].extend(invoice_results.get("errors", []))

        # 2c. Dues that the bank may still collect: a task for staff, whatever the request says
        refund_tasks = create_refund_tasks_safe(member_name)
        results["actions_taken"].extend(task_action(row) for row in refund_tasks["created"])
        results["errors"].extend(refund_tasks["errors"])

        # #3219: classify the member's User once; steps 3-6 read it (see TerminationExecutor).
        with termination_user_protection(member_name):
            # 3. End board positions
            board_failures = []
            positions_ended = end_board_positions_safe(
                member_name,
                termination_date,
                f"Member terminated - Request: {request_name or 'Direct'}",
                failures=board_failures,
            )
            if positions_ended > 0:
                results["actions_taken"].append(f"Ended {positions_ended} board position(s)")
            results["errors"].extend(board_failures)

            # 4. Suspend team memberships
            unwithdrawn_access = []
            teams_suspended = suspend_team_memberships_safe(
                member_name,
                termination_date,
                f"{MEMBER_TERMINATED_REASON} Request: {request_name or 'Direct'}",
                failures=results["errors"],
                unwithdrawn=unwithdrawn_access,
            )
            if teams_suspended > 0:
                results["actions_taken"].append(f"Suspended {teams_suspended} team membership(s)")

            # 5. Deactivate user account
            termination_reason = f"Membership terminated - Type: {termination_type}"
            if request_name:
                termination_reason += f" - Request: {request_name}"

            user_failures = []
            if deactivate_user_account_safe(
                member_name,
                termination_type,
                termination_reason,
                failures=user_failures,
                unwithdrawn=unwithdrawn_access,
            ):
                results["actions_taken"].append("Deactivated user account")
            else:
                results["errors"].extend(user_failures or ["Failed to deactivate user account"])

            # 6. Update member status
            if update_member_status_safe(member_name, termination_type, termination_date, request_name):
                results["actions_taken"].append("Updated member status")
            else:
                results["errors"].append("Failed to update member status")

        # 7. Update customer if exists
        if member.customer:
            termination_note = f"Member terminated on {termination_date} - Type: {termination_type}"
            if request_name:
                termination_note += f" - Request: {request_name}"

            disciplinary_types = ["Policy Violation", "Disciplinary Action", "Expulsion"]
            disable_customer = termination_type in disciplinary_types

            if update_customer_safe(member.customer, termination_note, disable_customer):
                results["actions_taken"].append("Updated customer record")
            else:
                results["errors"].append("Failed to update customer record")

        # The teams are handled before the account is disabled: judge the rights that stayed on the final state
        report_unwithdrawn_access(unwithdrawn_access, member_name)

        # Final assessment
        if results["errors"]:
            results["success"] = False
            results["message"] = f"Termination completed with {len(results['errors'])} errors"
        else:
            results["message"] = "Termination completed successfully"

        return results

    # #475. This endpoint has no savepoint of its own, so on a 1205 the steps that already ran
    # are still live and Frappe would commit them at request end while the caller was handed an
    # HTTP 200 saying "please try again". That is what the rollback is for -- NOT for the
    # log_error below it, which lands either way: tabError Log is MyISAM and therefore
    # non-transactional (measured on test_site_1 and veg11). Then re-raise so the class
    # survives; `@critical_api` logs and re-raises rather than converting, so this really does
    # reach Frappe as an error.
    except NON_RESUMABLE_DB_ERRORS:
        frappe.db.rollback()
        frappe.log_error(
            f"Non-resumable DB error during termination of member {member_name}",
            "Member Termination Error",
        )
        raise

    except frappe.PermissionError as e:
        return {
            "success": False,
            "error": f"Permission denied: {str(e)}",
            "message": "Insufficient permissions for termination",
        }

    except frappe.ValidationError as e:
        return {
            "success": False,
            "error": f"Validation error: {str(e)}",
            "message": "Termination validation failed",
        }

    except Exception as e:
        # Log unexpected errors for debugging
        frappe.log_error(
            f"Unexpected error during termination of member {member_name}: {str(e)}",
            "Member Termination Error",
        )
        return {
            "success": False,
            "error": "An unexpected error occurred during termination. Please try again or contact support.",
            "message": "Termination failed with critical error",
        }


def _cancels_open_invoices(request_name):
    """Whether this termination cancels open dues invoices: the request's own flag, else the default (yes)."""
    if request_name:
        flag = frappe.db.get_value(
            "Membership Termination Request", request_name, "cancel_outstanding_invoices"
        )
        if flag is not None:
            return bool(flag)
    return True
