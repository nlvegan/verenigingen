"""
SEPA Mandate Diagnostics Page

Interactive diagnostic and repair tool for SEPA mandate synchronization issues.
Replaces blind nightly sync tasks with targeted problem detection and resolution.
"""

import frappe
from frappe import _

from verenigingen.utils.constants import Roles
from verenigingen.utils.member_utils import get_member_name_for_board_access, validate_member_ownership
from verenigingen.utils.security.api_security_framework import OperationType, critical_api, standard_api
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

# get_mandate_issues() runs six queries across the whole tabMember / tabSEPA
# Mandate tables -- app-wide by default, including IBAN and bank_account_name.
# @standard_api(REPORTING) only enforces the generic MEDIUM tier, which several
# non-admin, non-staff role profiles clear on their own (#1329): "Verenigingen
# Volunteer" and "Verenigingen Auditor" have no legitimate front door to this data
# anywhere in the app (neither this page's roles nor the "SEPA Mandate Issues"
# report's roles list them) and are refused below.
#
# "Verenigingen Chapter Board Member" IS allowed here: the "SEPA Mandate Issues"
# report explicitly grants that role report access and calls this exact function.
# Per the maintainer's #1329 decision, board members now see only members of the
# chapter(s) they hold an ACTIVE board seat on -- see _mandate_diagnostics_member_scope_sql()
# below, which reuses the exact chapter-resolution helpers
# permissions.py's get_sepa_mandate_permission_query() uses, so this endpoint and
# SEPA Mandate's own get_list() permission agree on what "my chapter's members" means.
_MANDATE_DIAGNOSTICS_ROLES = Roles.ADMIN_ROLES | {Roles.CHAPTER_BOARD_MEMBER}


# What the Fix button can repair: the member's list of mandates, never a mandate itself.
_FIXED_BY_REFRESH = (
    "missing_child_table_entries",
    "orphaned_child_table_entries",
    "outdated_child_table_data",
    "multiple_current_mandates",
)

# What only a person can solve: a mandate needs the member's consent, and somebody has to say which bank
# account is right (#4858). The page has the same list in sepa_diag_by_hand().
_BY_HAND = ("sepa_selected_no_mandate", "mandate_member_data_mismatch")


def _ensure_role_access(allowed_roles):
    if not set(frappe.get_roles()) & allowed_roles:
        frappe.throw(
            _("You are not permitted to view SEPA mandate diagnostics"),
            frappe.PermissionError,
        )


def _ensure_mandate_diagnostics_access():
    _ensure_role_access(_MANDATE_DIAGNOSTICS_ROLES)


def _ensure_staff_only_diagnostics_access():
    """Stricter variant for sibling diagnostics endpoints that have NO legitimate
    non-admin front door (no Page or Report grants a non-admin role access) -- unlike
    get_mandate_issues() above, there is no caller to preserve here, so this is
    Roles.ADMIN_ROLES only. Used by
    sepa_mandate_management.detect_sepa_mandate_inconsistencies (#1329 sweep) and by the
    daily check there (#4858)."""
    _ensure_role_access(Roles.ADMIN_ROLES)


def _mandate_diagnostics_member_scope_sql():
    """SQL condition to AND onto each of get_mandate_issues()'s six Member-anchored
    queries (alias ``m``), called only after _ensure_mandate_diagnostics_access()
    has already confirmed the caller holds an allowed role.

    - Roles.ADMIN_ROLES: "" (no restriction -- the full app-wide list).
    - Verenigingen Chapter Board Member (the only other allowed role): scoped to
      members of the chapter(s) the caller holds an ACTIVE board seat on. Reuses
      permissions._get_board_chapters_for_member() -- the same helper
      get_sepa_mandate_permission_query() uses for SEPA Mandate's own get_list()
      permission -- rather than a second, possibly-divergent definition of "my
      chapter's members". A caller with no active board seat (none held, or their
      only seat is inactive/ended -- _get_board_chapters_for_member filters on
      cbm.is_active = 1) resolves to no chapters, so this returns "AND 1=0": an
      empty result, not an error and not the full list.
    """
    if set(frappe.get_roles()) & Roles.ADMIN_ROLES:
        return ""

    from verenigingen.permissions import _get_board_chapters_for_member

    # #1546: resolved strictly (Member.user only) -- this is a board-access
    # decision (which chapter's members the caller's board seat scopes them
    # to), matching get_sepa_mandate_permission_query()'s own resolution.
    user_member = get_member_name_for_board_access(frappe.session.user)
    board_chapters = _get_board_chapters_for_member(user_member) if user_member else []
    if not board_chapters:
        return "AND 1=0"

    chapter_list = ",".join(frappe.db.escape(chapter) for chapter in board_chapters)
    return f"""AND m.name IN (
        SELECT cm.member FROM `tabChapter Member` cm
        WHERE cm.parent IN ({chapter_list}) AND cm.status = 'Active'
    )"""


