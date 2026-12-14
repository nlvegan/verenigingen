import frappe

from verenigingen.utils.constants import Roles
from verenigingen.utils.secure_operations import is_duplicate_key_error, secure_document_operation
from verenigingen.utils.security.api_security_framework import OperationType, critical_api


def create_workflow_state_masters():
    """Create workflow state masters if they don't exist"""

    print("   🏗️ Creating workflow state masters...")

    # Only create custom states - standard ones should exist
    custom_states = ["Executed"]

    created_count = 0

    for state in custom_states:
        if not frappe.db.exists("Workflow State", state):
            try:
                state_doc = frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state})
                # WHY system_operation (#3544): the admin setup endpoint is ADMIN-tier (a Treasurer passes it)
                # and creates only the fixed state above; the creation user may no longer hold System Manager
                # to escalate to. Only this insert skips the DocPerm check.
                result = secure_document_operation(
                    operation="insert",
                    doc=state_doc,
                    justification=f"Create workflow state {state} for business process automation - workflow setup",
                    system_operation=True,
                )

                if not result.success:
                    error_msg = "; ".join(result.errors) if result.errors else "Unknown error"
                    # secure_document_operation() swallows the DuplicateEntryError
                    # a concurrent creator's race raises here and reports
                    # success=False instead of re-raising -- the `except
                    # frappe.exceptions.DuplicateEntryError` this used to have
                    # was written for exactly that race and could never be
                    # reached (#1336). Recover the same way it did.
                    if is_duplicate_key_error(error_msg):
                        print(f"      ✓ State already exists: {state}")
                        continue
                    frappe.log_error(
                        title="Workflow State Creation Failed",
                        message=f"Failed to create workflow state {state}: {error_msg}",
                    )
                    continue  # Continue with other states
                created_count += 1
                print(f"      ✓ Created workflow state: {state}")
            except Exception as e:
                print(f"      ⚠️ Could not create state {state}: {str(e)}")
        else:
            print(f"      ✓ State already exists: {state}")

    return created_count


def create_workflow_action_masters():
    """Create workflow action masters if they don't exist"""

    print("   ⚡ Creating workflow action masters...")

    # Only create custom actions - standard ones should exist
    custom_actions = ["Execute"]

    created_count = 0

    for action in custom_actions:
        if not frappe.db.exists("Workflow Action Master", action):
            try:
                action_doc = frappe.get_doc(
                    {"doctype": "Workflow Action Master", "workflow_action_name": action}
                )
                # WHY system_operation (#3544): same as the state masters above. The admin setup endpoint
                # (critical tier, a Treasurer passes it) creates only the fixed action above, and the creation
                # user may no longer hold System Manager to escalate to. (The old required_permissions named
                # "Workflow Action", not this doctype.)
                result = secure_document_operation(
                    operation="insert",
                    doc=action_doc,
                    justification=f"Create workflow action {action} for business process automation - workflow setup",
                    system_operation=True,
                )

                if not result.success:
                    error_msg = "; ".join(result.errors) if result.errors else "Unknown error"
                    # secure_document_operation() swallows the DuplicateEntryError
                    # a concurrent creator's race raises here and reports
                    # success=False instead of re-raising -- the `except
                    # frappe.exceptions.DuplicateEntryError` this used to have
                    # was written for exactly that race and could never be
                    # reached (#1336). Recover the same way it did.
                    if is_duplicate_key_error(error_msg):
                        print(f"      ✓ Action already exists: {action}")
                        continue
                    frappe.log_error(
                        title="Workflow Action Creation Failed",
                        message=f"Failed to create workflow action {action}: {error_msg}",
                    )
                    continue  # Continue with other actions
                created_count += 1
                print(f"      ✓ Created workflow action: {action}")
            except Exception as e:
                print(f"      ⚠️ Could not create action {action}: {str(e)}")
        else:
            print(f"      ✓ Action already exists: {action}")

    return created_count


def validate_prerequisites():
    """Validate prerequisites for workflow creation"""

    print("   🔍 Validating prerequisites...")

    issues = []

    # Check target doctypes - only require termination request, appeals is optional
    required_doctypes = ["Membership Termination Request"]

    for doctype in required_doctypes:
        if not frappe.db.exists("DocType", doctype):
            issues.append(f"Missing DocType: {doctype}")

    # Check required roles exist - use correct role names
    required_roles = list(Roles.ADMIN_PAIR)
    for role in required_roles:
        if not frappe.db.exists("Role", role):
            issues.append(f"Missing Role: {role}")

    if issues:
        print("   ❌ Prerequisites validation failed:")
        for issue in issues:
            print(f"      - {issue}")
        return False

    print("   ✅ All prerequisites validated")
    return True


def setup_workflows_corrected():
    """Main function to setup workflows with corrected role assignments"""

    print("🔄 Setting up workflows with corrected single-role assignments...")

    # Step 1: Validate prerequisites
    if not validate_prerequisites():
        return False

    # Step 2: Create workflow masters if needed
    try:
        states_created = create_workflow_state_masters()
        actions_created = create_workflow_action_masters()

        if states_created > 0 or actions_created > 0:
            frappe.db.commit()
            print(f"   ✅ Created {states_created} states and {actions_created} actions")
    except Exception as e:
        print(f"   ⚠️ Warning creating masters: {str(e)}")

    # Step 3: No Membership Termination Workflow is built (#1640). The service
    # layer is the source of truth for termination status; an active workflow on
    # `status` would refuse the services' direct status writes.

    # Step 4: Commit all changes. No workflow is built here any more (#1611 removed the
    # appeals one), so success means prerequisites passed and the commit worked.
    try:
        frappe.db.commit()
        print("   ✅ Workflow setup committed")
        return True
    except Exception as e:
        print(f"   ❌ Commit failed: {str(e)}")
        frappe.db.rollback()
        return False


# API endpoint
@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def setup_production_workflows_corrected():
    """API endpoint for corrected workflow setup"""
    return setup_workflows_corrected()


# Main execution
if __name__ == "__main__":
    setup_workflows_corrected()
