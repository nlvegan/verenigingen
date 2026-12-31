# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, getdate

from verenigingen.utils.constants import Roles
from verenigingen.utils.project_permissions import (
    PROJECT_FULL_ACCESS_ROLES,
    invalidate_campaign_projects_memo,
)
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    development_only_api,
    high_security_api,
    standard_api,
)
from verenigingen.utils.stored_row import reload_from_stored_row
from verenigingen.utils.validation_utilities import DateRangeValidator

PROJECT_CLAIM_ROLLUP_FIELDS = ("total_expense_claim", "gross_margin", "per_gross_margin")


class DonationCampaign(Document):
    def validate(self):
        self.validate_dates()
        self.validate_goals()
        self.validate_project_link()
        self.set_accounting_dimension_value()
        self.update_progress()

    def validate_dates(self):
        """Validate campaign dates"""
        if self.end_date and self.start_date:
            if DateRangeValidator.is_date_before(self.end_date, self.start_date):
                frappe.throw(_("End date cannot be before start date"))

    def validate_goals(self):
        """Validate campaign goals"""
        if self.monetary_goal and self.monetary_goal < 0:
            frappe.throw(_("Monetary goal must be positive"))

        if self.donor_goal and self.donor_goal < 0:
            frappe.throw(_("Donor goal must be positive"))

    def validate_project_link(self):
        """Only the create action and the roles that may open every project set ``project``.

        Whoever may write a campaign may read its project (``get_campaign_projects_readable_by``),
        so a writer who could point the campaign at any project could read any project (#4866).
        """
        changed = bool(self.project) if self.is_new() else self.has_value_changed("project")
        # Emptying the link only takes the read away again, so any writer of the campaign may.
        if not changed or not self.project:
            return
        if frappe.flags.campaign_project_being_linked == (self.name, self.project):
            return
        if not set(PROJECT_FULL_ACCESS_ROLES) & set(frappe.get_roles()):
            frappe.throw(
                _("The project of a campaign is set by creating it from the campaign."),
                frappe.PermissionError,
            )

    def set_accounting_dimension_value(self):
        """Auto-generate accounting dimension value if not provided"""
        if not self.accounting_dimension_value and self.campaign_name:
            # Create a clean dimension value from campaign name
            import re

            clean_name = self.campaign_name.strip().upper().replace(" ", "_")
            dimension_value = re.sub(r"[^A-Z0-9\-_]", "", clean_name)
            dimension_value = dimension_value[:50].strip("_")  # Remove trailing underscores

            # Ensure it doesn't start with number (some accounting systems don't like this)
            if dimension_value and dimension_value[0].isdigit():
                dimension_value = "CAMP_" + dimension_value[:46]

            # Ensure minimum length and provide fallback
            if not dimension_value or len(dimension_value) < 3:
                dimension_value = f"CAMP_{frappe.generate_hash(length=8)}"

            # Ensure uniqueness
            base_value = dimension_value
            counter = 1
            while frappe.db.exists(
                "Donation Campaign",
                {"accounting_dimension_value": dimension_value, "name": ["!=", self.name or ""]},
            ):
                suffix = f"_{counter}"
                max_base_len = 50 - len(suffix)
                dimension_value = f"{base_value[:max_base_len]}{suffix}"
                counter += 1

                # Prevent infinite loop
                if counter > 999:
                    dimension_value = f"CAMP_{frappe.generate_hash(length=8)}"
                    break

            self.accounting_dimension_value = dimension_value

    def update_progress(self):
        """Update campaign progress from linked donations"""
        if self.name and not self.is_new():
            apply_campaign_totals(self)

    def on_update(self):
        """Update progress after save - progress updates are handled by donation hooks"""
        # Removed direct SQL update - progress is now updated via background job
        # when donations are created/updated to avoid recursion and maintain data integrity
        invalidate_campaign_projects_memo()  # the project link may have changed in this save

    def on_trash(self):
        invalidate_campaign_projects_memo()

    @frappe.whitelist()
    @standard_api(operation_type=OperationType.MEMBER_DATA)
    def get_recent_donations(self, limit=10):
        """Get recent donations for this campaign that the caller may read, for DISPLAY.

        Returns only ``display_name``, ``donation_date`` and ``amount`` (#3546): the public campaign
        page renders these rows, so neither the Donation id, the Donor id, the e-mail nor the donation
        notes leave this method. ``display_name`` is the donor's name, or ``None`` for an anonymous
        donation or a donor the caller may not read (the page shows "Anonymous"); an anonymous
        donation stays in the list. Not ``get_all``: that skips the Donation permission query, so any
        reader of the campaign (Donation Campaign grants read to ``All``) got every donation (#2563).
        A caller with no Donation read right gets the same empty list as a campaign without donations.
        """
        if not frappe.has_permission("Donation", "read"):
            return []
        # WHY ``docstatus < 2`` and not ``= 1``: Donation is not submittable (no
        # is_submittable in its DocType JSON), so every row stays at docstatus 0
        # and ``= 1`` made every campaign look donation-free (#350). Cancelled
        # donations still must not appear in campaign totals.
        donations = frappe.get_list(
            "Donation",
            filters={"campaign": self.name, "paid": 1, "docstatus": ["<", 2]},
            fields=["donor", "amount", "donation_date", "anonymous"],
            order_by="donation_date desc",
            limit=limit,
        )
        named = {d.donor for d in donations if d.donor and not d.anonymous}
        donor_names = {}
        if named and frappe.has_permission("Donor", "read"):
            donor_names = {
                d.name: d.donor_name
                for d in frappe.get_list(
                    "Donor", filters={"name": ["in", list(named)]}, fields=["name", "donor_name"], limit=0
                )
            }
        return [
            frappe._dict(
                display_name=None if d.anonymous else donor_names.get(d.donor),
                donation_date=d.donation_date,
                amount=d.amount,
            )
            for d in donations
        ]

    @frappe.whitelist()
    @standard_api(operation_type=OperationType.MEMBER_DATA)
    def get_top_donors(self, limit=10):
        """Get top donors for this campaign, from donations and donors the caller may read.

        A caller lacking Donation or Donor read gets ``[]`` (same as no donors). A non-positive
        ``limit`` gives ``[]``, as the old ``LIMIT 0`` did; ties on the total sort by donor name.
        """
        if not self.show_donor_list or cint(limit) < 1:
            return []
        if not (frappe.has_permission("Donation", "read") and frappe.has_permission("Donor", "read")):
            return []

        donations = frappe.get_list(
            "Donation",
            filters={"campaign": self.name, "paid": 1, "docstatus": ["<", 2], "anonymous": 0},
            fields=["name", "donor", "amount"],
            limit=0,  # the totals below sum every row
        )
        donor_ids = {d.donor for d in donations if d.donor}
        if not donor_ids:
            return []
        donor_names = {
            d.name: d.donor_name
            for d in frappe.get_list(
                "Donor", filters={"name": ["in", list(donor_ids)]}, fields=["name", "donor_name"], limit=0
            )
        }
        totals = {}
        for d in donations:
            if d.donor in donor_names:  # unreadable donors drop out, as the old inner join did
                row = totals.setdefault(
                    d.donor,
                    frappe._dict(
                        donor=d.donor, donor_name=donor_names[d.donor], total_amount=0, donation_count=0
                    ),
                )
                row.total_amount += flt(d.amount)
                row.donation_count += 1
        return sorted(totals.values(), key=lambda r: (-r.total_amount, r.donor_name or "", r.donor))[
            : cint(limit)
        ]

    def get_campaign_url(self):
        """Get public URL for this campaign"""
        if self.is_public and self.show_on_website:
            return f"/campaign/{self.name}"
        return None

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.ADMIN)
    def create_project(self, project_name: str = None):
        """Create a project for the stored campaign"""
        reload_from_stored_row(self)
        # The project is written into the campaign: whoever may not write the campaign is refused
        # before anything is created, also when the method is not reached through the form.
        self.check_permission("write")
        if self.project:
            frappe.throw(_("Campaign already has a project linked"))

        # A caller without a Project create right of their own gets the project through the staff
        # rule below, and then does not choose its name: the Project rules give a team or a chapter
        # board every project whose name contains theirs.
        staff_action = not frappe.new_doc("Project").has_permission("create") and bool(
            Roles.ADMIN_ROLES & set(frappe.get_roles())
        )
        if staff_action:
            if project_name:
                frappe.throw(_("The project is named after the campaign; leave the project name empty."))
            project_name = self._get_unused_campaign_project_name()

        if not project_name:
            project_name = f"Campaign: {self.campaign_name}"

        # Validate project name uniqueness
        if frappe.db.exists("Project", {"project_name": project_name}):
            frappe.throw(_("Project with name '{0}' already exists").format(project_name))

        # Validate required fields exist
        if not self.start_date:
            frappe.throw(_("Campaign must have a start date before creating a project"))

        try:
            # Project.company is mandatory. Resolve it explicitly via the donation
            # company helper instead of relying solely on ambient user/global
            # defaults — those are not always populated (e.g. multi-company setups
            # or background/service contexts), which would otherwise fail the
            # insert with a misleading generic error.
            from verenigingen.verenigingen.doctype.donation.donation import get_company_for_donations

            project = frappe.get_doc(
                {
                    "doctype": "Project",
                    "project_name": project_name,
                    "company": get_company_for_donations(),
                    "expected_start_date": self.start_date,
                    "expected_end_date": self.end_date,
                    "project_type": "External",
                    "status": "Open",
                }
            )

            # Security: staff who may write the campaign (checked above) may create ITS project (maintainer
            # ruling 2026-12-30, #4866). The Project permission hook refuses them every other
            # project, and that stays so: the exemption is this one insert. The project's owner
            # is still the caller. Everyone else is judged by the Project permissions.
            project.insert(ignore_permissions=staff_action)

            # Link back to campaign
            self.project = project.name
            with linking_campaign_project(self.name, project.name):
                self.save()

            return project

        except frappe.PermissionError:
            # A refusal is the caller's rights, not a fault: say so and write no Error Log row.
            # The text used to blame the Project DocType's configuration (#4866).
            frappe.throw(
                _("You are not permitted to create a project for this campaign. No project was created."),
                frappe.PermissionError,
            )
        except Exception as e:
            frappe.log_error(f"Failed to create project for campaign {self.name}: {str(e)}")
            frappe.throw(
                _("Failed to create project. Please check if Project DocType is properly configured.")
            )

    def _get_unused_campaign_project_name(self):
        base = f"Campaign: {self.campaign_name}"
        name, counter = base, 1
        while frappe.db.exists("Project", {"project_name": name}):
            counter += 1
            name = f"{base} ({counter})"
        return name

    @frappe.whitelist()
    @standard_api(operation_type=OperationType.REPORTING)
    def get_project_summary(self):
        """Get project summary if campaign has a linked project"""
        if not self.project:
            return None

        # get_list, not get_doc: an unreadable and a nonexistent project (self.project comes from the
        # client's posted doc) both give None, so the summary is no existence oracle (#2563).
        if not frappe.has_permission("Project", "read") or not frappe.get_list(
            "Project", filters={"name": self.project}, limit=1
        ):
            return None

        project = frappe.get_doc("Project", self.project).as_dict()
        # WHY these are dropped: HRMS rolls EVERY submitted claim on the project into
        # total_expense_claim and derives gross_margin / per_gross_margin from it, so the row
        # would hand a caller the total of claims they may not read (#2546).
        for fieldname in PROJECT_CLAIM_ROLLUP_FIELDS:
            project.pop(fieldname, None)

        tasks = self._get_readable_project_tasks()

        expenses = self._get_readable_project_expenses()

        return {
            "project": project,
            "tasks": tasks,
            "expenses": expenses,
            "total_expenses": sum(e.total_claimed_amount or 0 for e in expenses),
            "task_completion": (
                (sum(1 for t in tasks if t.status == "Completed") / len(tasks) * 100) if tasks else 0
            ),
        }

    def _get_readable_project_tasks(self):
        """Tasks on the linked project that the caller may read (#2563); [] without Task read."""
        if not frappe.has_permission("Task", "read"):
            return []
        return frappe.get_list(
            "Task",
            filters={"project": self.project},
            fields=["name", "subject", "status", "progress"],
            limit=0,  # task_completion below counts every row
        )

    def _get_readable_project_expenses(self):
        """Submitted claims on the linked project that the caller may read.

        Not ``get_all``: that skips the Expense Claim permission query, so a board member of
        chapter A was handed chapter B's claims (#2546). A caller with no Expense Claim read
        right at all gets the same empty list as a project without claims, so the summary
        cannot be used to tell whether foreign claims exist.
        """
        if not frappe.has_permission("Expense Claim", "read"):
            return []
        return frappe.get_list(
            "Expense Claim",
            filters={"project": self.project, "docstatus": 1},
            fields=["name", "total_claimed_amount", "posting_date"],
            limit=0,  # explicit no-limit guard: the total below sums every row
        )

    def get_accounting_entries(self, from_date=None, to_date=None):
        """Get all GL entries related to this campaign"""
        filters = {}

        # Only filter by the campaign accounting dimension when the custom field
        # actually exists on GL Entry. Otherwise frappe.get_all raises on an
        # unknown column — and since validate() always auto-generates an
        # accounting_dimension_value, that would make this method crash for every
        # campaign on sites without the custom field configured.
        if self.accounting_dimension_value and frappe.get_meta("GL Entry").has_field(
            "custom_campaign_dimension"
        ):
            filters["custom_campaign_dimension"] = self.accounting_dimension_value

        if self.project:
            # Also include project-related entries
            filters["project"] = self.project

        if from_date and to_date:
            filters["posting_date"] = ["between", [from_date, to_date]]

        # Get GL entries
        gl_entries = frappe.get_all(
            "GL Entry",
            filters=filters,
            fields=["account", "debit", "credit", "posting_date", "voucher_type", "voucher_no"],
            order_by="posting_date desc",
        )

        # Also get donations for this campaign
        donation_filters = {"campaign": self.name, "paid": 1, "docstatus": ["<", 2]}
        if from_date and to_date:
            donation_filters["donation_date"] = ["between", [from_date, to_date]]

        donations = frappe.get_all(
            "Donation",
            filters=donation_filters,
            fields=["name", "amount", "donation_date", "donor"],
            order_by="donation_date desc",
        )

        return {
            "gl_entries": gl_entries,
            "donations": donations,
            "total_income": sum(d.amount for d in donations),
            "total_expenses": sum(gl.debit for gl in gl_entries if gl.debit),
        }

    @staticmethod
    def get_active_campaigns():
        """Get all active public campaigns"""
        return frappe.get_all(
            "Donation Campaign",
            filters={"status": "Active", "is_public": 1, "show_on_website": 1},
            fields=[
                "name",
                "campaign_name",
                "campaign_type",
                "description",
                "monetary_goal",
                "total_raised",
                "monetary_progress",
                "start_date",
                "end_date",
                "campaign_image",
            ],
            order_by="start_date desc",
        )

    @staticmethod
    @frappe.whitelist()
    @development_only_api(operation_type=OperationType.UTILITY)
    def test_enhancements():
        """Test donation campaign enhancements"""
        results = []

        # Test 1: Create campaign with auto-dimension generation
        try:
            campaign = frappe.new_doc("Donation Campaign")
            campaign.campaign_name = "Test Enhancement Campaign"
            campaign.campaign_type = "Project Funding"
            campaign.start_date = getdate()
            campaign.status = "Draft"
            campaign.monetary_goal = 5000

            campaign.insert()

            results.append(
                {
                    "test": "Campaign Creation",
                    "status": "PASS",
                    "details": f"Created campaign {campaign.name} with dimension value {campaign.accounting_dimension_value}",
                }
            )

            # Test project creation
            project = campaign.create_project()
            results.append(
                {"test": "Project Creation", "status": "PASS", "details": f"Created project {project.name}"}
            )

            # Clean up
            campaign.delete()

        except Exception as e:
            results.append({"test": "Campaign Creation", "status": "FAIL", "details": str(e)})

        return results


