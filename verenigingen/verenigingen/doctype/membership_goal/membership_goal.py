# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

from datetime import datetime
from typing import Union

import frappe
from frappe.model.document import Document
from frappe.query_builder import DocType
from frappe.query_builder.functions import Count
from frappe.utils import cint, flt, getdate, now_datetime

from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api
from verenigingen.utils.security.staff_operation_gate import staff_only_global_operation
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, atomic_status_transition
from verenigingen.utils.validation_utilities import DateRangeValidator, QueryBuilder
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

# Ruling #4734: these rates can still turn until the period is over, so they get no final status before that.
FINAL_ONLY_AFTER_END_DATE = ("Retention Rate", "Churn Reduction")


class MembershipGoal(Document):
    def validate(self):
        """Validate goal settings"""
        # Ensure end date is after start date
        if DateRangeValidator.is_date_before(self.end_date, self.start_date):
            frappe.throw("End date must be after start date")

        # Set year based on start date if not set
        if not self.goal_year:
            self.goal_year = getdate(self.start_date).year

        # Update current value and achievement
        self.update_achievement()

    def update_achievement(self):
        """Calculate current value, achievement percentage and status.

        A final status stays until a scoring field changes. A closed churn or retention goal keeps its
        figures too; a growth goal still shows fresh ones.
        """
        final = self._stored_final_version()
        if final and self.goal_type in FINAL_ONLY_AFTER_END_DATE:
            for field in ("status", "current_value", "achievement_percentage", "last_updated"):
                self.set(field, final.get(field))
            return

        # Taken now: without a save the stored version is this document, which the scoring changes.
        final_status = final.status if final else None
        self.current_value = self.calculate_current_value()
        self.score_current_value()
        self.last_updated = now_datetime()
        if final_status:
            self.status = final_status

    def score_current_value(self):
        """Set achievement percentage and status from the current value, without recounting members."""
        if self.goal_type == "Churn Reduction":
            self.achievement_percentage = self._lower_is_better_percentage()
        elif self.target_value and self.target_value > 0:
            self.achievement_percentage = (flt(self.current_value) / flt(self.target_value)) * 100
        else:
            self.achievement_percentage = 0

        # Update status based on achievement and dates
        self.update_status()

    def _lower_is_better_percentage(self) -> float:
        """100% at or below the target; above it, the share target/current (twice the target is 50%)."""
        current, target = flt(self.current_value), flt(self.target_value)
        if current <= target:
            return 100
        return target / current * 100 if target > 0 else 0

    def calculate_current_value(self) -> Union[int, float]:
        """Calculate the current value based on goal type"""
        if self.goal_type == "Member Count Growth":
            return self.calculate_member_growth()
        elif self.goal_type == "Revenue Growth":
            return self.calculate_revenue_growth()
        elif self.goal_type == "Retention Rate":
            return self.calculate_retention_rate()
        elif self.goal_type == "New Member Acquisition":
            return self.calculate_new_members()
        elif self.goal_type == "Churn Reduction":
            return self.calculate_churn_rate()
        elif self.goal_type == "Chapter Expansion":
            return self.calculate_chapter_expansion()
        else:
            return 0

    def _chapter_member_names(self) -> list:
        """Names of members attributed to self.chapter for growth counting:
        a Chapter Member row exists with status="Active" (and currently
        enabled) or status="Inactive" (terminated).

        Member.current_chapter_display is an HTML-fieldtype field with no DB
        column and cannot be queried (#1516: raises OperationalError). The
        real, queryable per-member chapter relation is the Chapter Member
        child table (parent=chapter, member=Member.name, status, enabled).
        status is a closed 3-value Select: Pending / Active / Inactive.

        Pending is excluded: it means the chapter never actually approved
        this person (a chapter join/switch request still awaiting the
        chapter board) -- the per-chapter analogue of the unscoped branch's
        own Member.status != "Rejected" exclusion, a never-approved
        applicant was never acquired. A member's own member_since is only
        set at membership approval (api/membership_application_review.py::
        _prepare_approval_fields), so an applicant whose overall
        Member.status is still Pending is already excluded from the
        unscoped population by member_since being unset; excluding a
        chapter-level Pending row applies that same principle to a chapter
        join/switch request filed by an already-active member.

        Inactive is KEPT regardless of `enabled` (#1531): termination
        DISABLES the row (enabled=0, status="Inactive") rather than
        deleting it (termination_integration.py::
        disable_chapter_memberships_safe), so excluding disabled rows
        outright would silently drop every terminated member from BOTH
        sides of member growth -- lost_members (they could never appear in
        a "belongs here" list at all) and new_members (a member who joined
        and left within the same window).

        Active is EXCLUDED when `enabled=0` (#1533, maintainer ruling): a
        chapter attributes each member to exactly ONE chapter, so a
        transfer counts only for the destination -- the source drops the
        member, neither new nor lost there. Chapter.member_manager.
        remove_member(permanent=False) -- used by both a standalone
        leave_chapter() (a member who leaves this chapter but stays in the
        association) and the source side of the staff move
        (chapter.assign_member_to_chapter_with_cleanup) --
        disables the row WITHOUT touching status, leaving it
        status="Active", enabled=0 indefinitely. That is a DIFFERENT
        `enabled=0` shape than termination's (status flips to "Inactive"
        there), and Chapter Member.status has no value that distinguishes
        "left/transferred out" from "still a current member" other than via
        `enabled` -- so an Active row must additionally require enabled=1,
        while an Inactive row must not (it is always 0 there and checking
        it would defeat the previous paragraph's fix). A voluntarily-left
        member who joins no other chapter therefore ends up attributed
        nowhere: not lost here (no Membership Termination Request was ever
        created) and not new anywhere else (no destination chapter) --
        consistent with the ruling's "association-level joins and
        terminations, attributed to the chapter" framing, not a special
        case requiring separate code.
        """
        rows = frappe.get_all(
            "Chapter Member",
            filters={"parent": self.chapter, "status": ["in", ["Active", "Inactive"]]},
            fields=["member", "status", "enabled"],
        )
        return [row.member for row in rows if row.status == "Inactive" or row.enabled]

    def calculate_member_growth(self) -> int:
        """Calculate net member growth"""
        filters = {
            "member_since": ["between", [self.start_date, self.end_date]],
            "status": ["!=", "Rejected"],
        }

        # Apply scope filters
        chapter_member_names = None
        if not self.applies_to_all_chapters and self.chapter:
            chapter_member_names = self._chapter_member_names()
            filters["name"] = ["in", chapter_member_names]

        # New members
        new_members = frappe.db.count("Member", filters=filters)

        # Lost members (terminated)
        termination_filters = {
            "termination_date": ["between", [self.start_date, self.end_date]],
            "status": "Executed",
        }

        if chapter_member_names is not None:
            # Get members who were in this chapter when terminated
            termination_filters["member"] = ["in", chapter_member_names]

        lost_members = frappe.db.count("Membership Termination Request", filters=termination_filters)

        return new_members - lost_members

    def calculate_revenue_growth(self) -> float:
        """Calculate revenue growth - OPTIMIZED to eliminate N+1 patterns"""
        # Get revenue from memberships
        if not self.applies_to_all_types and self.membership_type:
            membership_filters = {"membership_type": self.membership_type}
        else:
            membership_filters = {}

        # OPTIMIZATION: Bulk fetch memberships with member data in single query
        active_memberships = frappe.get_all(
            "Membership",
            filters={"status": "Active", **membership_filters},
            fields=["name", "membership_type", "member"],  # Include member field
        )

        if not active_memberships:
            return 0

        # OPTIMIZATION: Batch load member dues rates to avoid N+1
        member_names = [m.member for m in active_memberships if m.member]
        member_dues_map = {}

        if member_names:
            member_dues = frappe.get_all(
                "Member",
                filters={"name": ["in", member_names]},
                fields=["name", "dues_rate"],
            )
            member_dues_map = {m.name: m.dues_rate for m in member_dues if m.dues_rate}

        # OPTIMIZATION: Batch load membership type fees to avoid N+1
        membership_types = list(set(m.membership_type for m in active_memberships))
        membership_type_fees = {}

        if membership_types:
            type_fees = frappe.get_all(
                "Membership Type",
                filters={"name": ["in", membership_types]},
                fields=["name", "minimum_amount"],
            )
            membership_type_fees = {t.name: (t.minimum_amount or 0) for t in type_fees}

        # Calculate total revenue using pre-loaded data
        total_revenue = 0
        for membership in active_memberships:
            if not membership.member:
                continue

            # Use pre-loaded member dues rate or membership type fee
            fee_override = member_dues_map.get(membership.member)
            if fee_override:
                total_revenue += fee_override
            else:
                membership_fee = membership_type_fees.get(membership.membership_type, 0)
                total_revenue += membership_fee

        return total_revenue

    def calculate_retention_rate(self) -> float:
        """Calculate member retention rate as percentage"""
        # Get members at start of period
        start_members = frappe.db.count(
            "Member", filters={"member_since": ["<", self.start_date], "status": ["!=", "Quit"]}
        )

        if start_members == 0:
            return 0

        # Get members who were terminated during period
        terminated = frappe.db.count(
            "Membership Termination Request",
            filters={
                "termination_date": ["between", [self.start_date, self.end_date]],
                "status": "Executed",
            },
        )

        retention_rate = ((start_members - terminated) / start_members) * 100
        return max(0, retention_rate)  # Ensure non-negative

    def calculate_new_members(self) -> int:
        """Calculate new member acquisitions"""
        filters = {
            "member_since": ["between", [self.start_date, self.end_date]],
            "status": ["!=", "Rejected"],
        }

        if not self.applies_to_all_chapters and self.chapter:
            filters["name"] = ["in", self._chapter_member_names()]

        return frappe.db.count("Member", filters=filters)

    def calculate_churn_rate(self) -> float:
        """Calculate churn rate as percentage"""
        # Total active members at start
        total_members = frappe.db.count(
            "Member", filters={"status": "Active", "member_since": ["<", self.start_date]}
        )

        # Members lost during period
        churned = frappe.db.count(
            "Membership Termination Request",
            filters={
                "termination_date": ["between", [self.start_date, self.end_date]],
                "status": "Executed",
            },
        )

        if total_members == 0:
            # Nobody left to divide by: that is full churn if members were lost, not zero churn.
            return 100 if churned else 0

        churn_rate = (churned / total_members) * 100
        return churn_rate

    def calculate_chapter_expansion(self) -> int:
        """Calculate number of new chapters with active members"""
        # Count distinct chapters that have members who joined during the goal period
        try:
            # Use raw SQL since we need to join with Chapter Member and count distinct chapters
            query = """
                SELECT COUNT(DISTINCT cm.parent) as chapter_count
                FROM `tabMember` m
                JOIN `tabChapter Member` cm ON cm.member = m.name AND cm.enabled = 1 AND cm.status != 'Pending'
                WHERE m.member_since BETWEEN %s AND %s
            """
            result = frappe.db.sql(query, (self.start_date, self.end_date), as_dict=True)
            new_chapters = result[0].chapter_count if result and result[0] else 0
        except Exception as e:
            frappe.log_error(f"Error calculating chapter expansion: {str(e)}")
            new_chapters = 0

        return new_chapters or 0

    def update_status(self):
        """Update goal status based on achievement and dates"""
        today = getdate()

        if self.status == "Draft":
            return

        if today > getdate(self.end_date):
            # Goal period has ended
            if self.achievement_percentage >= 100:
                self.status = "Achieved"
            else:
                self.status = "Missed"
        elif today >= getdate(self.start_date):
            # Goal period is active; the end date itself still counts (the metrics include it)
            if self.achievement_percentage >= 100 and self.goal_type not in FINAL_ONLY_AFTER_END_DATE:
                self.status = "Achieved"
            else:
                self.status = "In Progress"
        else:
            # Goal hasn't started yet
            self.status = "Active"

    def has_final_status(self) -> bool:
        """Whether the status is final: any goal once closed after its end date, a growth goal also once
        Achieved (recalculating later would keep changing the result: it counts today's members).
        """
        if self.status == "Achieved" and self.goal_type not in FINAL_ONLY_AFTER_END_DATE:
            return True
        return (
            self.status in ("Achieved", "Missed")
            and bool(self.last_updated)
            and getdate(self.last_updated) > getdate(self.end_date)
        )

    def _stored_final_version(self):
        """The goal as stored, if its status is final and still applies; None if it must be scored."""
        if self.is_new() or self.status == "Draft":
            return None
        stored = self.get_doc_before_save() or self
        if stored.has_final_status() and stored._scoring_inputs() == self._scoring_inputs():
            return stored
        return None

    def _scoring_inputs(self) -> tuple:
        """What the user sets that decides the score, normalised: a form sends dates as text."""
        return (
            self.goal_type,
            flt(self.target_value),
            getdate(self.start_date),
            getdate(self.end_date),
            cint(self.applies_to_all_chapters),
            self.chapter or None,
            cint(self.applies_to_all_types),
            self.membership_type or None,
        )


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
@staff_only_global_operation
def update_all_goals() -> dict:
    """Daily job: recalculate every goal without a final status.

    Returns ``{"updated": goals saved, "failed": [goal names]}``. A failed goal is rolled back, logged by
    name and does not stop the others. No @api_response_handler: it turns every error into a response, so
    the scheduler would log a broken run as Complete.
    """
    updated, failed = 0, []
    for name in _goals_without_final_status():
        try:
            with atomic_status_transition("membership_goal"):
                _recalculate_goal(name)
            updated += 1
        except NON_RESUMABLE_DB_ERRORS:
            # The transaction, savepoints included, may be gone: its owner must abandon the whole run.
            raise
        except Exception as e:
            reraise_if_job_timeout(e)  # RQ raises it once: it ends the job, it is not this goal's failure
            failed.append(name)
            frappe.log_error(title=f"Membership goal not updated: {name}", message=frappe.get_traceback())

    frappe.db.commit()
    return {"updated": updated, "failed": failed}


def _goals_without_final_status() -> list:
    """Open goals, plus churn and retention goals that were closed before their period was over (#4734)."""
    names = [
        goal.name
        for goal in QueryBuilder.get_all_active_records(
            "Membership Goal", filters={"status": ["in", ["Active", "In Progress"]]}
        )
    ]
    closed = frappe.get_all(
        "Membership Goal",
        filters={
            "goal_type": ["in", FINAL_ONLY_AFTER_END_DATE],
            "status": ["in", ["Achieved", "Missed"]],
        },
        pluck="name",
    )
    names += [name for name in closed if not frappe.get_doc("Membership Goal", name).has_final_status()]
    return names


def _recalculate_goal(name: str) -> None:
    doc = frappe.get_doc("Membership Goal", name)
    doc.update_achievement()
    # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
    save_result = secure_document_operation(
        operation="save",
        doc=doc,
        justification=f"Update achievement for membership goal {name} in batch operation",
        required_permissions=["Membership Goal:write"],
    )
    if not save_result.success:
        # It returns the failure; raise it, so that the caller undoes a row that was already written.
        frappe.throw("; ".join(save_result.errors))
