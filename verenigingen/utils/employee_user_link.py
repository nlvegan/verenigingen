"""
Employee User Linking Utilities

Handles creation and linking of User accounts for Employees created from Volunteers
"""

import frappe

from verenigingen.utils.security.api_security_framework import OperationType, critical_api


def safe_log_error(message, title=None):
    """Helper to log errors; the message is kept in full (#1138), the title is never empty."""
    # frappe.log_error(title=None, message=<truthy>) raises TypeError inside
    # frappe's own swap-detection heuristic (`"\n" in title`) -- title must
    # never be None/empty here (#1121 follow-up). Fall back to the message's
    # own first line so the fallback itself can never look like a multi-line
    # traceback and re-trigger that same heuristic.
    safe_title = title or message.split("\n")[0][:140]
    frappe.log_error(title=safe_title, message=message)


def _link_volunteer_to_user(volunteer_doc, user_id):
    """Write Volunteer.user for the User the employee flows made or found (#2791).

    Fills a blank only: a Volunteer that already has a (different) account keeps it, as in
    ``volunteer_user_sync`` and ``account_creation_manager``. db.set_value, like
    ``_link_volunteer_to_employee`` (no save: #2752's guard).
    """
    if not user_id or volunteer_doc.user:
        return user_id
    # Volunteer.user is not unique and the portal readers take ONE row by user, so a second
    # link would shadow the User's real owner.
    if frappe.db.exists("Volunteer", {"user": user_id, "name": ["!=", volunteer_doc.name]}):
        return user_id
    frappe.db.set_value("Volunteer", volunteer_doc.name, "user", user_id, update_modified=False)
    volunteer_doc.user = user_id
    return user_id


def create_user_for_volunteer(volunteer_doc):
    """Create a User account for a volunteer if it doesn't exist - SECURE VERSION"""
    try:
        # Check if user already exists with this email
        if not volunteer_doc.email:
            frappe.logger().info(f"Volunteer {volunteer_doc.name} has no email, skipping user creation")
            return None

        existing_user = frappe.db.get_value("User", {"email": volunteer_doc.email}, "name")
        if existing_user:
            frappe.logger().info(f"User already exists for email {volunteer_doc.email}")
            return _link_volunteer_to_user(volunteer_doc, existing_user)

        # Validate current user has permission to create users
        if not frappe.has_permission("User", "create"):
            # Use AccountCreationManager for secure user creation instead.
            # The link below is dead today: this branch runs only when the caller lacks
            # User-create permission, and the Account Creation Request's own permission gate
            # then refuses the insert (returns None, nothing queued), so
            # _link_volunteer_to_user never gets a user here (#3342 tracks the queued path).
            frappe.logger().info(
                f"Using AccountCreationManager for secure user creation: {volunteer_doc.email}"
            )
            return _link_volunteer_to_user(
                volunteer_doc, _create_user_via_account_creation_manager(volunteer_doc)
            )

        # Create new user with proper permission validation
        user = frappe.new_doc("User")
        user.email = volunteer_doc.email
        user.first_name = (
            volunteer_doc.volunteer_name.split()[0]
            if volunteer_doc.volunteer_name
            else "Verenigingen Volunteer"
        )
        user.last_name = (
            " ".join(volunteer_doc.volunteer_name.split()[1:])
            if len(volunteer_doc.volunteer_name.split()) > 1
            else ""
        )
        user.send_welcome_email = 0  # Don't send welcome email yet
        user.enabled = 1

        # Add appropriate roles (check if roles exist and can be assigned)
        available_roles = [r.name for r in frappe.get_all("Role", fields=["name"])]

        if "Employee" in available_roles:
            try:
                user.append("roles", {"role": "Employee"})
                frappe.logger().info(f"Added Employee role for user {volunteer_doc.email}")
            except Exception as e:
                frappe.logger().warning(f"Could not add Employee role: {str(e)}")

        if "Verenigingen Volunteer" in available_roles:
            try:
                user.append("roles", {"role": "Verenigingen Volunteer"})
                frappe.logger().info(f"Added Verenigingen Volunteer role for user {volunteer_doc.email}")
            except Exception as e:
                frappe.logger().warning(f"Could not add Verenigingen Volunteer role: {str(e)}")

        # "System User" is a user_type, not a Role. Setting user_type ensures
        # the account is a full desk user without appending a nonexistent role
        # (appending {"role": "System User"} aborts the insert on Frappe v15+).
        user.user_type = "System User"

        # Insert with proper permission enforcement (no bypass flag)
        user.insert()
        frappe.logger().info(f"Created user {user.name} for volunteer {volunteer_doc.name}")

        return _link_volunteer_to_user(volunteer_doc, user.name)

    except Exception as e:
        safe_log_error(f"Error creating user for volunteer {volunteer_doc.name}: {str(e)}")
        return None