@contextmanager
def linking_campaign_project(campaign_name, project_name):
    """For the block inside, ``validate_project_link`` lets exactly this campaign take exactly this
    project. Request-local (``frappe.flags``), so no posted document can claim it."""
    frappe.flags.campaign_project_being_linked = (campaign_name, project_name)
    try:
        yield
    finally:
        frappe.flags.campaign_project_being_linked = None


def apply_campaign_totals(campaign):
    """The ONE place a campaign's totals are computed (#3910).

    Used by the campaign's own validate (``update_progress``) and by the Donation on_update hook
    (``update_campaign_progress``); they used to count donors differently. ``total_donors`` counts
    anonymous donors too (maintainer ruling 2026-12-06: anonymity hides the name, not the gift). A donation with no Donor
    record counts as one donor each (ruling 2026-12-07: we cannot tell whether two are the same person).
    """
    # WHY ``docstatus < 2`` and not ``= 1``: Donation is not submittable (no is_submittable in its
    # DocType JSON), so every row stays at docstatus 0 and ``= 1`` made every campaign look
    # donation-free (#350). Cancelled donations must not count (maintainer ruling 2026-12-07).
    data = frappe.db.sql(
        """
        SELECT
            COUNT(*) as total_donations,
            SUM(amount) as total_raised,
            COUNT(DISTINCT donor)
                + SUM(CASE WHEN donor IS NULL OR donor = '' THEN 1 ELSE 0 END) as total_donors,
            AVG(amount) as average_donation_amount
        FROM `tabDonation`
        WHERE campaign = %s AND paid = 1 AND docstatus < 2
    """,
        campaign.name,
        as_dict=True,
    )[0]

    campaign.total_donations = data.total_donations or 0
    campaign.total_raised = data.total_raised or 0
    campaign.total_donors = data.total_donors or 0
    campaign.average_donation_amount = flt(data.average_donation_amount or 0, 2)

    if campaign.monetary_goal and campaign.monetary_goal > 0:
        campaign.monetary_progress = flt((campaign.total_raised / campaign.monetary_goal) * 100, 2)
    else:
        campaign.monetary_progress = 0

    if campaign.donor_goal and campaign.donor_goal > 0:
        campaign.donor_progress = flt((campaign.total_donors / campaign.donor_goal) * 100, 2)
    else:
        campaign.donor_progress = 0


def update_campaign_progress(campaign_name):
    """Update campaign progress (called from donation hooks)"""
    try:
        campaign = frappe.get_doc("Donation Campaign", campaign_name)
        apply_campaign_totals(campaign)
        # Use db_update to avoid triggering validation hooks
        campaign.db_update()

    except Exception as e:
        frappe.log_error(
            f"Failed to update campaign progress for {campaign_name}: {str(e)}",
            "Donation Campaign Update Error",
        )
