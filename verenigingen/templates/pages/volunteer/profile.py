import frappe
from frappe import _

from verenigingen.services.volunteer.volunteer_expense_portal_utils import get_volunteer_organizations
from verenigingen.utils.member_utils import get_volunteer_record_for_user, require_login


def get_context(context):
    """Get context for volunteer profile page"""
    require_login()

    context.no_cache = 1
    context.show_sidebar = True
    context.title = _("Volunteer Profile")

    # Get current user's volunteer record
    volunteer = get_volunteer_record_for_user(frappe.session.user)
    if not volunteer:
        context.error_message = _(
            "No volunteer record found for your account. Please contact your chapter administrator."
        )
        return context

    context.volunteer = volunteer

    # Get detailed volunteer profile info
    context.volunteer_profile = get_volunteer_profile(volunteer.name)

    # Get volunteer's organizations
    context.organizations = get_volunteer_organizations(volunteer.name)

    return context


def get_volunteer_profile(volunteer_name):
    """Get detailed volunteer profile information"""
    volunteer_doc = frappe.get_doc("Volunteer", volunteer_name)

    profile = {
        "name": volunteer_doc.name,
        "volunteer_name": volunteer_doc.volunteer_name,
        "status": getattr(volunteer_doc, "status", "Active"),
        "joined_date": getattr(volunteer_doc, "creation", None),
        "email": None,
        "phone": getattr(volunteer_doc, "phone", None),
        "member_info": None,
    }

    # Get email from member or volunteer record
    if hasattr(volunteer_doc, "member") and volunteer_doc.member:
        member = frappe.get_doc("Member", volunteer_doc.member)
        profile["email"] = member.email
        profile["member_info"] = {
            "member_id": member.member_id,
            "full_name": member.full_name,
            "membership_status": getattr(member, "status", "Active"),
        }
    else:
        profile["email"] = getattr(volunteer_doc, "email", None)

    # Get interests
    profile["interests"] = frappe.get_all(
        "Volunteer Interest Area",
        filters={"parent": volunteer_name},
        fields=["interest_area"],
        order_by="interest_area",
    )

    # Get skills
    profile["skills"] = frappe.get_all(
        "Volunteer Skill",
        filters={"parent": volunteer_name},
        fields=["skill_category", "volunteer_skill", "proficiency_level"],
        order_by="skill_category, volunteer_skill",
    )

    return profile