def update_employee_with_user(employee_name, user_id):
    """Update employee record with user_id - SECURE VERSION"""
    try:
        # Validate current user has permission to modify employees
        if not frappe.has_permission("Employee", "write"):
            frappe.logger().warning(f"Insufficient permissions to update employee {employee_name}")
            return False

        employee = frappe.get_doc("Employee", employee_name)
        employee.user_id = user_id

        # Save with proper permission enforcement (no bypass flag)
        employee.save()
        frappe.logger().info(f"Updated employee {employee_name} with user_id {user_id}")
        return True

    except frappe.PermissionError as e:
        safe_log_error(f"Permission denied updating employee {employee_name}: {str(e)}")
        return False
    except Exception as e:
        safe_log_error(f"Error updating employee {employee_name} with user_id: {str(e)}")
        return False


def find_reusable_employee_of_user(user):
    """The Employee of ``user`` that automatic flows may reuse, if any (#2802, #2850).

    Only an Active Employee is reusable: a Left, Inactive or Suspended one is not someone who
    can file expenses, and re-linking it is a rehire, which is an explicit staff action. The
    caller falls through to its own create path instead. This is the ONE rule every
    "reuse the user's Employee" lookup shares.
    """
    if not user:
        return None
    return frappe.db.get_value("Employee", {"user_id": user, "status": "Active"}, "name")


def find_employee_of_user_for_account_request(user):
    """The Employee an Account Creation Request reuses for ``user``, whatever its status (#2972).

    Maintainer ruling 2026-12-02: the request never creates a second Employee for a user who
    has one, even a Left, Inactive or Suspended one (the caller reactivates it). This is the
    ACR path only; ``find_reusable_employee_of_user`` stays Active-only for the Staff action
    and the #2802 self-link. With several rows an Active one wins, otherwise the most recently
    modified (name as the tie-break), so the choice is deterministic.
    """
    if not user:
        return None
    rows = frappe.get_all(
        "Employee",
        filters={"user_id": user},
        fields=["name", "status"],
        order_by="modified desc, name desc",
    )
    for row in rows:
        if row.status == "Active":
            return row.name
    return rows[0].name if rows else None


def _find_employee_of_members_user(volunteer_doc):
    """The reusable Employee whose user_id is the volunteer's member's user, if any."""
    member_user = (
        frappe.db.get_value("Member", volunteer_doc.member, "user") if volunteer_doc.member else None
    )
    return find_reusable_employee_of_user(member_user)


def _find_own_employee_of_session_user(volunteer_doc):
    """The caller's OWN reusable Employee: member's user is the session user (#2802).

    "Own" needs BOTH Employee.user_id == Member.user AND Member.user == session user, so a
    non-staff caller can never link someone else's Employee. Returns None for a volunteer
    that already has a live employee_id (that path is unchanged and stays behind the guard).
    """
    if volunteer_doc.employee_id and frappe.db.exists("Employee", volunteer_doc.employee_id):
        return None
    member_user = (
        frappe.db.get_value("Member", volunteer_doc.member, "user") if volunteer_doc.member else None
    )
    if not member_user or member_user != frappe.session.user:
        return None
    return _find_employee_of_members_user(volunteer_doc)


def _link_volunteer_to_employee(volunteer_doc, employee_id):
    """Write Volunteer.employee_id the way the other writers do (no save: #2752's guard)."""
    frappe.db.set_value("Volunteer", volunteer_doc.name, "employee_id", employee_id, update_modified=False)
    volunteer_doc.employee_id = employee_id