def _describe_differences(row):
    """What the member's list says about a mandate, and what the mandate says, for each field that differs."""

    def yes_no(value):
        return _("Yes") if value else _("No")

    fields = (
        (_("Status"), row.child_table_status, row.current_status, str),
        (_("Mandate Reference"), row.child_table_mandate_id, row.mandate_id, str),
        (_("Valid From"), row.child_table_valid_from, row.current_valid_from, frappe.utils.formatdate),
        (_("Valid Until"), row.child_table_valid_until, row.current_valid_until, frappe.utils.formatdate),
        (_("Is Current"), row.child_table_mark, row.current_mark, yes_no),
    )
    # An empty value is no difference: the query compares with !=, which is never true for NULL.
    return "; ".join(
        _("{0}: {1}, should be {2}").format(label, show(stored), show(right))
        for label, stored, right, show in fields
        if None not in (stored, right) and stored != right
    )


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_mandate_issues():
    """
    Get all SEPA mandate synchronization issues categorized by type.

    Returns:
        dict: Issue categories with counts and affected members
    """
    _ensure_mandate_diagnostics_access()
    return _collect_mandate_issues(_mandate_diagnostics_member_scope_sql())


def _collect_mandate_issues(scope_sql):
    """The issues of the members that ``scope_sql`` (an AND condition on alias ``m``) allows. No access check."""
    issues = {
        "sepa_selected_no_mandate": {
            "title": _("SEPA Payment Method Without Mandate"),
            "description": _(
                "Members with dues to pay have SEPA Direct Debit selected but lack an active mandate for the membership or required banking data (IBAN, account holder name)"
            ),
            "severity": "critical",
            "count": 0,
            "members": [],
        },
        "missing_child_table_entries": {
            "title": _("Missing Child Table Entries"),
            "description": _("Members have SEPA mandates but no child table entries"),
            "severity": "high",
            "count": 0,
            "members": [],
        },
        "orphaned_child_table_entries": {
            "title": _("Orphaned Child Table Entries"),
            "description": _("Child table entries point to deleted mandates"),
            "severity": "medium",
            "count": 0,
            "members": [],
        },
        "outdated_child_table_data": {
            "title": _("Outdated Child Table Data"),
            "description": _("Child table data doesn't match current mandate status"),
            "severity": "low",
            "count": 0,
            "members": [],
        },
        "multiple_current_mandates": {
            "title": _("Multiple Current Mandates"),
            "description": _("Members with more than one 'current' mandate for the same purpose"),
            "severity": "high",
            "count": 0,
            "members": [],
        },
        "mandate_member_data_mismatch": {
            "title": _("Mandate/Member Data Mismatch"),
            "description": _(
                "Active SEPA mandates where the account holder name, or the IBAN of a mandate for the membership, differs from the member record"
            ),
            "severity": "high",
            "count": 0,
            "members": [],
        },
    }

    # CRITICAL: Members with SEPA payment method but no active mandate for the dues; a donation mandate
    # does not collect them (#4813). Only members with something to collect (#4858): not those who left, and
    # only with a dues schedule that makes invoices or an open dues invoice. A suspended member is still
    # billed (EligibilityChecker.check_member_status), so stays in the list.
    sepa_no_mandate = frappe.db.sql(
        f"""
        SELECT
            m.name as member_id,
            m.full_name,
            m.payment_method,
            m.iban,
            m.bank_account_name,
            COUNT(sm.name) as total_mandates,
            COUNT(CASE WHEN sm.status = 'Active' AND sm.is_active = 1 AND sm.used_for_memberships = 1 THEN 1 END) as active_mandates,
            CASE
                WHEN m.iban IS NULL OR m.iban = '' THEN 'missing_iban'
                WHEN m.bank_account_name IS NULL OR m.bank_account_name = '' THEN 'missing_account_name'
                ELSE 'has_banking_data'
            END as banking_status
        FROM `tabMember` m
        LEFT JOIN `tabSEPA Mandate` sm ON sm.member = m.name
        WHERE m.payment_method = 'SEPA Direct Debit'
        AND m.status NOT IN ('Quit', 'Banned', 'Deceased')
        AND (
            EXISTS (
                SELECT 1 FROM `tabMembership Dues Schedule` mds
                WHERE mds.member = m.name AND mds.is_template = 0
                AND mds.status = 'Active' AND mds.auto_generate = 1 AND mds.dues_rate > 0
            )
            OR EXISTS (
                SELECT 1 FROM `tabSales Invoice` si
                WHERE si.member = m.name AND si.docstatus = 1 AND si.outstanding_amount > 0
                AND COALESCE(si.membership_dues_schedule_display, '') != ''
            )
        )
        {scope_sql}
        GROUP BY m.name, m.full_name, m.payment_method, m.iban, m.bank_account_name
        HAVING active_mandates = 0
        """,
        as_dict=True,
    )
    issues["sepa_selected_no_mandate"]["count"] = len(sepa_no_mandate)
    issues["sepa_selected_no_mandate"]["members"] = sepa_no_mandate

    # Missing child table entries
    missing_entries = frappe.db.sql(
        f"""
        SELECT
            m.name as member_id,
            m.full_name,
            COUNT(sm.name) as mandate_count,
            GROUP_CONCAT(sm.mandate_id SEPARATOR ', ') as mandate_ids
        FROM `tabMember` m
        INNER JOIN `tabSEPA Mandate` sm ON sm.member = m.name
        LEFT JOIN `tabMember SEPA Mandate Link` sml ON sml.parent = m.name AND sml.sepa_mandate = sm.name
        WHERE sml.name IS NULL
        {scope_sql}
        GROUP BY m.name, m.full_name
        """,
        as_dict=True,
    )
    issues["missing_child_table_entries"]["count"] = len(missing_entries)
    issues["missing_child_table_entries"]["members"] = missing_entries

    # Orphaned child table entries
    orphaned_entries = frappe.db.sql(
        f"""
        SELECT
            sml.parent as member_id,
            m.full_name,
            sml.sepa_mandate as mandate_name,
            sml.mandate_reference
        FROM `tabMember SEPA Mandate Link` sml
        INNER JOIN `tabMember` m ON m.name = sml.parent
        LEFT JOIN `tabSEPA Mandate` sm ON sm.name = sml.sepa_mandate
        WHERE sm.name IS NULL
        {scope_sql}
        GROUP BY sml.parent, m.full_name, sml.sepa_mandate, sml.mandate_reference
        """,
        as_dict=True,
    )
    issues["orphaned_child_table_entries"]["count"] = len(orphaned_entries)
    issues["orphaned_child_table_entries"]["members"] = orphaned_entries

    # Outdated child table data
    outdated_data = frappe.db.sql(
        f"""
        SELECT
            m.name as member_id,
            m.full_name,
            sm.mandate_id,
            sm.status as current_status,
            sml.status as child_table_status,
            sm.sign_date as current_valid_from,
            sml.valid_from as child_table_valid_from,
            sml.mandate_reference as child_table_mandate_id,
            sm.expiry_date as current_valid_until,
            sml.valid_until as child_table_valid_until,
            (sm.status = 'Active' AND sm.is_active = 1) as current_mark,
            sml.is_current as child_table_mark
        FROM `tabMember` m
        INNER JOIN `tabSEPA Mandate` sm ON sm.member = m.name
        INNER JOIN `tabMember SEPA Mandate Link` sml ON sml.parent = m.name AND sml.sepa_mandate = sm.name
        WHERE (
               sml.status != sm.status
            OR sml.mandate_reference != sm.mandate_id
            OR sml.valid_from != sm.sign_date
            OR sml.valid_until != sm.expiry_date
            OR sml.is_current != (sm.status = 'Active' AND sm.is_active = 1)
        )
        {scope_sql}
        """,
        as_dict=True,
    )
    for row in outdated_data:
        row["differences"] = _describe_differences(row)
    issues["outdated_child_table_data"]["count"] = len(outdated_data)
    issues["outdated_child_table_data"]["members"] = outdated_data

    # Multiple current mandates for one purpose; one per purpose is normal (#4813)
    multiple_current = frappe.db.sql(
        f"""
        SELECT
            m.name as member_id,
            m.full_name,
            COUNT(sml.name) as current_count,
            GROUP_CONCAT(sml.mandate_reference SEPARATOR ', ') as mandate_ids
        FROM `tabMember` m
        INNER JOIN `tabMember SEPA Mandate Link` sml ON sml.parent = m.name
        INNER JOIN `tabSEPA Mandate` sm ON sm.name = sml.sepa_mandate
        WHERE sml.is_current = 1
        {scope_sql}
        GROUP BY m.name, m.full_name
        HAVING GREATEST(
            SUM(sm.used_for_memberships), SUM(sm.used_for_donations), SUM(sm.used_for_other)
        ) > 1
        """,
        as_dict=True,
    )
    issues["multiple_current_mandates"]["count"] = len(multiple_current)
    issues["multiple_current_mandates"]["members"] = multiple_current

    # Mandate/Member data mismatch - IBAN or account holder name differs. Member.iban is the account for
    # the dues, so the IBAN only counts for a mandate that collects them (#4813)
    data_mismatch = frappe.db.sql(
        f"""
        SELECT
            m.name as member_id,
            m.full_name,
            m.iban as member_iban,
            m.bank_account_name as member_account_holder,
            sm.name as mandate_name,
            sm.mandate_id,
            sm.iban as mandate_iban,
            sm.account_holder_name as mandate_account_holder,
            CASE
                WHEN REPLACE(REPLACE(m.iban, ' ', ''), '-', '') != REPLACE(REPLACE(sm.iban, ' ', ''), '-', '')
                    AND (m.bank_account_name IS NULL OR m.bank_account_name = '' OR m.bank_account_name = sm.account_holder_name)
                    THEN 'iban_mismatch'
                WHEN m.bank_account_name IS NOT NULL AND m.bank_account_name != '' AND m.bank_account_name != sm.account_holder_name
                    AND (sm.used_for_memberships = 0
                        OR REPLACE(REPLACE(m.iban, ' ', ''), '-', '') = REPLACE(REPLACE(sm.iban, ' ', ''), '-', ''))
                    THEN 'holder_mismatch'
                ELSE 'both_mismatch'
            END as mismatch_type
        FROM `tabMember` m
        INNER JOIN `tabSEPA Mandate` sm ON sm.member = m.name
        WHERE sm.status = 'Active'
          AND sm.is_active = 1
          AND (
              -- IBAN mismatch (normalized comparison without spaces/dashes)
              (sm.used_for_memberships = 1
                  AND REPLACE(REPLACE(m.iban, ' ', ''), '-', '') != REPLACE(REPLACE(sm.iban, ' ', ''), '-', ''))
              -- OR account holder name mismatch (when member has one set)
              OR (
                  m.bank_account_name IS NOT NULL
                  AND m.bank_account_name != ''
                  AND m.bank_account_name != sm.account_holder_name
              )
          )
        {scope_sql}
        """,
        as_dict=True,
    )
    issues["mandate_member_data_mismatch"]["count"] = len(data_mismatch)
    issues["mandate_member_data_mismatch"]["members"] = data_mismatch

    # Calculate totals
    total_issues = sum(issue["count"] for issue in issues.values())
    unique_members = len(
        set(member.get("member_id") for issue in issues.values() for member in issue["members"])
    )

    return {
        "issues": issues,
        "summary": {
            "total_issues": total_issues,
            "unique_members": unique_members,
            "last_checked": frappe.utils.now(),
        },
    }


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def fix_member_mandate_issues(member_id: str, issue_types=None):
    """
    Fix SEPA mandate issues for a specific member.

    Args:
        member_id: Member document name
        issue_types: List of issue types to fix (None = all)

    Returns:
        dict: Success status and details
    """
    validate_member_ownership(member_id, allow_admin=True)

    try:
        member = frappe.get_doc("Member", member_id)

        # Use the existing refresh method
        result = member.refresh_sepa_mandates_table()

        error = None if result.get("success") else result.get("error")
        if not error:
            # Refreshing the list cannot, for example, choose between two real mandates (#4858)
            left = _collect_mandate_issues(f"AND m.name = {frappe.db.escape(member_id)}")["issues"]
            unsolved = [left[key]["title"] for key in _FIXED_BY_REFRESH if left[key]["count"]]
            if unsolved:
                error = _("Fix cannot solve this, please check the member: {0}").format(", ".join(unsolved))
        if error:
            return {"success": False, "member": member_id, "error": error, "details": result}

        return {"success": True, "member": member_id, "member_name": member.full_name, "details": result}

    except NON_RESUMABLE_DB_ERRORS:
        # 1213 rolled the whole transaction back, 1205 left it half-applied: a failure
        # result would let the caller carry on against that (#2969, rule from #2700).
        raise
    except Exception as e:
        frappe.log_error(f"Failed to fix mandate issues for {member_id}: {str(e)}", "SEPA Mandate Fix Error")
        return {"success": False, "member": member_id, "error": str(e)}


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def bulk_fix_mandate_issues(issue_type=None, member_ids: str | list | None = None):
    """
    Fix SEPA mandate issues for multiple members.

    Args:
        issue_type: Specific issue type to fix (optional)
        member_ids: List of member IDs, or the same as JSON (optional, defaults to all with issues; an
            empty list repairs nobody)

    Returns:
        dict: Batch operation results. ``by_hand`` lists the members with a problem that only a person can
        solve. ``success`` counts the members with something that Fix could repair (#4878).
    """
    results = {"total": 0, "success": 0, "failed": 0, "errors": [], "by_hand": []}

    if isinstance(member_ids, str) and member_ids:  # over HTTP a list arrives as JSON
        try:
            member_ids = frappe.parse_json(member_ids)
        except ValueError:
            pass  # still text, refused below
    if member_ids not in (None, "") and not (
        isinstance(member_ids, list) and all(isinstance(member_id, str) for member_id in member_ids)
    ):
        frappe.throw(_("member_ids must be a list of members"))

    if member_ids == []:
        return results
    if member_ids:
        listed = ", ".join(frappe.db.escape(member_id) for member_id in member_ids)
        issues = _collect_mandate_issues(f"AND m.name IN ({listed})")["issues"]
    else:
        # If no member IDs provided, get all members with issues
        issues = get_mandate_issues()["issues"]
        # Fix specific issue type, or all issues
        chosen = [issues[issue_type]] if issue_type in issues else issues.values()
        member_ids = [m["member_id"] for issue in chosen for m in issue["members"]]

    member_ids = list(dict.fromkeys(member_ids))  # a member can have several lines
    results["total"] = len(member_ids)

    repairable = {m["member_id"] for key in _FIXED_BY_REFRESH for m in issues[key]["members"]}
    by_hand = {}
    for key in _BY_HAND:
        for m in issues[key]["members"]:
            left = by_hand.setdefault(
                m["member_id"], {"member": m["member_id"], "member_name": m["full_name"], "issues": []}
            )
            if issues[key]["title"] not in left["issues"]:
                left["issues"].append(issues[key]["title"])
    results["by_hand"] = [by_hand[member_id] for member_id in member_ids if member_id in by_hand]

    # Process each member
    for member_id in member_ids:
        fix_result = fix_member_mandate_issues(member_id)

        if fix_result["success"]:
            if member_id in repairable:
                results["success"] += 1
        else:
            results["failed"] += 1
            results["errors"].append({"member": member_id, "error": fix_result.get("error", "Unknown error")})

    # Log summary if there were errors
    if results["errors"]:
        error_summary = f"Failed to fix {results['failed']} of {results['total']} members:\n\n"
        for err in results["errors"][:20]:
            error_summary += f"- {err['member']}: {err['error']}\n"
        if len(results["errors"]) > 20:
            error_summary += f"\n... and {len(results['errors']) - 20} more errors"

        frappe.log_error(error_summary, "SEPA Mandate Bulk Fix Errors")

    return results
