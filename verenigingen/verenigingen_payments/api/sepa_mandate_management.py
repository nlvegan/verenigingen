import json
import time

import frappe
from frappe.utils import escape_html, get_url, get_url_to_form

from verenigingen.utils.notification_helpers import notify_administrators, was_delivered

# Import security framework
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    high_security_api,
    standard_api,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.page.sepa_mandate_diagnostics.sepa_mandate_diagnostics import (
    _ensure_staff_only_diagnostics_access,
)

# The daily job repeats a list that did not change only after a week (#4858)
REPORTED_ISSUES_KEY = "sepa_mandate_issues_reported"
REALERT_SECONDS = 7 * 24 * 3600
LISTED_IN_ALERT = 10  # members named per kind of problem; the page has them all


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