def create_employee_for_approved_volunteer(volunteer_doc):
    """Create employee for volunteer when membership is approved - SECURE VERSION with proper permissions"""
    try:
        # A volunteer may link their OWN existing Employee without Employee-create
        # permission (#2802 ruling). Creating a new Employee below stays HR-gated.
        own_employee = _find_own_employee_of_session_user(volunteer_doc)
        if own_employee:
            _link_volunteer_to_employee(volunteer_doc, own_employee)
            return own_employee

        # Validate current user has permission to create employees
        if not frappe.has_permission("Employee", "create"):
            frappe.logger().warning(
                f"Insufficient permissions to create employee for volunteer {volunteer_doc.name}"
            )
            return None

        # Check if employee already exists
        if volunteer_doc.employee_id and frappe.db.exists("Employee", volunteer_doc.employee_id):
            frappe.logger().info(
                f"Employee {volunteer_doc.employee_id} already exists for volunteer {volunteer_doc.name}"
            )
            return volunteer_doc.employee_id

        # An Employee already owned by the member's user is that volunteer's Employee
        existing_employee = _find_employee_of_members_user(volunteer_doc)
        if existing_employee:
            _link_volunteer_to_employee(volunteer_doc, existing_employee)
            return existing_employee

        # Get member data to access first_name and last_name
        member_doc = None
        first_name = "Unknown"
        last_name = ""

        if volunteer_doc.member:
            member_doc = frappe.get_doc("Member", volunteer_doc.member)
            first_name = member_doc.first_name or "Unknown"
            last_name = member_doc.last_name or ""
        else:
            # Fallback: Parse volunteer_name if no member link
            name_parts = volunteer_doc.volunteer_name.split() if volunteer_doc.volunteer_name else ["Unknown"]
            first_name = name_parts[0]
            last_name = " ".join(name_parts[1:]) if len(name_parts) > 1 else ""

        # Create employee manually since create_minimal_employee was removed
        employee_dict = {
            "doctype": "Employee",
            "first_name": first_name,
            "last_name": last_name,
            "personal_email": volunteer_doc.email,
            "company": frappe.get_single("Verenigingen Settings").company,
            "employee_name": f"{first_name} {last_name}",
            "status": "Active",
        }

        # "Volunteer" is not a standard ERPNext Employment Type and is not seeded
        # on every site. Only set it when the master exists, otherwise leave the
        # (optional) field blank so employee creation does not fail with a
        # LinkValidationError on sites without the custom Employment Type.
        if frappe.db.exists("Employment Type", "Volunteer"):
            employee_dict["employment_type"] = "Volunteer"

        # date_of_birth, date_of_joining and gender are mandatory on the Employee
        # doctype (HRMS). Source them from the linked Member where possible and
        # fall back to safe defaults so employee creation does not fail on
        # mandatory-field validation when the Member data is incomplete.
        if member_doc and member_doc.get("birth_date"):
            employee_dict["date_of_birth"] = member_doc.birth_date

        if member_doc and member_doc.get("member_since"):
            employee_dict["date_of_joining"] = member_doc.member_since
        else:
            employee_dict["date_of_joining"] = frappe.utils.today()

        member_gender = member_doc.get("gender") if member_doc else None
        if member_gender and frappe.db.exists("Gender", member_gender):
            employee_dict["gender"] = member_gender
        elif frappe.db.exists("Gender", "Prefer not to say"):
            employee_dict["gender"] = "Prefer not to say"

        employee = frappe.get_doc(employee_dict)

        employee.insert()
        employee_id = employee.name

        # Link before anything below can fail, or the Employee is left orphaned and
        # the next call creates another one (#2775)
        _link_volunteer_to_employee(volunteer_doc, employee_id)

        frappe.logger().info(f"Created employee {employee_id} for volunteer {volunteer_doc.name}")

        # Create user if needed and link to employee
        if volunteer_doc.email:
            user_id = create_user_for_volunteer(volunteer_doc)
            if user_id and employee_id:
                update_employee_with_user(employee_id, user_id)

        return employee_id

    except Exception as e:
        safe_log_error(f"Error creating employee for approved volunteer {volunteer_doc.name}: {str(e)}")
        return None


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def fix_existing_employee_user_links():
    """Fix existing employees without user_id links"""
    try:
        # Get all employees created from volunteers
        employees_without_users = frappe.db.sql(
            """
            SELECT
                e.name as employee_id,
                e.personal_email,
                e.company_email,
                v.name as volunteer_id,
                v.email as volunteer_email,
                v.volunteer_name
            FROM `tabEmployee` e
            LEFT JOIN `tabVolunteer` v ON v.employee_id = e.name
            WHERE (e.user_id IS NULL OR e.user_id = '')
            AND v.name IS NOT NULL
        """,
            as_dict=True,
        )

        fixed_count = 0
        errors = []

        for record in employees_without_users:
            try:
                fixed, error = _fix_one_employee_link(record)
            except Exception as e:
                errors.append(f"Error processing employee {record.employee_id}: {str(e)}")
                continue
            if error:
                errors.append(error)
            elif fixed:
                fixed_count += 1

        return {
            "success": True,
            "fixed_count": fixed_count,
            "total_processed": len(employees_without_users),
            "errors": errors,
        }

    except Exception as e:
        frappe.log_error(f"Error fixing employee user links: {str(e)}")
        return {"success": False, "error": str(e)}


