"""The ONE place a Volunteer is built from a Member and linked back (#3911).

Lives in the service layer, not in the Volunteer controller (controller-size gate).
The Volunteer controller re-exports these names, so existing imports keep working.
"""

import frappe

from verenigingen.utils.dutch_name_utils import format_dutch_full_name
from verenigingen.utils.member_utils import get_volunteer_for_member
from verenigingen.utils.select_options import coerce_select_option


class VolunteerTooYoungError(frappe.ValidationError):
    """Member is below the configured minimum volunteer age.

    Still a ValidationError (every existing handler keeps catching it); the subclass
    only lets the bulk importer report its own "too young" outcome instead of a
    generic validation error.
    """

    age: int | None = None
    minimum_age: int | None = None


class VolunteerAlreadyExistsError(Exception):
    """The member already has a Volunteer; ``volunteer_name`` names it."""

    def __init__(self, member_name, volunteer_name):
        super().__init__(f"Volunteer record already exists for member {member_name}: {volunteer_name}")
        self.volunteer_name = volunteer_name


class MemberStatusNotEligibleError(frappe.ValidationError):
    """The member's status is not in the caller's ``allowed_member_statuses``."""

    status: str | None = None


def create_volunteer_for_member(
    member,
    *,
    volunteer_name=None,
    status="New",
    interested_skills=None,
    allowed_member_statuses=None,
    lock_member=False,
    pre_insert_check=None,
    ignore_permissions=False,
    extra_fields=None,
    flags=None,
):
    """The ONE place a Volunteer is built from a Member and linked back (#3911).

    Raises instead of returning an error dict, so each caller keeps its own result shape:
    ``create_volunteer_from_member`` (desk/API, dict), ``BulkVolunteerCreationService``
    (outcome enum) and ``vip_import`` (Document / raise).

    Args:
        member: the Member document.
        allowed_member_statuses: when given, refuse a member whose status is not in it
            (MemberStatusNotEligibleError). None means no status gate, as on the desk path.
        lock_member: take the member row ``FOR UPDATE`` before the exists-check, so two
            concurrent imports cannot both pass it (the unique index is only the backstop).
        pre_insert_check: ``fn(member)`` run after the exists-check and status gate, before the
            Volunteer is built; it raises to refuse.
        ignore_permissions: insert without the caller's create permission (bulk imports
            that are already permission-gated upstream).
        extra_fields: further Volunteer field values (override the defaults above).
        flags: ``Document.flags`` to set before insert.

    Raises:
        VolunteerAlreadyExistsError, MemberStatusNotEligibleError, VolunteerTooYoungError
        (from Volunteer.validate), or whatever insert raises.
    """
    if lock_member:
        frappe.db.sql("SELECT name FROM `tabMember` WHERE name = %s FOR UPDATE", member.name)

    existing_volunteer = get_volunteer_for_member(member.name)
    if existing_volunteer:
        raise VolunteerAlreadyExistsError(member.name, existing_volunteer)

    if allowed_member_statuses is not None and member.status not in allowed_member_statuses:
        not_eligible = MemberStatusNotEligibleError(
            f"Member status '{member.status}' not eligible for volunteering"
        )
        not_eligible.status = member.status
        raise not_eligible

    # Note: organization email is NOT set here - it will be assigned later
    # when the volunteer is given a system account
    if pre_insert_check:
        pre_insert_check(member)

    volunteer_data = {
        "doctype": "Volunteer",
        "volunteer_name": volunteer_name or _default_volunteer_name(member),
        "member": member.name,
        "status": status,
        "start_date": member.member_since or frappe.utils.today(),
    }

    if getattr(member, "user", None):
        volunteer_data["user"] = member.user
        frappe.logger().info(f"Copying existing user {member.user} from member {member.name} to volunteer")
    if getattr(member, "personal_email", None):
        volunteer_data["personal_email"] = member.personal_email

    volunteer_data.update(extra_fields or {})
    volunteer = frappe.get_doc(volunteer_data)
    for flag, value in (flags or {}).items():
        volunteer.flags[flag] = value

    _append_interested_skills(volunteer, interested_skills)

    # Security: default False (the caller's own create permission applies); only vip_import
    # passes True, behind its @critical_api + VIP Import create/submit permission.
    volunteer.insert(ignore_permissions=ignore_permissions)

    # Security: Cross-document reference link from Volunteer to Member.
    # Uses db.set_value to update Member without triggering Member's validation
    # hooks. This is a simple reference link, not a business state change.
    # update_modified=False preserves Member's modification timestamp.
    frappe.db.set_value("Member", member.name, "volunteer_record", volunteer.name, update_modified=False)
    return volunteer


def _default_volunteer_name(member):
    """Display name for a Volunteer when the caller gave none."""
    if member.full_name:
        volunteer_name = member.full_name
    elif getattr(member, "tussenvoegsel", None):  # the record answers it (#780)
        volunteer_name = format_dutch_full_name(
            member.first_name, None, member.tussenvoegsel, member.last_name
        )
    else:
        volunteer_name = f"{member.first_name} {member.last_name}".strip()

    return volunteer_name or member.email or f"Volunteer-{member.name}"


def _append_interested_skills(volunteer, interested_skills):
    """Append the skills a member declared interest in to a not-yet-inserted Volunteer."""
    if interested_skills:
        if isinstance(interested_skills, str):
            try:
                import json

                interested_skills = json.loads(interested_skills)
            except json.JSONDecodeError as e:
                frappe.log_error(
                    message=f"Failed to parse JSON skills data '{interested_skills}': {str(e)}",
                    title="Volunteer - JSON Parsing Error",
                    reference_doctype="Volunteer",
                    reference_name="New Volunteer",
                )
                # Fallback to treating the string as a single skill
                interested_skills = [interested_skills]
            except Exception as e:
                frappe.log_error(
                    message=f"Unexpected error parsing skills data '{interested_skills}': {str(e)}",
                    title="Volunteer - Skills Parsing Error",
                    reference_doctype="Volunteer",
                    reference_name="New Volunteer",
                )
                # Fallback to treating the string as a single skill
                interested_skills = [interested_skills]

        if isinstance(interested_skills, list):
            for skill in interested_skills:
                # Both shapes build the same row with the same fallbacks, so a bare
                # skill name is just a dict with no category or level.
                if isinstance(skill, str):
                    skill = {"name": skill}
                if not isinstance(skill, dict):
                    continue
                # category and level are free text out of the membership
                # application; a value outside the Select's options fails the whole
                # volunteer creation, not just the one skill row.
                volunteer.append(
                    "skills_and_qualifications",
                    {
                        "volunteer_skill": skill.get("name", skill.get("skill", "Unknown")),
                        "skill_category": coerce_select_option(
                            "Volunteer Skill", "skill_category", skill.get("category"), "Other"
                        ),
                        "proficiency_level": coerce_select_option(
                            "Volunteer Skill", "proficiency_level", skill.get("level"), "1 - Beginner"
                        ),
                    },
                )
