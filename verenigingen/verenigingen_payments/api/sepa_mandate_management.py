import json
import time

import frappe
from frappe import _
from frappe.utils import escape_html, get_url, get_url_to_form, today

from verenigingen.utils.notification_helpers import notify_administrators, was_delivered
from verenigingen.utils.secure_operations import secure_document_operation

# Import security framework
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
    standard_api,
)
from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    rollback_to_savepoint,
    safe_savepoint_name,
)
from verenigingen.utils.validation.iban_validator import derive_bic_from_iban
from verenigingen.utils.validation_utilities import DocumentExistenceValidator
from verenigingen.verenigingen_payments.page.sepa_mandate_diagnostics.sepa_mandate_diagnostics import (
    _ensure_staff_only_diagnostics_access,
)
from verenigingen.verenigingen_payments.services.sepa_mandate_identity_service import (
    sepa_mandate_identity_service,
)

# The daily job repeats a list that did not change only after a week (#4858)
REPORTED_ISSUES_KEY = "sepa_mandate_issues_reported"
REALERT_SECONDS = 7 * 24 * 3600
LISTED_IN_ALERT = 10  # members named per kind of problem; the page has them all


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def create_missing_sepa_mandates(dry_run: bool = True, member_name: str | None = None):
    """
    Create SEPA mandates for members with SEPA Direct Debit payment method but no active mandate.

    Args:
        dry_run: If True, only show what would be created without actually creating
        member_name: Restrict the sweep to one member. `fix_specific_member_sepa_mandate`
            passes it: without it, "fix this member" ran the whole-site sweep and
            created mandates for every other eligible member as a side effect, then
            filtered the report down to the one that was asked about (#605).
    """
    # Check permissions
    if not frappe.has_permission("SEPA Mandate", "create"):
        frappe.throw(_("You don't have permission to create SEPA mandates"))

    # Find members with SEPA Direct Debit but no mandates
    members_needing_mandates = frappe.db.sql(
        """
        SELECT
            m.name,
            m.full_name,
            m.iban,
            m.bic,
            m.bank_account_name,
            m.member_id
        FROM `tabMember` m
        WHERE
            m.payment_method = 'SEPA Direct Debit'
            AND m.iban IS NOT NULL
            AND m.iban != ''
            AND m.docstatus != 2
            AND (%(member)s IS NULL OR m.name = %(member)s)
            -- The mandate this sweep creates is `used_for_memberships = 1`, so that
            -- is the mandate whose absence it must look for (#605). Unscoped, a
            -- member whose only Active mandate is a DONATION mandate counted as
            -- covered and was skipped -- leaving them with no membership mandate,
            -- which every collection path has resolved by purpose since #597.
            AND NOT EXISTS (
                SELECT 1
                FROM `tabSEPA Mandate` sm
                WHERE sm.member = m.name
                AND sm.status = 'Active'
                AND sm.is_active = 1
                AND sm.used_for_memberships = 1
            )
    """,
        {"member": member_name},
        as_dict=True,
    )

    results = {"found": len(members_needing_mandates), "created": 0, "errors": [], "mandates": []}

    for member in members_needing_mandates:
        save_point = safe_savepoint_name("missing_mandate", member.name)
        frappe.db.savepoint(save_point)
        try:
            if dry_run:
                results["mandates"].append(
                    {
                        "member": member.name,
                        "member_name": member.full_name,
                        "iban": member.iban,
                        "action": "Would create mandate",
                    }
                )
            else:
                # The one locked allocator (#4031). The old `count(today) + 1` ignored
                # deleted rows and took no lock, so it could mint a duplicate id.
                # The allocator's family lock is held until this request's transaction ends and
                # the loop does not commit, so a long batch holds it for the whole batch: other
                # mandate writers wait, and can hit 1205 after innodb_lock_wait_timeout.
                mandate_id = sepa_mandate_identity_service.generate_mandate_id()

                # Derive BIC if not present
                bic = member.bic
                if not bic and member.iban:
                    # Returns Optional[str], not a dict (#4071). None (bank not in the
                    # table) leaves the BIC empty: SEPA Core needs none for an NL IBAN
                    # and SEPA Mandate.bic is not mandatory.
                    bic = derive_bic_from_iban(member.iban)

                # Create mandate
                mandate = frappe.get_doc(
                    {
                        "doctype": "SEPA Mandate",
                        "mandate_id": mandate_id,
                        "member": member.name,
                        "member_name": member.full_name,
                        "iban": member.iban,
                        "bic": bic or "",
                        "account_holder_name": member.bank_account_name or member.full_name,
                        "mandate_type": "RCUR",  # Recurring
                        "sign_date": today(),
                        "used_for_memberships": 1,
                        "used_for_donations": 0,
                        "status": "Active",
                        "is_active": 1,
                        "notes": "Auto-created by system - member had SEPA Direct Debit payment method but no mandate",
                    }
                )

                # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
                mandate_result = secure_document_operation(
                    operation="insert",
                    doc=mandate,
                    justification=f"Auto-create SEPA mandate {mandate_id} for member {member.name} with SEPA Direct Debit payment method",
                    required_permissions=["SEPA Mandate:create"],
                )
                if not mandate_result.success:
                    raise Exception(
                        f"Failed to create SEPA mandate for {member.name}: {'; '.join(mandate_result.errors)}"
                    )

                # NOT mandate.submit(): SEPA Mandate has no `is_submittable` in
                # its DocType JSON (#987, same drift class as #350's Donation),
                # so submitting it is drift, not a supported lifecycle. Nothing
                # downstream reads mandate.docstatus -- "is this mandate usable"
                # is decided by status/is_active everywhere else in this module
                # (see `existing_active` a few lines below and in
                # `fix_specific_member_sepa_mandate`).

                # Link mandate to member, unless the mandate's own after_insert already did (#4858)
                member_doc = frappe.get_doc("Member", member.name)
                if not any(row.sepa_mandate == mandate.name for row in member_doc.sepa_mandates):
                    member_doc.append(
                        "sepa_mandates",
                        {
                            # sepa_mandate is a Dynamic Link whose target doctype is
                            # read from sepa_mandate_doctype. That field carries a
                            # DocField-level default ("SEPA Mandate") that
                            # Document._set_defaults() copies onto a new row before
                            # _validate_links() runs on the .save() path this append
                            # feeds -- so leaving it unset happens not to throw here.
                            # But that self-heal is skipped under
                            # frappe.flags.in_import, and does not run at all on any
                            # path that bypasses _save()/_insert() (e.g.
                            # update_child_table()). Set it explicitly so this row
                            # does not depend on which persistence path is used
                            # (#667; this comment previously overstated the
                            # mechanism -- see that issue for the measured behavior).
                            "sepa_mandate_doctype": "SEPA Mandate",
                            "sepa_mandate": mandate.name,
                            "mandate_reference": mandate_id,
                            "is_current": 1,
                            "status": "Active",
                            "valid_from": today(),
                        },
                    )
                    # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
                    member_result = secure_document_operation(
                        operation="save",
                        doc=member_doc,
                        justification=f"Link SEPA mandate {mandate_id} to member {member.name} child table after mandate creation",
                        required_permissions=["Member:write"],
                    )
                    if not member_result.success:
                        raise Exception(
                            f"Failed to link mandate to member {member.name}: {'; '.join(member_result.errors)}"
                        )

                results["created"] += 1
                results["mandates"].append(
                    {
                        "member": member.name,
                        "member_name": member.full_name,
                        "mandate_id": mandate_id,
                        "action": "Created successfully",
                    }
                )

        except NON_RESUMABLE_DB_ERRORS:
            # #4699: a 1213 also discarded the mandates already counted as created, so there is no summary
            # to give; raising makes the request roll back.
            raise
        except Exception as e:
            # A member reported as failed must not keep the mandate made before the failure.
            rollback_to_savepoint(save_point)
            results["errors"].append({"member": member.name, "error": str(e)})

    # Create summary message
    if dry_run:
        message = f"DRY RUN: Found {results['found']} members needing SEPA mandates"
    else:
        message = f"Created {results['created']} SEPA mandates out of {results['found']} members needing them"

    if results["errors"]:
        message += f"\n{len(results['errors'])} errors occurred"

    return {"success": True, "message": message, "results": results}


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def fix_specific_member_sepa_mandate(member_name: str):
    """
    Create SEPA mandate for a specific member
    """
    try:
        # Input validation
        if not member_name:
            frappe.throw(_("Member name is required"))

        if not isinstance(member_name, str):
            frappe.throw(_("Member name must be a string"))

        if not frappe.has_permission("SEPA Mandate", "create"):
            frappe.throw(_("You don't have permission to create SEPA mandates"))

        # Validate member exists
        if not DocumentExistenceValidator.check_document_exists("Member", member_name):
            frappe.throw(_("Member {0} does not exist").format(member_name))

        member = frappe.get_doc("Member", member_name)

        # Validate member has required information
        if not member.iban:
            frappe.throw(_("Member does not have an IBAN"))

        if member.payment_method != "SEPA Direct Debit":
            frappe.throw(_("Member's payment method is not SEPA Direct Debit"))

        # Check if an active MEMBERSHIP mandate already exists (#605). A donation
        # mandate is not one, and refusing on it left the member without the mandate
        # this endpoint exists to create.
        existing_active = frappe.db.exists(
            "SEPA Mandate",
            {"member": member_name, "status": "Active", "is_active": 1, "used_for_memberships": 1},
        )

        if existing_active:
            return {"success": False, "message": _("Member already has an active SEPA mandate")}

        # Create the mandate -- for THIS member only; see create_missing_sepa_mandates
        result = create_missing_sepa_mandates(dry_run=False, member_name=member_name)

        # Check if this specific member was processed
        # Safe extraction of results data
        results_data = result.get("results")
        if not results_data or not isinstance(results_data, dict):
            return {"success": False, "message": "Invalid results format from mandate creation"}

        mandates_list = results_data.get("mandates", [])
        if not isinstance(mandates_list, list):
            mandates_list = []

        for mandate_info in mandates_list:
            if mandate_info.get("member") == member_name:
                return {
                    "success": True,
                    "message": f"SEPA mandate created successfully: {mandate_info.get('mandate_id')}",
                    "mandate_id": mandate_info.get("mandate_id"),
                }

        # Check errors
        errors_list = results_data.get("errors", [])
        if not isinstance(errors_list, list):
            errors_list = []

        for error_info in errors_list:
            if error_info.get("member") == member_name:
                return {"success": False, "message": f"Error creating mandate: {error_info.get('error')}"}

        return {"success": False, "message": "Member was not processed - please check the criteria"}

    except Exception as e:
        frappe.log_error(f"Error creating SEPA mandate for member {member_name}: {str(e)}")
        # Don't expose internal errors to users
        if hasattr(e, "message"):
            frappe.throw(e.message)
        else:
            frappe.throw(_("Failed to create SEPA mandate. Please check the system logs."))


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def periodic_sepa_mandate_child_table_sync():
    """
    Periodic monitoring check for SEPA mandate synchronization issues.

    Does NOT auto-fix issues - instead alerts administrators when problems are detected.
    Admins should use the SEPA Mandate Diagnostics page to review and fix issues selectively.
    """
    # Before the try, which would turn the refusal into a {"success": False} answer
    _ensure_staff_only_diagnostics_access()

    try:
        from verenigingen.verenigingen_payments.page.sepa_mandate_diagnostics.sepa_mandate_diagnostics import (
            _collect_mandate_issues,
        )

        # Get current issues of all members without fixing
        diagnostic_data = _collect_mandate_issues("")
        issues = diagnostic_data["issues"]
        summary = diagnostic_data["summary"]

        # Check if there are any issues that need attention
        serious = {
            key: issue
            for key, issue in issues.items()
            if issue["severity"] in ("critical", "high") and issue["count"]
        }
        critical_count = sum(i["count"] for i in serious.values() if i["severity"] == "critical")
        high_severity_count = sum(i["count"] for i in serious.values() if i["severity"] == "high")
        attention_count = critical_count + high_severity_count
        found = {
            problem
            for key, issue in serious.items()
            for row in issue["members"]
            for problem in _problems(key, row)
        }
        new, due = _compare_with_last_message(found)

        results = {
            "total_issues": summary["total_issues"],
            "unique_members": summary["unique_members"],
            "critical_issues": critical_count,
            "high_severity_issues": high_severity_count,
            "issue_breakdown": {
                key: {"count": issue["count"], "severity": issue["severity"]} for key, issue in issues.items()
            },
        }

        # Alert if there are critical or high-severity issues that staff were not told about this week
        if attention_count and due:
            alert_message = f"Found {attention_count} critical or high-severity SEPA mandate issues affecting {summary['unique_members']} member(s).\n\n"
            alert_message += "Issue breakdown:\n"
            for key, issue in issues.items():
                if issue["count"] > 0:
                    alert_message += f"- {issue['title']}: {issue['count']} ({issue['severity']} severity)\n"

            alert_message += "\nPlease review and fix these issues at: sepa_mandate_diagnostics"

            frappe.log_error(alert_message, "SEPA Mandate Sync - Issues Detected")

            results["alert_sent"] = was_delivered(
                notify_administrators(
                    subject=f"{attention_count} SEPA mandate problem(s) need attention",
                    message=_alert_message(serious, new),
                    notification_key="sepa_monitoring_alert",
                    # One Staff Alert Event for every repeat: it needs a type next to the reference. With this
                    # type and no document the bell opens the message itself.
                    document_type="Notification Log",
                    event_reference=REPORTED_ISSUES_KEY,
                    exclude_users=["Administrator"],
                    staff_alert=True,
                )
            )
            if results["alert_sent"]:
                _remember(found, time.time())
                results["message"] = f"{attention_count} serious issues. Alert sent to administrators."
            else:
                results["message"] = f"{attention_count} serious issues, but the alert reached nobody."
        elif attention_count:
            results["alert_sent"] = False
            results["message"] = f"{attention_count} serious issues, all reported earlier this week."
        else:
            results["alert_sent"] = False
            results[
                "message"
            ] = f"All clear. Checked {summary['total_issues']} total issues, none require immediate attention."

        return {"success": True, "results": results}

    except NON_RESUMABLE_DB_ERRORS:
        raise  # the alert is gone with the transaction, so the job did not succeed (#2700)
    except Exception as e:
        frappe.log_error(
            f"Error in periodic SEPA mandate monitoring: {str(e)}", "SEPA Periodic Monitoring Error"
        )
        return {"success": False, "error": str(e)}