def _fix_one_employee_link(record):
    """Link one user-less Employee (and its Volunteer) to a User.

    Returns ``(fixed, error)``; unexpected exceptions propagate to the caller.
    """
    # Determine which email to use
    email = record.volunteer_email or record.personal_email or record.company_email
    if not email:
        return False, f"No email found for volunteer {record.volunteer_id}"

    # Check if user exists
    existing_user = frappe.db.get_value("User", {"email": email}, "name")

    if existing_user:
        # Link existing user
        if update_employee_with_user(record.employee_id, existing_user):
            _link_volunteer_to_user(frappe.get_doc("Volunteer", record.volunteer_id), existing_user)
            return True, None
        return False, None

    # Create new user
    volunteer_doc = frappe.get_doc("Volunteer", record.volunteer_id)
    user_id = create_user_for_volunteer(volunteer_doc)
    return bool(user_id and update_employee_with_user(record.employee_id, user_id)), None


def enhanced_create_minimal_employee(volunteer_doc):
    """Enhanced version of employee creation that includes user creation"""
    try:
        # First create the employee using the secure method
        employee_id = create_employee_for_approved_volunteer(volunteer_doc)

        if employee_id and volunteer_doc.email:
            # Create or link user
            user_id = create_user_for_volunteer(volunteer_doc)
            if user_id:
                update_employee_with_user(employee_id, user_id)

        return employee_id

    except Exception as e:
        frappe.log_error(f"Error in enhanced employee creation: {str(e)}")
        raise


def _create_user_via_account_creation_manager(volunteer_doc):
    """Create user via secure AccountCreationManager when direct permissions insufficient"""
    try:
        from verenigingen.utils.account_creation_manager import AccountCreationManager
        from verenigingen.utils.secure_operations import secure_user_context

        # Create account creation request with secure context
        creation_user = frappe.session.user if frappe.session.user != "Guest" else "Administrator"
        with secure_user_context(creation_user, f"volunteer_account_creation_{volunteer_doc.name}") as ctx:
            request_doc = frappe.get_doc(
                {
                    "doctype": "Account Creation Request",
                    "request_type": "Volunteer",
                    "source_record": volunteer_doc.name,
                    "email": volunteer_doc.email,
                    "full_name": volunteer_doc.volunteer_name or f"{volunteer_doc.name} Volunteer",
                    "status": "Queued",
                    "business_justification": "Volunteer user account creation via employee workflow",
                    "requested_by": frappe.session.user,
                }
            )

            # Add required roles for volunteers (check availability)
            available_roles = [r.name for r in frappe.get_all("Role", fields=["name"])]

            if "Employee" in available_roles:
                request_doc.append("requested_roles", {"role": "Employee"})
            if "Verenigingen Volunteer" in available_roles:
                request_doc.append("requested_roles", {"role": "Verenigingen Volunteer"})

            # The Account Creation Request controller enforces its own
            # permission gate in validate_permissions() (requires User-create
            # permission), so this insert intentionally runs under the caller's
            # own permissions. A caller without User-create permission is
            # correctly refused here and the request is not created.
            request_doc.insert()
            ctx.log_operation("account_creation_request", request_doc.name)

        # Process immediately if we have system permissions
        if frappe.session.user in ["Administrator"] or frappe.has_permission("User", "create"):
            manager = AccountCreationManager(request_doc.name)
            manager.process_complete_pipeline()
            return request_doc.created_user
        else:
            frappe.logger().info(
                f"Account creation request {request_doc.name} queued for background processing"
            )
            return None

    except Exception as e:
        safe_log_error(
            f"Error creating user via AccountCreationManager for volunteer {volunteer_doc.name}: {str(e)}"
        )
        return None