def _problems(category, row):
    """Names for the problems in one row, so that another mandate or another difference counts as new."""
    mandates = (row.get("mandate_ids") or row.get("mandate_id") or "").split(", ")
    kind = row.get("mismatch_type")
    kinds = ("iban_mismatch", "holder_mismatch") if kind == "both_mismatch" else (kind,)
    return {f"{category}:{row['member_id']}:{mandate}:{kind}" for mandate in mandates for kind in kinds}


def _compare_with_last_message(found):
    """``(new, due)``: the problems that were not in the last message, and whether to send one now."""
    remembered = frappe.cache.get(frappe.cache.make_key(REPORTED_ISSUES_KEY))
    if not remembered:
        return set(), True  # a first message: marking everything as new says nothing
    last = json.loads(remembered)
    new = found - set(last["problems"])
    due = bool(new) or time.time() - last["sent"] >= REALERT_SECONDS
    if not due:
        _remember(found, last["sent"])  # forget what is solved, so that it is new when it comes back
    return new, due


def _remember(problems, sent):
    frappe.cache.set(
        frappe.cache.make_key(REPORTED_ISSUES_KEY), json.dumps({"sent": sent, "problems": sorted(problems)})
    )


def _alert_message(serious, new):
    """One message for all members: a count and a few names per kind of problem, and where to look."""
    parts = ["<p>The daily check of the SEPA mandates found problems that need a person.</p>"]
    for key, issue in serious.items():
        names = {row["member_id"]: row["full_name"] or row["member_id"] for row in issue["members"]}
        with_new = {row["member_id"] for row in issue["members"] if _problems(key, row) & new}
        ordered = sorted(names, key=lambda member: member not in with_new)  # new ones first
        lines = [
            f'<li>{"<b>New:</b> " if member in with_new else ""}'
            f'<a href="{escape_html(get_url_to_form("Member", member))}">{escape_html(names[member])}</a></li>'
            for member in ordered[:LISTED_IN_ALERT]
        ]
        rest = ordered[LISTED_IN_ALERT:]
        if rest:
            new_in_rest = len(with_new.intersection(rest))
            lines.append(f"<li>and {len(rest)} more{f' ({new_in_rest} new)' if new_in_rest else ''}</li>")
        parts.append(
            f"<p><b>{escape_html(issue['title'])}: {issue['count']}</b><br>{escape_html(issue['description'])}</p>"
            f"<ul>{''.join(lines)}</ul>"
        )
    parts.append(
        f'<p>See them all on the page <a href="{get_url("/app/sepa_mandate_diagnostics")}">SEPA Mandate '
        "Diagnostics</a>. A new problem is reported the next day; the same list only once a week.</p>"
    )
    return "".join(parts)


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def detect_sepa_mandate_inconsistencies():
    """
    Detect various inconsistencies in SEPA mandate data without fixing them.
    Useful for monitoring and alerting.
    """
    # Placed BEFORE the try/except below (not inside it): the except clause is a
    # broad `except Exception` that converts any error into a {"success": False}
    # dict, which would silently swallow the PermissionError this raises and let a
    # denied caller's request come back looking like a normal (if empty-ish)
    # response instead of a hard refusal (#1329).
    _ensure_staff_only_diagnostics_access()

    try:
        issues = {
            "missing_child_table_entries": [],
            "orphaned_child_table_entries": [],
            "outdated_child_table_data": [],
            "multiple_current_mandates": [],
            "active_mandates_not_current": [],
        }

        # Find members with mandates but no child table entries
        missing_entries = frappe.db.sql(
            """
            SELECT m.name, m.full_name, COUNT(sm.name) as mandate_count
            FROM `tabMember` m
            INNER JOIN `tabSEPA Mandate` sm ON sm.member = m.name
            LEFT JOIN `tabMember SEPA Mandate Link` sml ON sml.parent = m.name AND sml.sepa_mandate = sm.name
            WHERE sml.name IS NULL
            GROUP BY m.name, m.full_name
        """,
            as_dict=True,
        )

        issues["missing_child_table_entries"] = missing_entries

        # Find child table entries without corresponding mandates
        orphaned_entries = frappe.db.sql(
            """
            SELECT sml.parent as member, sml.sepa_mandate, sml.mandate_reference
            FROM `tabMember SEPA Mandate Link` sml
            LEFT JOIN `tabSEPA Mandate` sm ON sm.name = sml.sepa_mandate
            WHERE sm.name IS NULL
        """,
            as_dict=True,
        )

        issues["orphaned_child_table_entries"] = orphaned_entries

        # Find members with multiple current mandates for one purpose; one per purpose is normal (#4813)
        multiple_current = frappe.db.sql(
            """
            SELECT sml.parent as member, COUNT(*) as current_count
            FROM `tabMember SEPA Mandate Link` sml
            INNER JOIN `tabSEPA Mandate` sm ON sm.name = sml.sepa_mandate
            WHERE sml.is_current = 1
            GROUP BY sml.parent
            HAVING GREATEST(
                SUM(sm.used_for_memberships), SUM(sm.used_for_donations), SUM(sm.used_for_other)
            ) > 1
        """,
            as_dict=True,
        )

        issues["multiple_current_mandates"] = multiple_current

        return {
            "success": True,
            "issues": issues,
            "total_issues": sum(len(issue_list) for issue_list in issues.values()),
        }

    except Exception as e:
        return {"success": False, "error": str(e)}
