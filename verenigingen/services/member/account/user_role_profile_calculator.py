"""
User Role Profile Calculator

Calculates the correct role profile for a user based on their current organizational roles.
This is a ground-truth approach that derives the profile from actual assignments rather than
trying to maintain state through add/remove operations.

Priority Order (highest to lowest):
1. Special accounting roles (Treasurer, Auditor) — priority 100
2. Board roles with custom profiles — priority 80
3. Association-wide staff teams — priority 75
4. Default board member profile — priority 70
5. Team roles with custom profiles — priority 60
6. Team leader default — priority 50
7. Active Volunteer — priority 30
8. Member (default) — priority 10

Author: Verenigingen Development Team
Last Updated: 2025-10-09
"""

import json
from contextlib import contextmanager
from datetime import timedelta
from typing import Optional

import frappe
from frappe import _
from frappe.utils import escape_html, now_datetime

from verenigingen.constants.profile_mappings import ROLE_MODULE_MAPPING
from verenigingen.services.member.account.admin_profile_hold import (
    acting_person_is_administrator,
    carried_admin_roles,
    held_admin_profiles,
    held_profile_details,
    member_facts,
    outcome_feedback,
    report_held_profiles,
    settle_held_todos,
)
from verenigingen.services.member.account.role_profile_mapping_guard import (
    NATIONAL_BOARD_MEMBER_PROFILE,
    NATIONAL_PROFILES,
    NATIONAL_TREASURER_PROFILE,
)
from verenigingen.services.member.account.staff_admin_role_rule import allow_withdrawal, in_system_role_flow
from verenigingen.utils.board_seat import count_live_seats, get_live_seats
from verenigingen.utils.constants import Roles
from verenigingen.utils.flag_restore import restored_flags
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api
from verenigingen.utils.security.staff_operation_gate import staff_only_global_operation
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

# Profile configuration cache (5 minute TTL)
_profile_config_cache = {}
_cache_ttl = timedelta(minutes=5)


# Role profile constants (fallback defaults)
PROFILE_BOARD_MEMBER = "Verenigingen Chapter Board Member"
PROFILE_TEAM_LEADER = "Verenigingen Team Leader"
PROFILE_VOLUNTEER = "Verenigingen Volunteer"
PROFILE_MEMBER = "Verenigingen Member"

# Priority levels for profile conflicts
PRIORITY_SPECIAL_ACCOUNTING = 100  # Treasurer, Auditor with accounting access
PRIORITY_BOARD_ROLE_SPECIFIC = 80  # Board roles with custom profiles
PRIORITY_BOARD_DEFAULT = 70  # Default board member profile
PRIORITY_STAFF = 75  # Association-wide staff teams
PRIORITY_TEAM_ROLE_SPECIFIC = 60  # Team roles with custom profiles
PRIORITY_TEAM_LEADER = 50  # Default team leader profile
PRIORITY_VOLUNTEER = 30  # Active volunteer
PRIORITY_MEMBER = 10  # Default member

# Placeholder values for stub Employee records (see _ensure_employee_for_profile).
# Used only as a fallback when the linked Member has no real gender / birth_date.
# "Prefer not to say" is a Frappe-seeded gender on every install; the 1990 date
# is the same default account_creation_manager uses for its Phase 1 Employee
# insert. Keep them aligned so behaviour is identical across both code paths.
_STUB_EMPLOYEE_GENDER = "Prefer not to say"
_STUB_EMPLOYEE_DOB = "1990-01-01"

# frappe.flags key, set by sync_user_role_profile(strict_reads=True)
STRICT_READS_FLAG = "role_profile_reads_must_succeed"


def _reraise_failed_read(e: Exception) -> None:
    """Call first in a handler that reads what a user holds and goes on without it.

    A job timeout always goes on. With ``strict_reads`` every error does: the caller must not
    take "could not be read" for "has no team or seat" and withdraw the profile.
    """
    reraise_if_job_timeout(e)
    if frappe.flags.get(STRICT_READS_FLAG):
        raise e


def _profile_config_cache_key(entity_type: str, entity_name: str = "") -> str:
    """Cache key scoped to the current site: the dict is process-wide and one
    worker can serve several sites whose Chapters/Teams share a name (#1935)."""
    return f"{getattr(frappe.local, 'site', None) or '__no_site__'}:{entity_type}_profile:{entity_name}"


def _get_cached_chapter_profile_config(chapter_name: str) -> dict:
    """
    Get chapter profile configuration with caching.

    Returns:
        dict: {
            "default_profile": str or None,
            "enable_specific": bool,
            "specific_profiles": {role_name: profile_name}
        }
    """
    cache_key = _profile_config_cache_key("chapter", chapter_name)

    # Check cache
    if cache_key in _profile_config_cache:
        cached_data, cached_time = _profile_config_cache[cache_key]
        if now_datetime() - cached_time < _cache_ttl:
            return cached_data

    # Load from database
    try:
        chapter = frappe.get_cached_doc("Chapter", chapter_name)

        # Build specific profiles map
        specific_profiles = {}
        if chapter.enable_board_role_specific_profiles:
            for mapping in chapter.board_role_specific_profiles or []:
                if mapping.chapter_role and mapping.role_profile:
                    specific_profiles[mapping.chapter_role] = mapping.role_profile

        config = {
            "default_profile": chapter.default_board_role_profile,
            "enable_specific": bool(chapter.enable_board_role_specific_profiles),
            "specific_profiles": specific_profiles,
        }

        # Cache it
        _profile_config_cache[cache_key] = (config, now_datetime())

        return config

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        _reraise_failed_read(e)
        frappe.logger().warning(f"Error loading chapter profile config for {chapter_name}: {str(e)}")
        return {"default_profile": None, "enable_specific": False, "specific_profiles": {}}


def _get_cached_team_profile_config(team_name: str) -> dict:
    """
    Get team profile configuration with caching.

    Returns:
        dict: {
            "default_profile": str or None,
            "enable_specific": bool,
            "specific_profiles": {role_name: profile_name}
        }
    """
    cache_key = _profile_config_cache_key("team", team_name)

    # Check cache
    if cache_key in _profile_config_cache:
        cached_data, cached_time = _profile_config_cache[cache_key]
        if now_datetime() - cached_time < _cache_ttl:
            return cached_data

    # Load from database
    try:
        team = frappe.get_cached_doc("Team", team_name)

        # Build specific profiles map
        specific_profiles = {}
        if team.enable_role_specific_profiles:
            for mapping in team.role_specific_profiles or []:
                if mapping.team_role and mapping.role_profile:
                    specific_profiles[mapping.team_role] = mapping.role_profile

        config = {
            "default_profile": team.default_role_profile,
            "enable_specific": bool(team.enable_role_specific_profiles),
            "specific_profiles": specific_profiles,
            "is_association_wide": bool(team.is_association_wide),
        }

        # Cache it
        _profile_config_cache[cache_key] = (config, now_datetime())

        return config

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        _reraise_failed_read(e)
        frappe.logger().warning(f"Error loading team profile config for {team_name}: {str(e)}")
        return {
            "default_profile": None,
            "enable_specific": False,
            "specific_profiles": {},
            "is_association_wide": False,
        }


def invalidate_profile_config_cache(entity_type: str = None, entity_name: str = None):
    """
    Invalidate profile configuration cache.

    Args:
        entity_type: "chapter" or "team" (if None, clears all)
        entity_name: Specific entity name (if None, clears all of type)
    """
    if entity_name:
        # Clear specific entity
        cache_key = _profile_config_cache_key(entity_type, entity_name)
        _profile_config_cache.pop(cache_key, None)
    elif entity_type:
        # Clear all of type
        keys_to_remove = [
            k for k in _profile_config_cache.keys() if k.startswith(_profile_config_cache_key(entity_type))
        ]
        for key in keys_to_remove:
            _profile_config_cache.pop(key, None)
    else:
        # Clear all
        _profile_config_cache.clear()


def _create_profile_change_audit_log(
    user: str, old_profile: str, new_profile: str, old_module: str = None, new_module: str = None
):
    """
    Create audit log entry for role profile change.

    Args:
        user: User whose profile changed
        old_profile: Previous role profile (or None)
        new_profile: New role profile
        old_module: Previous module profile (or None)
        new_module: New module profile (or None)
    """
    try:
        # Format change message
        old_role_display = old_profile or "(None)"
        old_module_display = old_module or "(None)"
        new_module_display = new_module or "(None)"

        change_parts = []
        if old_profile != new_profile:
            change_parts.append(f"Role: {old_role_display} → {new_profile}")
        if old_module != new_module:
            change_parts.append(f"Module: {old_module_display} → {new_module_display}")

        change_message = "Profile updated - " + ", ".join(change_parts)

        # Create Activity Log entry
        frappe.get_doc(
            {
                "doctype": "Activity Log",
                "subject": change_message,
                "user": frappe.session.user,
                "reference_doctype": "User",
                "reference_name": user,
                "status": "Success",
                "content": change_message,
            }
        ).insert(
            ignore_permissions=True  # Security: System audit comment for role changes
        )

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        # Don't fail the profile change if audit logging fails
        frappe.logger().warning(f"Failed to create audit log for profile change: {str(e)}")


def calculate_user_role_profile(user: str) -> Optional[str]:
    """
    Calculate the correct role profile for a user based on their current roles.

    This is a pure function that determines what profile the user SHOULD have
    based on their current organizational assignments and configured profiles.

    Args:
        user: User email/ID

    Returns:
        str: Role profile name, or None if user is not a member

    Priority Order (highest to lowest):
        1. Special accounting roles (Treasurer, Auditor) - Priority 100
        2. Board roles with custom profiles - Priority 80
        3. Association-wide staff teams - Priority 75
        4. Default board member profile - Priority 70
        5. Team roles with custom profiles - Priority 60
        6. Team leader default - Priority 50
        7. Active volunteer - Priority 30
        8. Member (default) - Priority 10
    """
    if not user or user == "Guest":
        return None

    # Get member record for this user
    member = frappe.db.get_value("Member", {"user": user}, "name")
    if not member:
        return None

    # Collect all applicable profiles with their priorities
    profiles_with_priority = []

    # Check 1: Board positions (may have role-specific or default profiles)
    board_profiles = get_board_member_profiles(user, member)
    profiles_with_priority.extend(board_profiles)

    # Check 2: Team leadership and memberships
    team_profiles = get_team_profiles(user, member)
    profiles_with_priority.extend(team_profiles)

    # Check 3: Active volunteer (fallback)
    if is_active_volunteer(user, member):
        profiles_with_priority.append((PRIORITY_VOLUNTEER, PROFILE_VOLUNTEER))

    # Check 4: Default member (always included as lowest priority)
    profiles_with_priority.append((PRIORITY_MEMBER, PROFILE_MEMBER))

    # Return highest priority profile
    if profiles_with_priority:
        return max(profiles_with_priority, key=lambda x: x[0])[1]

    return PROFILE_MEMBER


def calculate_user_role_profile_set(user: str, exclude=()) -> list:
    """The profiles a user SHOULD hold: their own profile plus any national seat profiles.

    A seat on the national chapter's board is ADDED to the user's own profile and
    never displaces it (maintainer ruling on #1615, 2026-10-13): a staffer who joins
    the national board keeps Staff/Administrator. So the national profiles are taken
    out of the priority contest, and the winner of the rest comes first.

    Returns [] when the user is not a member. Without multi-profile support (v15) a
    User holds one profile, so the headline profile of calculate_user_role_profile()
    is returned alone. ``exclude``: profiles that are not to be applied; the next best
    candidate takes their place (the administrator rule, see admin_profile_hold).
    """
    headline = calculate_user_role_profile(user)
    if headline is None:
        return []
    if not _has_multi_profile_support():
        return [headline]

    candidates = [c for c in calculate_all_user_role_profiles(user) if c[1] not in exclude]
    # The national slot is filled ONLY by a seat on the current national chapter's board
    # (get_board_member_profiles refuses national mappings anywhere else). A team whose
    # stored default is a national profile must not confer it (#1660).
    member = frappe.db.get_value("Member", {"user": user}, "name")
    national = sorted(
        {
            name
            for _prio, name in get_board_member_profiles(user, member)
            if name in NATIONAL_PROFILES and name not in exclude
        },
        key=lambda name: name != NATIONAL_TREASURER_PROFILE,
    )
    own = [name for _prio, name in candidates if name not in NATIONAL_PROFILES]
    stacked = _staff_and_seat_profiles(user, member) if own else []
    return [*dict.fromkeys(n for n in [*own[:1], *stacked] if n not in exclude), *national]


def _staff_and_seat_profiles(user: str, member: str) -> list:
    """Staff and the best board-seat profile stack, whichever won the priority contest (#1969).

    Maintainer ruling on #1969 (2026-11-01), extending #1615: a staffer registered through an
    association-wide Team who holds ANY chapter board seat keeps Staff AND gets the seat's
    profile. Only the highest seat profile is added (as for any board member), and only
    the ONE staff profile the seatless path would pick (the first PRIORITY_STAFF candidate,
    same winner rule) is stacked. "Staff" here means a profile from a Team flagged
    ``is_association_wide`` (priority 75), NOT the profile literally named "Verenigingen
    Staff"; a member on any other team, or on none, is unchanged.
    """
    staff = [name for prio, name in get_team_profiles(user, member) if prio == PRIORITY_STAFF]
    seats = sorted(
        (item for item in get_board_member_profiles(user, member) if item[1] not in NATIONAL_PROFILES),
        key=lambda item: item[0],
        reverse=True,
    )
    if not staff or not seats:
        return []
    return [seats[0][1], staff[0]]


SYNC_GRANTED_FIELD = "custom_sync_granted_profiles"


def read_sync_granted_profiles(user: str):
    """The profiles the sync itself granted this user, or None when it never recorded any.

    The sync removes ONLY profiles named here. Inferring "ours" from a user's seat/team
    rows fails both ways: a deleted row loses the provenance (a withdrawn profile is kept),
    and a row anyone can create (a team lead's own team) makes a manual profile look
    derived. None (no record yet) is the bootstrap case, see sync_user_role_profile.
    """
    if not frappe.get_meta("User").has_field(SYNC_GRANTED_FIELD):
        return []
    raw = frappe.db.get_value("User", user, SYNC_GRANTED_FIELD)
    if not raw:
        return None
    try:
        return [str(name) for name in json.loads(raw)]
    except (TypeError, ValueError):
        return None


def record_sync_granted_profiles(user_doc, profiles) -> None:
    """Store ``profiles`` as sync-granted on an in-memory User doc (saved by the caller)."""
    if frappe.get_meta("User").has_field(SYNC_GRANTED_FIELD):
        user_doc.set(SYNC_GRANTED_FIELD, json.dumps(sorted(set(profiles))))


BUILTIN_PROFILES = frozenset(
    {PROFILE_MEMBER, PROFILE_VOLUNTEER, PROFILE_TEAM_LEADER, PROFILE_BOARD_MEMBER, *NATIONAL_PROFILES}
)


def record_requested_profile(user_doc, profile: str, keep_existing: bool = True) -> None:
    """Record a profile an Account Creation Request asked for, when it is a built-in one.

    A built-in profile is one the calculator derives, so it must be withdrawable once it
    stops being derived (the volunteer goes inactive, the seat ends); recording it as the
    sync's own keeps that. A genuinely custom profile is an explicit grant and stays out.
    """
    if profile not in BUILTIN_PROFILES:
        if not keep_existing:
            record_sync_granted_profiles(user_doc, [])
        return
    current = (read_sync_granted_profiles(user_doc.name) or []) if keep_existing else []
    record_sync_granted_profiles(user_doc, [*current, profile])


def get_board_member_profiles(user: str, member: str) -> list:
    """
    Get all role profiles from user's board positions.

    Returns:
        list: [(priority, profile_name), ...] for all board positions
    """
    profiles = []

    try:
        # Get volunteer record for this member
        volunteer = frappe.db.get_value("Volunteer", {"member": member}, "name")
        if not volunteer:
            frappe.logger().debug(f"No volunteer record found for member {member}")
            return profiles

        # Get all active board positions
        board_positions = get_live_seats({"volunteer": volunteer}, fields=["parent", "chapter_role"])

        for position in board_positions:
            # A seat on a deactivated Chapter Role confers no profile (#2958)
            if position.chapter_role and not frappe.db.get_value(
                "Chapter Role", position.chapter_role, "is_active"
            ):
                continue
            try:
                # Validate chapter exists
                if not frappe.db.exists("Chapter", position.parent):
                    frappe.log_error(
                        title="Role Profile: Missing Chapter",
                        message=f"Chapter {position.parent} not found for board member {volunteer}",
                    )
                    continue

                # Get cached chapter profile configuration
                chapter_config = _get_cached_chapter_profile_config(position.parent)

                # Check if chapter has role-specific profiles enabled
                if chapter_config["enable_specific"] and position.chapter_role:
                    # Look up role-specific profile
                    role_profile = chapter_config["specific_profiles"].get(position.chapter_role)

                    if role_profile and _refuses_national_mapping(position.parent, role_profile):
                        role_profile = None

                    if role_profile:
                        # Validate role profile exists
                        if not frappe.db.exists("Role Profile", role_profile):
                            frappe.log_error(
                                title="Role Profile: Missing Profile",
                                message=f"Role profile '{role_profile}' configured for {position.parent} role '{position.chapter_role}' does not exist",
                            )
                            # Fall through to default profile
                        else:
                            # Determine priority based on role name
                            priority = get_profile_priority_for_role(position.chapter_role, role_profile)
                            profiles.append((priority, role_profile))
                            continue

                # Fall back to default board role profile
                if chapter_config["default_profile"] and not _refuses_national_mapping(
                    position.parent, chapter_config["default_profile"]
                ):
                    # Validate default profile exists
                    if not frappe.db.exists("Role Profile", chapter_config["default_profile"]):
                        frappe.log_error(
                            title="Role Profile: Missing Profile",
                            message=f"Default role profile '{chapter_config['default_profile']}' for {position.parent} does not exist",
                        )
                        # Fall through to hardcoded default
                    else:
                        profiles.append((PRIORITY_BOARD_DEFAULT, chapter_config["default_profile"]))
                        continue

                # No explicit mapping: a seat on the national chapter's board is national (#1615)
                national = _national_board_profile(position.parent, position.chapter_role)
                if national and frappe.db.exists("Role Profile", national[1]):
                    profiles.append(national)
                    continue

                # Ultimate fallback to hardcoded default (validate it exists)
                if frappe.db.exists("Role Profile", PROFILE_BOARD_MEMBER):
                    profiles.append((PRIORITY_BOARD_DEFAULT, PROFILE_BOARD_MEMBER))
                else:
                    frappe.log_error(
                        title="Role Profile: Critical Configuration Error",
                        message=f"Hardcoded fallback profile '{PROFILE_BOARD_MEMBER}' does not exist - user {user} may lose board permissions",
                    )

            except NON_RESUMABLE_DB_ERRORS:
                raise
            except Exception as e:
                _reraise_failed_read(e)
                frappe.log_error(
                    title="Role Profile: Board Position Error",
                    message=f"Error processing board position {position.parent} for user {user}: {str(e)}\n{frappe.get_traceback()}",
                )
                # Continue processing other positions
                continue

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        _reraise_failed_read(e)
        frappe.log_error(
            title="Role Profile: Fatal Error",
            message=f"Fatal error getting board profiles for user {user}: {str(e)}\n{frappe.get_traceback()}",
        )

    return profiles


def _refuses_national_mapping(chapter_name: str, profile: str) -> bool:
    """True when a stored mapping hands a national profile to a chapter that is not national.

    The mapping guard only checks at save time, so a mapping stored while the chapter
    WAS the national one survives a change of national_board_chapter and would keep
    granting the national profile to that chapter's seat holders (#1660). Refuse it here.
    """
    if profile not in NATIONAL_PROFILES:
        return False
    national_chapter = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
    return not national_chapter or national_chapter != chapter_name


_NATIONAL_TREASURER_ROLE_NAMES = frozenset({"treasurer", "penningmeester"})


def _national_board_profile(chapter_name: str, chapter_role: str):
    """(priority, profile) a seat gets for sitting on the national chapter's board, else None.

    The treasurer seat is recognised by its exact Chapter Role name (Chapter Role has
    no treasurer flag). The substring keyword rule of get_profile_priority_for_role()
    is not used: it only orders profiles, and would hand the accounting profile to
    "Finance Officer" or "Controller" seats. Every other seat is a plain national
    board member.
    """
    national_chapter = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
    if not national_chapter or national_chapter != chapter_name:
        return None
    if (chapter_role or "").strip().casefold() in _NATIONAL_TREASURER_ROLE_NAMES:
        return (PRIORITY_SPECIAL_ACCOUNTING, NATIONAL_TREASURER_PROFILE)
    return (PRIORITY_BOARD_ROLE_SPECIFIC, NATIONAL_BOARD_MEMBER_PROFILE)


def get_team_profiles(user: str, member: str) -> list:
    """
    Get all role profiles from user's team leadership and memberships.

    Returns:
        list: [(priority, profile_name), ...] for all team positions
    """
    profiles = []

    try:
        # Get volunteer record for this member
        volunteer = frappe.db.get_value("Volunteer", {"member": member}, "name")

        # Check 1: Team leadership (team_lead field)
        teams_as_leader = frappe.db.get_all(
            "Team", filters={"team_lead": user, "status": "Active"}, fields=["name", "default_role_profile"]
        )

        for team in teams_as_leader:
            if team["default_role_profile"]:
                # Validate profile exists
                if not frappe.db.exists("Role Profile", team["default_role_profile"]):
                    frappe.log_error(
                        title="Role Profile: Missing Profile",
                        message=f"Default role profile '{team['default_role_profile']}' for team {team['name']} does not exist",
                    )
                else:
                    profiles.append((PRIORITY_TEAM_LEADER, team["default_role_profile"]))
            else:
                # Fallback to hardcoded default (validate it exists)
                if frappe.db.exists("Role Profile", PROFILE_TEAM_LEADER):
                    profiles.append((PRIORITY_TEAM_LEADER, PROFILE_TEAM_LEADER))
                else:
                    frappe.log_error(
                        title="Role Profile: Critical Configuration Error",
                        message=f"Hardcoded fallback profile '{PROFILE_TEAM_LEADER}' does not exist - user {user} may lose team leader permissions",
                    )

        # Check 2: Team memberships (may have role-specific profiles)
        if volunteer:
            team_memberships = frappe.db.get_all(
                "Team Member",
                filters={"volunteer": volunteer, "status": "Active"},
                fields=["parent", "team_role"],
            )

            for membership in team_memberships:
                try:
                    # Validate team exists
                    if not frappe.db.exists("Team", membership.parent):
                        frappe.log_error(
                            title="Role Profile: Missing Team",
                            message=f"Team {membership.parent} not found for team member {volunteer}",
                        )
                        continue

                    # Get cached team profile configuration
                    team_config = _get_cached_team_profile_config(membership.parent)

                    # Check if team has role-specific profiles enabled
                    if team_config["enable_specific"] and membership.team_role:
                        # Look up role-specific profile
                        role_profile = team_config["specific_profiles"].get(membership.team_role)

                        if role_profile:
                            # Validate role profile exists
                            if not frappe.db.exists("Role Profile", role_profile):
                                frappe.log_error(
                                    title="Role Profile: Missing Profile",
                                    message=f"Role profile '{role_profile}' configured for {membership.parent} role '{membership.team_role}' does not exist",
                                )
                                # Fall through to default
                            else:
                                # Association-wide teams get higher priority
                                priority = (
                                    PRIORITY_STAFF
                                    if team_config.get("is_association_wide")
                                    else PRIORITY_TEAM_ROLE_SPECIFIC
                                )
                                profiles.append((priority, role_profile))
                                continue

                    # Fall back to default team role profile (if not already team leader)
                    # Don't double-count if user is both leader and member
                    team_leader_names = {t["name"] for t in teams_as_leader}
                    if membership.parent not in team_leader_names:
                        if team_config["default_profile"]:
                            # Validate profile exists
                            if frappe.db.exists("Role Profile", team_config["default_profile"]):
                                priority = (
                                    PRIORITY_STAFF
                                    if team_config.get("is_association_wide")
                                    else PRIORITY_TEAM_ROLE_SPECIFIC
                                )
                                profiles.append((priority, team_config["default_profile"]))
                            else:
                                frappe.log_error(
                                    title="Role Profile: Missing Profile",
                                    message=f"Default role profile '{team_config['default_profile']}' for team {membership.parent} does not exist",
                                )

                except NON_RESUMABLE_DB_ERRORS:
                    raise
                except Exception as e:
                    _reraise_failed_read(e)
                    frappe.log_error(
                        title="Role Profile: Team Membership Error",
                        message=f"Error processing team membership {membership.parent} for user {user}: {str(e)}\n{frappe.get_traceback()}",
                    )
                    # Continue processing other memberships
                    continue

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        _reraise_failed_read(e)
        frappe.log_error(
            title="Role Profile: Fatal Error",
            message=f"Fatal error getting team profiles for user {user}: {str(e)}\n{frappe.get_traceback()}",
        )

    return profiles


def get_profile_priority_for_role(role_name: str, profile_name: str) -> int:
    """
    Determine priority for a role based on role name and profile.

    Special accounting roles (Treasurer, Auditor, financial positions) get highest priority.

    Supports both English and Dutch keywords for maximum compatibility.

    Args:
        role_name: Board or team role name
        profile_name: Configured role profile

    Returns:
        int: Priority level
    """
    # Check for special accounting roles
    role_lower = role_name.lower() if role_name else ""
    profile_lower = profile_name.lower() if profile_name else ""

    # Dutch accounting keywords
    dutch_accounting_keywords = [
        "penningmeester",  # treasurer
        "boekhouding",  # accounting
        "financiën",  # finances
        "financieel",  # financial
        "financieel beheerder",  # financial controller
    ]

    # English accounting keywords
    english_accounting_keywords = [
        "treasurer",
        "accounting",
        "finance",
        "financial",
        "comptroller",
        "controller",
    ]

    # Check role name for accounting keywords
    if any(keyword in role_lower for keyword in dutch_accounting_keywords + english_accounting_keywords):
        return PRIORITY_SPECIAL_ACCOUNTING

    # Check profile name for accounting keywords
    if any(keyword in profile_lower for keyword in dutch_accounting_keywords + english_accounting_keywords):
        return PRIORITY_SPECIAL_ACCOUNTING

    # Default to board role specific priority
    return PRIORITY_BOARD_ROLE_SPECIFIC


def is_active_board_member(user: str, member: str) -> bool:
    """Check if user is on any active chapter board"""
    try:
        # Get volunteer record for this member
        volunteer = frappe.db.get_value("Volunteer", {"member": member}, "name")
        if not volunteer:
            return False

        # Check for active board memberships
        return count_live_seats(volunteer) > 0

    except Exception as e:
        frappe.logger().warning(f"Error checking board membership for {user}: {str(e)}")
        return False


def is_team_leader(user: str, member: str) -> bool:
    """Check if user is a team leader"""
    try:
        # Check if user is team_lead in any active team
        # Note: team_lead field links directly to User, not Volunteer
        team_leader_positions = frappe.db.count("Team", filters={"team_lead": user, "status": "Active"})

        return team_leader_positions > 0

    except Exception as e:
        frappe.logger().warning(f"Error checking team leadership for {user}: {str(e)}")
        return False


def is_active_volunteer(user: str, member: str) -> bool:
    """Check if user has an active volunteer record"""
    try:
        volunteer = frappe.db.get_value(
            "Volunteer", {"member": member, "status": ["in", ["Active", "Onboarding"]]}, "name"
        )
        return bool(volunteer)

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        _reraise_failed_read(e)
        frappe.logger().warning(f"Error checking volunteer status for {user}: {str(e)}")
        return False


def _ensure_employee_for_profile(user: str, role_profile_name: str) -> None:
    """Create a minimal Employee record if the target profile requires the Employee role.

    ERPNext's ``validate_employee_role()`` hook (User.validate) strips Employee
    and Employee Self Service roles when no Employee record exists for the user.
    This silently undoes role profile assignments for profiles that include
    those roles (e.g. Roles.VERENIGINGEN_STAFF, "Vereinigingen Chapter Board Member").

    This function is called from ``sync_user_role_profile()`` *before*
    ``user_doc.save()`` so the Employee exists by the time the hook fires.

    Args:
        user: User email/ID
        role_profile_name: Target role profile about to be set
    """
    if not role_profile_name:
        return

    # Check if the target profile includes the Employee role
    try:
        profile_roles = {r.role for r in frappe.get_cached_doc("Role Profile", role_profile_name).roles}
    except frappe.DoesNotExistError:
        return

    if "Employee" not in profile_roles:
        return

    # Check if Employee already exists for this user
    if frappe.db.exists("Employee", {"user_id": user}):
        return

    # Get member info for the Employee record. Pull birth_date and gender too:
    # ERPNext's Employee.update_user() hook propagates emp.gender / emp.date_of_birth
    # back onto the linked User, so if the Member has real values we MUST pass
    # them through - otherwise the stub overwrites them with placeholders.
    member = frappe.db.get_value(
        "Member", {"user": user}, ["first_name", "last_name", "birth_date", "gender"], as_dict=True
    )
    if not member:
        frappe.logger().warning("Cannot create Employee for %s: no linked Member record", user)
        return

    # Get company from Vereinigingen Settings
    company = frappe.db.get_single_value("Verenigingen Settings", "company")
    if not company:
        frappe.logger().warning(
            "Cannot create Employee for %s: no company configured in Verenigingen Settings",
            user,
        )
        return

    try:
        emp = frappe.new_doc("Employee")
        emp.first_name = member.first_name
        emp.last_name = member.last_name or ""
        emp.employee_name = f"{member.first_name} {member.last_name or ''}".strip()
        emp.company = company
        emp.user_id = user
        emp.status = "Active"
        emp.date_of_joining = frappe.utils.today()
        # gender and date_of_birth are ERPNext-mandatory on Employee, AND
        # Employee.update_user() propagates them onto the linked User, so
        # we prefer the Member's real values and only fall back to placeholders
        # if missing. Placeholders match account_creation_manager.py's Phase 1
        # path - "Prefer not to say" is a Frappe-seeded gender on every install.
        emp.gender = member.get("gender") or _STUB_EMPLOYEE_GENDER
        emp.date_of_birth = member.get("birth_date") or _STUB_EMPLOYEE_DOB
        # ERPNext's Employee.on_update auto-creates a User Permission record
        # restricting the user to their own Employee record when this is 1
        # (the default). For role-profile stubs we don't want that - the
        # Phase 1 Employee insert in account_creation_manager sets this to 0
        # for the same reason. See comment there for the deeper rationale
        # (Verenigingen Staff/Admin lack User Permission create perm anyway).
        emp.create_user_permission = 0
        # Security: System-initiated Employee creation for role profile compatibility
        emp.insert(ignore_permissions=True)
        frappe.logger().info(
            "Created Employee %s for user %s (required by profile '%s')",
            emp.name,
            user,
            role_profile_name,
        )
    except frappe.DuplicateEntryError:
        # Concurrent sync created the Employee between our check and insert
        frappe.logger().debug("Employee for %s already exists (concurrent creation)", user)
    except NON_RESUMABLE_DB_ERRORS:
        # #1888: after a 1213 the transaction is gone and the user.save() that follows
        # would run on a fresh one; after a 1205 it is still live but half-applied (only
        # the failed statement was rolled back). Either way the unit of work is abandoned.
        raise
    except Exception as e:
        # Surfaces as an error log entry, not just a logger line: when this
        # stub insert fails, the board member loses their Employee-bearing
        # role profile silently (the role-strip is then no longer prevented).
        frappe.logger().error("Failed to create Employee for %s: %s", user, str(e))
        frappe.log_error(
            message=f"Failed to create Employee stub for user {user} (profile {role_profile_name!r}): {e}",
            title="Role Profile Sync: Employee Stub Failed",
        )


def calculate_all_user_role_profiles(user: str) -> list[tuple[int, str]]:
    """Return the full list of applicable role profiles sorted by priority (descending).

    Unlike ``calculate_user_role_profile()`` which returns only the highest-priority
    profile, this returns all candidates. Useful for debugging and for future v16
    multi-profile support.

    Args:
        user: User email/ID

    Returns:
        List of (priority, profile_name) tuples sorted highest-priority first.
        Empty list if user is not a member.
    """
    if not user or user == "Guest":
        return []

    member = frappe.db.get_value("Member", {"user": user}, "name")
    if not member:
        return []

    profiles = []

    board_profiles = get_board_member_profiles(user, member)
    profiles.extend(board_profiles)

    team_profiles = get_team_profiles(user, member)
    profiles.extend(team_profiles)

    if is_active_volunteer(user, member):
        profiles.append((PRIORITY_VOLUNTEER, PROFILE_VOLUNTEER))

    profiles.append((PRIORITY_MEMBER, PROFILE_MEMBER))

    profiles.sort(key=lambda x: x[0], reverse=True)
    return profiles


def _has_multi_profile_support() -> bool:
    """Check if User doctype supports multiple role profiles (v16 indicator).

    Frappe v16 adds a ``role_profiles`` child table to User, allowing
    multiple profiles simultaneously. This function detects that capability.
    """
    meta = frappe.get_meta("User")
    return meta.has_field("role_profiles")


def get_user_role_profiles(user_name: str) -> list[str]:
    """Return all role profile names attached to a user, version-agnostic.

    In Frappe v15 the User has a single ``role_profile_name`` Link field.
    In v16 the field is deprecated; profiles live in a ``role_profiles``
    child table and can accumulate. Reading either directly forces every
    caller to branch on the Frappe version - this helper hides that.
    """
    if _has_multi_profile_support():
        return frappe.get_all(
            "User Role Profile",
            filters={"parent": user_name, "parenttype": "User"},
            pluck="role_profile",
        )
    single = frappe.db.get_value("User", user_name, "role_profile_name")
    return [single] if single else []


def get_users_holding_profiles(profiles: list[str], user: str | None = None) -> list[str]:
    """Names of users holding ANY of ``profiles``, in any position (#2433).

    ``User.role_profile_name`` mirrors only a user's FIRST profile, so filtering on it
    skips everyone whose qualifying profile is stacked behind another. Under
    multi-profile support the ``role_profiles`` child table is the source of truth;
    the deprecated column is kept as a union for rows written before it was a mirror.
    With ``user``, only that user is looked at (a live read of both sources, no cache).
    """
    user_filter = {"name": user} if user else {}
    holders = set(
        frappe.get_all("User", filters={"role_profile_name": ["in", profiles], **user_filter}, pluck="name")
    )
    if _has_multi_profile_support():
        row_filter = {"parent": user} if user else {}
        holders.update(
            frappe.get_all(
                "User Role Profile",
                filters={"role_profile": ["in", profiles], "parenttype": "User", **row_filter},
                pluck="parent",
            )
        )
    return sorted(holders)


@in_system_role_flow
def sync_user_role_profile(
    user: str,
    dry_run: bool = False,
    allow_disabled: bool = False,
    withdraw: tuple = (),
    nightly: bool = False,
    strict_reads: bool = False,
    grant_admin_profiles: tuple = (),
) -> dict:
    """
    Calculate and apply the correct role profile to a user.

    Args:
        user: User email/ID
        dry_run: If True, only calculate but don't apply changes
        allow_disabled: If True, sync a disabled user too (see #692). Only
            withdraws/downgrades a profile -- it never calls
            _ensure_employee_for_profile(), whether the account is enabled or not,
            so it cannot grant an Employee-requiring profile to a disabled account (that
            creation is what forces the account back on, see the note below). Callers that
            pass this must be downgrading access (e.g. a termination pipeline),
            not restoring it.
        withdraw: Profiles a caller must revoke although the sync did not grant them
            (a MijnRood direct grant). Internal callers should not need it: the sync
            removes the profiles it recorded as its own and no longer derives.
        grant_admin_profiles: Names of derived profiles that carry System Manager or Verenigingen
            Administrator and are applied although the account does not hold those roles yet. Passed only
            by the single-account recalculation an administrator confirms
            (``recalculate_user_role_profile``); every other route holds such a profile back and tells
            the administrators (admin_profile_hold).
        nightly: Conservative mode for the scheduled sweep (#1676). (1) A user with no
            sync-granted record loses nothing: only missing derived profiles are added
            and the record is written. (2) Roles held directly, i.e. supplied by none of
            the user's old profiles, are kept across the save (User.validate otherwise
            resets roles to the profiles' roles). (2) is no longer nightly-only: the
            event-driven callers keep directly held roles too (#3269, maintainer ruling).
        strict_reads: A team or seat that cannot be read makes the sync fail, instead of
            counting as "none" (#4821).

    A sync that fails is rolled back to its own savepoint in every mode (#4821), so no
    half-written user is left. A deadlock/timeout is re-raised instead: see Raises.

    Raises:
        frappe.QueryDeadlockError, frappe.QueryTimeoutError: always (#1888). After a 1213
            MariaDB has already rolled the transaction back, so returning success=False
            would let the caller's save carry on without the role-profile write. Every
            other exception is logged and returned as success=False.

    Returns:
        dict: {
            "success": bool,
            "user": str,
            "old_profile": str,
            "new_profile": str,
            "changed": bool,
            "profiles_added": list, "profiles_removed": list,
            "held_profiles": list,
            "message": str
        }
    """
    # Own name per call: a nested sync (Employee insert, User hooks) must not replace this savepoint
    savepoint = f"role_profile_sync_{frappe.generate_hash(length=8)}"
    frappe.db.savepoint(savepoint)
    try:
        if not frappe.db.exists("User", user):
            return {"success": False, "error": f"User {user} not found", "user": user}

        # Administrator and Guest are never governed by a role profile: frappe's
        # User.populate_role_profile_roles() empties role_profiles for STANDARD_USERS, so
        # the write is discarded. What was NOT discarded was the Employee that
        # _ensure_employee_for_profile() inserts first when the account is linked to a
        # Member holding a profile with the Employee role (#694). Every caller reaches
        # this function, so the guard lives here rather than in each of them.
        if user in frappe.STANDARD_USERS:
            return {
                "success": True,
                "user": user,
                "changed": False,
                "skipped": "standard_user",
                "message": f"Skipped: {user} is a standard user",
            }

        # A disabled account is normally never synced: doing so can silently
        # re-enable it.
        #
        # _ensure_employee_for_profile() below creates an Employee with status
        # "Active", and ERPNext's Employee.validate_for_enabled_user_id()
        # (erpnext/setup/doctype/employee/employee.py) keeps Employee status and
        # User.enabled in lockstep:
        #     if self.status != "Active" and enabled or self.status == "Active" and enabled == 0:
        #         frappe.db.set_value("User", self.user_id, "enabled", not enabled)
        # so an Active Employee pointing at a disabled User force-enables that User.
        #
        # Seating a board member reaches exactly this path now that Chapter.on_update
        # drains the deferred profile syncs, which means seating someone — or any
        # later chapter save touching an already-seated member — would resurrect a
        # deliberately disabled account. A disabled user has no permissions to
        # govern, so there is nothing to sync and nothing lost by skipping.
        #
        # allow_disabled=True (#692) opts out of the skip for a termination
        # pipeline that disables the account before it withdraws the volunteer
        # role profile -- otherwise the disabled account is left holding
        # "Verenigingen Volunteer" indefinitely. It is still safe: below, the
        # Employee-creating call is gated on the user being enabled, so this
        # path can only ever downgrade role_profiles, never provision the
        # Employee record that would force the account back on.
        user_enabled = frappe.db.get_value("User", user, "enabled")
        if not user_enabled and not allow_disabled:
            return {
                "success": True,
                "user": user,
                "changed": False,
                "skipped": "user_disabled",
                "message": f"Skipped: user {user} is disabled",
            }

        # Get current profile. role_profile_name is deprecated/cleared in v16, so read
        # from the canonical store (role_profiles child table on v16, the Link on v15).
        user_doc = frappe.get_doc("User", user)
        existing_profiles = get_user_role_profiles(user)
        old_profile = user_doc.role_profile_name or (existing_profiles[0] if existing_profiles else None)

        # Calculate correct profile. new_profile is the headline (it drives the module
        # profile); new_profiles is what the user actually holds: their own profile
        # plus any national seat profiles added on top (#1615).
        with restored_flags(STRICT_READS_FLAG):
            frappe.flags[STRICT_READS_FLAG] = strict_reads
            new_profile = calculate_user_role_profile(user)
            new_profiles = calculate_user_role_profile_set(user) if new_profile else []

        if new_profile is None:
            if not dry_run and user_enabled:
                settle_held_todos(user, set(), set(existing_profiles))
            return {
                "success": False,
                "error": "User is not a member",
                "user": user,
                # No Member exists for this user, so the calculator derives nothing: there is no
                # seat to withdraw and withdraw_access_sync treats this as done. A failing lookup
                # raises instead and arrives through _sync_failed.
                "old_profile": old_profile,
            }

        # Administrator profiles are applied only on an administrator's say-so (admin_profile_hold).
        new_profile, new_profiles, held = _without_held_admin_profiles(
            user, new_profile, new_profiles, existing_profiles, old_profile, grant_admin_profiles
        )
        derived_now = set(new_profiles) | set(held)

        # Get corresponding module profile. Skip if the linked Module Profile
        # record doesn't exist on this site - the role profile is the primary
        # mapping, module profile is a refinement. Failing the whole sync over
        # a missing module profile (which can happen on fresh CI sites that
        # haven't seeded the records) silently leaves the user on the wrong
        # role profile - exactly the v15 CI failure mode this PR chased.
        new_module_profile = ROLE_MODULE_MAPPING.get(new_profile)
        if new_module_profile and not frappe.db.exists("Module Profile", new_module_profile):
            frappe.logger().warning(
                f"Module Profile {new_module_profile!r} not found - "
                f"skipping module_profile update for {user}; role_profile_name still applied."
            )
            new_module_profile = None
        old_module_profile = user_doc.module_profile

        # Check if change needed
        if _has_multi_profile_support():
            # Non-destructive: remove ONLY profiles this sync recorded as its own and no
            # longer derives; never touch one it did not grant (manual admin profiles, HR,
            # System Administrator...). A profile the user already held is not recorded
            # as ours when it is derived, so it stays theirs.
            derived = list(new_profiles)
            recorded = read_sync_granted_profiles(user)
            if recorded is None and nightly:
                # No record: nothing is provably ours, so nothing is withdrawn (maintainer ruling on #1676).
                recorded = []
            elif recorded is None:
                # Bootstrap (no record yet, e.g. data from before the record existed): only
                # a currently-derived profile the user holds counts as ours. A manual
                # profile that coincides with a derived one is indistinguishable here.
                currently_derived = {name for _prio, name in calculate_all_user_role_profiles(user)}
                # The built-in seat/team profiles also count: a legacy user who left a board or
                # the volunteers would otherwise keep a stale one for ever (#692 revocation).
                currently_derived |= BUILTIN_PROFILES
                recorded = [name for name in existing_profiles if name in currently_derived]
            removable = (set(recorded) - set(derived)) | set(withdraw)
            kept = [name for name in existing_profiles if name not in removable]
            added = [name for name in derived if name not in kept]
            profiles_added = added
            profiles_removed = [name for name in existing_profiles if name in removable]
            new_profiles = kept + added
            granted_now = [name for name in new_profiles if name in added or name in recorded]
            # None (never recorded) counts as a change even when the new record is empty, so an
            # explicit "[]" is written and the bootstrap rule runs once, not for ever.
            stored = read_sync_granted_profiles(user)
            # Nightly, a record-less user the job adds nothing to stays record-less: a record
            # (even "[]") would switch off the event path's bootstrap withdrawal for them.
            keep_recordless = nightly and stored is None and not added
            marker_changed = (
                frappe.get_meta("User").has_field(SYNC_GRANTED_FIELD)
                and not keep_recordless
                and (stored is None or sorted(set(granted_now)) != sorted(set(stored)))
            )
            role_changed = set(existing_profiles) != set(new_profiles)
        else:
            marker_changed = False
            keep_recordless = False
            derived = [new_profile]
            role_changed = old_profile != new_profile
            profiles_added = [new_profile] if role_changed and new_profile else []
            profiles_removed = [old_profile] if role_changed and old_profile else []
        module_changed = new_module_profile is not None and old_module_profile != new_module_profile
        changed = role_changed or module_changed

        if changed and not dry_run:
            # Both modes keep roles no CURRENT profile supplies (#3269): a role only a profile
            # the user is losing supplied is not direct, so it is still withdrawn.
            direct_roles = _direct_roles(user, existing_profiles)
            # TODO: When Frappe v16 lands with multi-profile support,
            # use calculate_all_user_role_profiles() + _has_multi_profile_support()
            # to assign all applicable profiles instead of just the highest.

            # Ensure Employee record exists before saving User, otherwise
            # ERPNext's validate_employee_role() hook strips Employee/ESS roles.
            #
            # Only do this for an enabled user: _ensure_employee_for_profile()
            # creates an Employee with status "Active", and inserting it while
            # the User is disabled is exactly what forces the account back on
            # (see the docstring above) -- so a disabled/allow_disabled sync
            # must never reach it. The new profile's Employee-only roles are
            # then silently stripped by ERPNext's own validate_employee_role()
            # hook instead, which is the safe outcome for a disabled account.
            # Nor may a withdrawal on an enabled account reach it (allow_disabled):
            # it would give somebody who is leaving a new, Active Employee (#4821).
            if role_changed and user_enabled and not allow_disabled:
                for profile in derived:
                    _ensure_employee_for_profile(user, profile)
                # Inserting Employee triggers ERPNext hooks that modify the
                # User doc (notably adding the Employee role). Without a
                # reload, the next save raises TimestampMismatchError ("has
                # been modified after you have opened it") and silently fails
                # the entire profile sync.
                user_doc.reload()

            # Apply the changes.
            # Frappe v16 deprecated the single role_profile_name Link: profiles live in
            # the role_profiles child table and setting role_profile_name alone is a no-op
            # (User.move_role_profile_name_to_role_profiles discards it when the child
            # table is empty). Write the canonical store directly under multi-profile
            # support; keep the legacy field for v15 sites.
            if role_changed:
                if _has_multi_profile_support():
                    user_doc.set("role_profiles", [{"role_profile": name} for name in new_profiles])
                user_doc.role_profile_name = (
                    new_profiles[0] if new_profiles else (new_profile if not held else None)
                )
            if module_changed:
                user_doc.module_profile = new_module_profile
            if _has_multi_profile_support() and not keep_recordless:
                record_sync_granted_profiles(user_doc, granted_now)

            # Security: ignore_permissions: the profiles written are derived by this function from
            # organisational records (seats, teams, volunteer status), never taken from
            # the caller, and the caller is often an actor with no User write access, e.g.
            # a National Board Member seating a new volunteer (#1615). Without it the sync
            # raised PermissionError, was swallowed, and the new seat holder got no profile.
            user_doc.save(ignore_permissions=True)
            _restore_direct_roles(user, direct_roles)

            log_msg = f"Updated profiles for {user}:"
            if role_changed:
                log_msg += f" role: {old_profile} → {new_profile}"
            if module_changed:
                log_msg += f" module: {old_module_profile} → {new_module_profile}"
            frappe.logger().info(log_msg)

            # Create audit log entry
            _create_profile_change_audit_log(
                user=user,
                old_profile=old_profile,
                new_profile=new_profile,
                old_module=old_module_profile,
                new_module=new_module_profile,
            )

        if held and not dry_run and user_enabled:
            report_held_profiles(user, held, nightly=nightly)
        if not dry_run and user_enabled:
            settle_held_todos(user, derived_now, set(get_user_role_profiles(user)))

        if marker_changed and not changed and not dry_run:
            # Only the record moved (first sync of this user): no hooks, no profile change.
            frappe.db.set_value(
                "User", user, SYNC_GRANTED_FIELD, json.dumps(sorted(set(granted_now))), update_modified=False
            )

        return {
            "success": True,
            "user": user,
            "old_profile": old_profile,
            "new_profile": new_profile,
            "old_module_profile": old_module_profile,
            "new_module_profile": new_module_profile,
            "changed": changed,
            "profiles_added": profiles_added,
            "profiles_removed": profiles_removed,
            "role_changed": role_changed,
            "module_changed": module_changed,
            "held_profiles": held,
            "message": (
                f"Profile {'would change' if dry_run and changed else 'changed' if changed else 'unchanged'}: role={old_profile}→{new_profile}, module={old_module_profile}→{new_module_profile}"
                if changed
                else f"Profiles correct: role={new_profile}, module={new_module_profile}"
            ),
        }

    except NON_RESUMABLE_DB_ERRORS:
        # Every caller, event-driven or nightly (#1888): the server has discarded the
        # transaction, so the unit of work must be abandoned, not logged and resumed.
        frappe.clear_cache(user=user)  # the save that is undone may have put its roles there
        raise
    except Exception as e:
        frappe.clear_cache(user=user)  # as above
        reraise_if_job_timeout(e)
        rollback_to_savepoint(savepoint)
        return _sync_failed(user, e)


def _without_held_admin_profiles(user, new_profile, new_profiles, existing_profiles, old_profile, grant=()):
    """(headline, profiles, held): the derived profiles without those the administrator rule holds back.

    Only a profile the user does not hold yet is judged, so existing holders and removals are
    untouched. A held profile is replaced by the next best candidate, so the rest is applied as usual.
    """
    if not _has_multi_profile_support():
        held = held_admin_profiles(user, [new_profile] if new_profile != old_profile else [], grant)
        return (old_profile or PROFILE_MEMBER if held else new_profile), new_profiles, held
    held = []
    while newly := held_admin_profiles(
        user, [n for n in new_profiles if n not in existing_profiles + held], grant
    ):
        held += newly
        new_profiles = calculate_user_role_profile_set(user, exclude=held)
    if held:
        new_profile = new_profiles[0] if new_profiles else PROFILE_MEMBER
    return new_profile, new_profiles, held


def _sync_failed(user: str, e: Exception) -> dict:
    # Surface as Error Log too: the warning-only path lost us a
    # TimestampMismatchError regression for weeks (issue surfaced 2026-04-19
    # when the customer_group bug stopped masking it). Callers
    # (auto_sync_on_role_change, ACR's _sync_role_profile) also swallow
    # ordinary errors, so this is the last reachable point before silent
    # absorption. A 1213/1205 never gets here: it is re-raised (#1888).
    frappe.logger().error(f"Error syncing role profile for {user}: {str(e)}")
    frappe.log_error(
        message=f"Error syncing role profile for {user}: {e}",
        title="Role Profile Sync Failed",
    )
    return {"success": False, "error": str(e), "user": user, "failed": True}


def _direct_roles(user: str, old_profiles: list) -> list:
    """Roles the user holds that none of their current profiles supplies."""
    supplied = set()
    for profile in old_profiles:
        if frappe.db.exists("Role Profile", profile):
            supplied.update(r.role for r in frappe.get_cached_doc("Role Profile", profile).roles)
    held = frappe.get_all("Has Role", filters={"parent": user, "parenttype": "User"}, pluck="role")
    return [role for role in held if role not in supplied]


def _restore_direct_roles(user: str, roles: list) -> None:
    """Re-add roles User.save() dropped; written as rows, since another save would drop them again."""
    held = set(frappe.get_all("Has Role", filters={"parent": user, "parenttype": "User"}, pluck="role"))
    missing = [role for role in roles if role not in held]
    if not missing:
        return
    user_doc = frappe.get_doc("User", user)
    next_idx = len(user_doc.roles) + 1
    for offset, role in enumerate(missing):
        row = frappe.new_doc("Has Role", parent_doc=user_doc, parentfield="roles")
        row.role = role
        row.idx = next_idx + offset
        row.db_insert()
    frappe.clear_cache(user=user)


def resync_chapter_seat_holders(chapter_name: str) -> list:
    """Recalculate the role profiles of everyone holding an active seat on a chapter's board.

    Returns the users that could not be synced; an ordinary failure never stops the rest.
    A deadlock/lock-wait (1213/1205) does: it propagates (#1888), so a caller such as the
    Verenigingen Settings save is aborted rather than left on a discarded transaction.
    """
    seats = frappe.db.get_all(
        "Chapter Board Member", filters={"parent": chapter_name, "is_active": 1}, pluck="volunteer"
    )
    failed = []
    for volunteer in set(seats):
        member = frappe.db.get_value("Volunteer", volunteer, "member")
        user = frappe.db.get_value("Member", member, "user") if member else None
        if not user:
            continue
        result = sync_user_role_profile(user)
        if not result.get("success"):
            failed.append(user)
    return failed


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def recalculate_user_role_profile(
    user: str, dry_run: bool = False, grant_profiles: str | list | None = None, member: str | None = None
):
    """
    API endpoint to manually recalculate and sync a user's role profile.

    Use this when:
    - User's profile seems incorrect
    - After bulk role changes
    - For debugging/verification

    Args:
        user: User email/ID
        dry_run: If True, only show what would change without applying. For an administrator the
            answer also lists, per administrator profile that would be given, the roles it carries,
            where it comes from and the Member record behind the account (``admin_profiles``).
        grant_profiles: The administrator profiles to give: the ones the dry run showed (a list, or a
            JSON list). Without it no administrator profile is given. Refused, changing nothing, when one
            is no longer derived for this account.
        member: The Member record the dry run showed for this account (``member`` in its answer). Required
            with ``grant_profiles``: refused, changing nothing, when the account now belongs to another
            Member record, so what is given is what was shown.

    Returns:
        dict: Result with old_profile, new_profile, changed, etc. and ``feedback`` (indicator, message).
    """
    # Judged on the real session user here, never a request value; a non-administrator names nothing.
    administrator = acting_person_is_administrator()
    if dry_run:
        return _preview(user, administrator)
    named = _named_profiles(grant_profiles) if administrator else []
    _refuse_another_member_than_shown(user, named, member)
    _refuse_profiles_no_longer_derived(user, named)
    result = sync_user_role_profile(user, grant_admin_profiles=tuple(named))
    result["feedback"] = outcome_feedback(result)
    return result


def _named_profiles(grant_profiles) -> list:
    if isinstance(grant_profiles, str):
        grant_profiles = frappe.parse_json(grant_profiles) if grant_profiles.strip() else []
    return [name for name in dict.fromkeys(grant_profiles or []) if isinstance(name, str)]


def _refuse_another_member_than_shown(user: str, named: list, member: str | None) -> None:
    """Refuse, changing nothing, when profiles are named for another Member record than the account has now."""
    if named and (member or None) != member_facts(user=user, markup=False)["member"]:
        frappe.throw(
            _(
                "The account {0} now belongs to another member record than the one that was shown, so nothing was given. Open the form again to see what applies."
            ).format(escape_html(user))
        )


def _dry_run_held(user: str) -> tuple:
    """(plain dry run, the administrator profiles it would hold back)."""
    plain = sync_user_role_profile(user, dry_run=True)
    return plain, list(plain.get("held_profiles") or [])


def _refuse_profiles_no_longer_derived(user: str, named: list) -> None:
    """Refuse, changing nothing, when a named profile is neither derived for this account now nor one the
    sync would hold back for it."""
    if not named:
        return
    derived = calculate_user_role_profile_set(user) if frappe.db.exists("User", user) else []
    offered = set(derived) | set(_dry_run_held(user)[1])
    gone = [name for name in named if name not in offered]
    if gone:
        frappe.throw(
            _(
                "{0} no longer applies to {1}, so nothing was given. Open the form again to see what applies."
            ).format(escape_html(", ".join(gone)), escape_html(user))
        )


def _preview(user: str, administrator: bool) -> dict:
    """The dry run. For an administrator it assumes every administrator profile the sync would hold back is
    confirmed, so the answer shows what the confirmation would give."""
    plain, candidates = _dry_run_held(user)
    if not administrator:
        return plain
    result = (
        sync_user_role_profile(user, dry_run=True, grant_admin_profiles=tuple(candidates))
        if candidates
        else plain
    )
    added = result.get("profiles_added") or []
    removed = result.get("profiles_removed") or []
    shown = [name for name in candidates if name in added]
    result["admin_profiles"] = [held_profile_details(user, name) for name in shown]
    result["member"] = member_facts(user=user, markup=False)["member"]
    result["admin_roles"] = {
        "added": sorted({role for item in result["admin_profiles"] for role in item["roles"]}),
        "removed": sorted(_administrator_roles_of(removed)),
    }
    result["warnings"] = sorted({item["warning"] for item in result["admin_profiles"] if item["warning"]})
    result["feedback"] = outcome_feedback(result)
    return result


def _administrator_roles_of(profiles: list) -> set:
    return {role for name in profiles for role in carried_admin_roles(name)}


def sync_role_profiles_for_users(users: list, dry_run: bool = False, nightly: bool = False) -> dict:
    """Run sync_user_role_profile over ``users``; one user's failure never stops the run.

    Plain (non-whitelisted) so the scheduler can call it without going through
    high_security_api. sync_user_role_profile catches its own failures (one Error Log
    row each) and returns success=False, which is counted here; with ``nightly`` it
    also rolls the failed user's partial writes back. A deadlock/timeout (1213/1205) is
    re-raised for every caller, nightly or not (#1888), and stops the run.
    """
    results = {
        "total": len(users),
        "changed": 0,
        "unchanged": 0,
        "errors": 0,
        "changes": [],
        "errors_list": [],
    }
    for user in users:
        result = sync_user_role_profile(user, dry_run=dry_run, nightly=nightly)

        if result.get("success"):
            if result.get("changed"):
                results["changed"] += 1
                results["changes"].append(
                    {
                        "user": user,
                        "old_role": result.get("old_profile"),
                        "new_role": result.get("new_profile"),
                        "old_module": result.get("old_module_profile"),
                        "new_module": result.get("new_module_profile"),
                        "role_changed": result.get("role_changed"),
                        "module_changed": result.get("module_changed"),
                    }
                )
            else:
                results["unchanged"] += 1
        else:
            results["errors"] += 1
            results["errors_list"].append({"user": user, "error": result.get("error")})
    return results


def get_nightly_sync_users() -> list:
    """Enabled users linked to a Member: the only users the calculator can derive a profile for.

    A user with no Member makes sync_user_role_profile return "not a member" and is
    left alone, so listing them would only be counted as errors. Administrator and Guest
    are never listed (standard users). Profile held is NOT a filter: users with no
    profile, or an admin/national one, are covered, which the bulk endpoint's 4-profile
    default is not.
    """
    linked = frappe.get_all("Member", filters={"user": ["is", "set"]}, pluck="user")
    linked = [u for u in linked if u not in ("Administrator", "Guest")]
    if not linked:
        return []
    return frappe.get_all(
        "User",
        filters={"name": ["in", list(set(linked))], "enabled": 1},
        pluck="name",
    )


def nightly_role_profile_sync() -> dict:
    """Scheduled (daily_long): apply the calculator to every enabled member-user (#1676).

    Corrects drift when no event touched a user: a missed event, or a swallowed sync
    failure. Writes through frappe's request-level commit like other scheduler jobs;
    no commit here.
    """
    users = get_nightly_sync_users()
    results = sync_role_profiles_for_users(users, dry_run=False, nightly=True)
    print(
        f"Nightly role profile sync: total={results['total']} changed={results['changed']} "
        f"unchanged={results['unchanged']} errors={results['errors']}"
    )
    return results


_DEFAULT_SYNC_PROFILES = [PROFILE_MEMBER, PROFILE_VOLUNTEER, PROFILE_TEAM_LEADER, PROFILE_BOARD_MEMBER]


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
@staff_only_global_operation
def bulk_recalculate_role_profiles(filters: dict = None, dry_run: bool = True):
    """
    Recalculate role profiles for multiple users.

    Args:
        filters: Optional filters for User doctype
        dry_run: If True, only show what would change (default: True for safety)

    Returns:
        dict: Summary with counts and list of changes
    """
    try:
        # Default to users with verenigingen role profiles
        if not filters:
            filters = {"name": ["in", get_users_holding_profiles(_DEFAULT_SYNC_PROFILES)]}

        results = sync_role_profiles_for_users(
            frappe.get_all("User", filters=filters, pluck="name"), dry_run=dry_run
        )

        return results

    except NON_RESUMABLE_DB_ERRORS:
        raise  # #1888: the transaction is gone; {"success": False} would hide that
    except Exception as e:
        frappe.log_error(
            title="Role Profile Bulk Sync Error",
            message=f"Error in bulk recalculation: {str(e)}",
        )
        return {"success": False, "error": str(e)}


def auto_sync_on_role_change(user: str):
    """
    Automatically sync role profile when user's organizational roles change.

    Call this from event handlers when:
    - Board membership changes
    - Team leadership changes
    - Volunteer status changes

    This is a fire-and-forget function that logs errors but doesn't throw, except for a
    deadlock/lock-wait (1213/1205), which must reach whoever owns the transaction (#1888).
    Frappe does not retry a background job that fails this way; see the callers.
    """
    try:
        result = sync_user_role_profile(user, dry_run=False)
        if not result.get("success"):
            frappe.logger().warning(f"Auto-sync failed for {user}: {result.get('error')}")
        return result
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Error in auto-sync for {user}: {str(e)}")


class RoleProfileWithdrawalError(frappe.ValidationError):
    """A user's roles could not be recalculated after they lost a seat."""


TOLERATED_WITHDRAWALS_FLAG = "tolerated_withdrawal_failures"


@contextmanager
def tolerate_failed_withdrawal(user):
    """A termination removes ``user`` from the team whatever happens to their rights.

    Inside the block ``refuse_withdrawal`` does not refuse for THIS user: it records
    ``(user, error, team)`` in the list this yields and the save goes on. Anybody else's failed
    withdrawal in the same save still refuses. The caller decides afterwards what a failure means
    (the termination, once the account is final). The marker lives in ``frappe.flags`` of the running
    process: only server code that enters this block sets it, and it is restored on exit, so an
    ordinary Team change outside the block is still refused.
    """
    had_flag = TOLERATED_WITHDRAWALS_FLAG in frappe.flags
    previous = frappe.flags.get(TOLERATED_WITHDRAWALS_FLAG)
    frappe.flags[TOLERATED_WITHDRAWALS_FLAG] = (user, failed := [])
    try:
        yield failed
    finally:
        if had_flag:
            frappe.flags[TOLERATED_WITHDRAWALS_FLAG] = previous
        else:
            frappe.flags.pop(TOLERATED_WITHDRAWALS_FLAG, None)


def _tolerated_failures_of(user):
    """The list a failed withdrawal of ``user`` is recorded in, or None when it must refuse."""
    tolerated = frappe.flags.get(TOLERATED_WITHDRAWALS_FLAG)
    return tolerated[1] if tolerated and tolerated[0] == user else None


def withdraw_access_sync(user: str, team: str = None) -> dict:
    """Recalculate a user's profiles after they LOST a seat (team, lead, active volunteer).

    Unlike ``auto_sync_on_role_change`` this does not log and carry on: if the recalculation
    fails the user would keep the roles of the seat, so the caller's save is refused (it rolls
    back, and the same save can be repeated). A disabled user is recalculated too, so that
    re-enabling the account does not bring the old rights back. A 1213/1205 still propagates
    untouched (#1888). The refusal is built in ``refuse_withdrawal``.
    """
    try:
        result = sync_user_role_profile(user, dry_run=False, allow_disabled=True)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        result = _sync_failed(user, e)
    if result.get("failed"):
        refuse_withdrawal(user, result.get("error"), team)
    return result


def refuse_withdrawal(user: str, error, team: str = None) -> None:
    """The ONE place that refuses a save because a seat could not be taken away: alert staff, then throw.

    Inside ``tolerate_failed_withdrawal(user)`` (a termination) it only records the failure of that
    user and returns."""
    tolerated = _tolerated_failures_of(user)
    if tolerated is not None:
        tolerated.append((user, str(error), team))
        frappe.log_error(
            title="Role profile withdrawal failed during a termination",
            message=f"User {user}: {error}",
        )
        return
    _alert_staff_of_failed_withdrawal(user, error)
    # frappe.throw renders the message as HTML, and both names are typed by people
    person = escape_html(frappe.db.get_value("User", user, "full_name") or user)
    if team:
        message = _("{0} could not be taken off {1}. Nothing was changed.").format(person, escape_html(team))
    else:
        message = _("The access of {0} could not be taken away. Nothing was changed.").format(person)
    message += " " + _("An administrator must repair the account of {0} first.").format(person)
    frappe.throw(message, RoleProfileWithdrawalError)


TEAM_LEAD_ROLE = "Team Lead"
LEFTOVER_DIRECT_ROLES = "enabling_direct_roles_to_keep"


def withdraw_leftovers_on_enabling(doc, method=None):
    """User.before_validate: an account that is switched on loses what a failed withdrawal left on it.

    It acts on the document being saved and before anything is written, so there is no second save (the
    caller's object stays current) and a refusal has written nothing: ``enabled`` is still 0 in the database.
    It only TAKES AWAY, and only (1) a role profile that the sync recorded as its own
    (``read_sync_granted_profiles``), that the account held before this save and that the person's live
    teams, seats and memberships no longer give, with the roles only it gave, and (2) the "Team Lead" role
    when no team has them as lead. It grants nothing, creates no Employee, and leaves alone what was given
    by hand: a profile the sync did not record, a role no profile gives. Without a record nothing is taken.

    Not for a new user, an account that is already enabled, Administrator, a user without a Member, or a
    staff account (``user_protection``). When what the person should hold cannot
    be determined the enabling is refused with a plain message; a deadlock, lock wait or job timeout passes.
    """
    if (
        not doc.enabled
        or doc.is_new()
        or doc.flags.in_insert
        or doc.name in frappe.STANDARD_USERS
        or not doc.has_value_changed("enabled")
    ):
        return
    try:
        found = _find_leftovers(doc)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        _refuse_enabling_undetermined(doc.name, e)
    if found:
        _take_leftovers_off(doc, *found)


def _find_leftovers(doc):
    """(record, profiles to take away, whether the Team Lead role goes), or None when nothing is to be done.

    Reads the live teams with strict reads: one that cannot be read raises, it never counts as "none"."""
    recorded = read_sync_granted_profiles(doc.name)
    if recorded is None:
        return None
    previous = doc.get_doc_before_save()
    held_before = {row.role_profile for row in previous.role_profiles} if previous else set()
    candidates = [
        row.role_profile
        for row in doc.role_profiles
        if row.role_profile in held_before and row.role_profile in recorded
    ]
    lead_role = any(row.role == TEAM_LEAD_ROLE for row in doc.roles)
    if not (candidates or lead_role) or not frappe.db.exists("Member", {"user": doc.name}):
        return None
    from verenigingen.services.termination.termination_integration import user_protection

    if user_protection(doc.name)[0]:
        return None
    with restored_flags(STRICT_READS_FLAG):
        frappe.flags[STRICT_READS_FLAG] = True
        derived = set(calculate_user_role_profile_set(doc.name)) if candidates else set()
        leads = bool(frappe.db.exists("Team", {"team_lead": doc.name})) if lead_role else True
    leftover = [name for name in candidates if name not in derived]
    return (recorded, leftover, not leads) if leftover or not leads else None


def _refuse_enabling_undetermined(user: str, e: Exception) -> None:
    """What the person should hold could not be determined: the enabling is refused, nothing is written."""
    frappe.log_error(
        title="Enabling refused: roles could not be judged",
        message=f"User {user}: {e}\n{frappe.get_traceback()}",
    )
    person = escape_html(frappe.db.get_value("User", user, "full_name") or user)
    frappe.throw(
        _("The account of {0} was not enabled: what its roles should be could not be determined.").format(
            person
        )
        + " "
        + _("An administrator must repair the account first; the details are in the Error Log."),
        RoleProfileWithdrawalError,
    )


def _profile_roles(profile: str) -> set:
    if not frappe.db.exists("Role Profile", profile):
        return set()
    return {row.role for row in frappe.get_cached_doc("Role Profile", profile).roles}


def _take_leftovers_off(doc, recorded: list, leftover: list, lead_leftover: bool) -> None:
    """Edit the User being saved: drop the profiles, their roles that no kept profile gives, the lead role.

    Roles no profile gave are put back by ``keep_direct_roles_after_enabling`` (User.validate rebuilds the
    roles from the profiles that are left, which would drop them)."""
    held = [row.role_profile for row in doc.role_profiles]
    kept = [name for name in held if name not in leftover]
    given_by_kept = set().union(*[_profile_roles(name) for name in kept]) if kept else set()
    given_by_leftover = set().union(*[_profile_roles(name) for name in leftover]) if leftover else set()
    given_by_held = given_by_kept | given_by_leftover
    drop = given_by_leftover - given_by_kept
    if lead_leftover:
        drop.add(TEAM_LEAD_ROLE)
    doc.flags[LEFTOVER_DIRECT_ROLES] = [
        row.role for row in doc.roles if row.role not in given_by_held and row.role not in drop
    ]
    allow_withdrawal(doc, drop)
    doc.role_profiles = [row for row in doc.role_profiles if row.role_profile not in leftover]
    doc.roles = [row for row in doc.roles if row.role not in drop]
    record_sync_granted_profiles(doc, [name for name in recorded if name not in leftover])
    if not kept:
        _queue_member_profile_after_enabling(doc.name)


def _queue_member_profile_after_enabling(user: str) -> None:
    """The take-away left the account with no role profile: queue the existing recalculation (nightly mode,
    so it only adds the profiles the person derives and withdraws nothing) for after the commit.

    Nothing is granted inside the save. A queue that is not available is written to the Error Log and the
    enabling goes on: the queue entry is no part of the transaction, so nothing is left half done, and the
    nightly sync still gives the profile."""
    try:
        frappe.enqueue(
            "verenigingen.services.member.account.user_role_profile_calculator.sync_user_role_profile",
            queue="short",
            enqueue_after_commit=True,
            job_id=f"enabled_account_profile:{user}",
            deduplicate=True,
            user=user,
            nightly=True,
        )
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.log_error(
            title="Member profile after enabling not queued",
            message=f"User {user}: {e}\n{frappe.get_traceback()}",
        )


def keep_direct_roles_after_enabling(doc, method=None):
    """User.validate (runs after the controller's own): give back the roles no profile gives, which the
    controller's rebuild from the remaining profiles dropped. Only after ``withdraw_leftovers_on_enabling``.
    """
    for role in doc.flags.pop(LEFTOVER_DIRECT_ROLES, None) or []:
        if not any(row.role == role for row in doc.roles) and not frappe.db.get_value(
            "Role", role, "disabled"
        ):
            doc.append("roles", {"role": role})


def _alert_staff_of_failed_withdrawal(user: str, error) -> None:
    """Queue the staff alert on a worker, which has its own transaction.

    Written in the caller's transaction it would be lost whenever the caller rolls back, and a
    savepoint rollback never runs ``after_rollback``; committing here would commit the caller's work.
    The queue entry is not tied to the caller's transaction, so it survives every way the caller ends.
    """
    try:
        frappe.enqueue(
            "verenigingen.services.member.account.user_role_profile_calculator.record_withdrawal_failure_alert",
            queue="short",
            enqueue_after_commit=False,
            job_id=f"role_profile_withdrawal_failed:{user}",
            deduplicate=True,
            user=user,
            error=str(error)[:500],
        )
    except Exception:
        frappe.log_error(title="Role profile withdrawal alert not queued", message=frappe.get_traceback())


def record_withdrawal_failure_alert(user: str, error: str = "") -> None:
    """Worker side: one System Alert per user. create_alert re-fires the unresolved alert of the same
    type instead of adding a row, so repeated failures do not repeat the alert."""
    from verenigingen.verenigingen.doctype.system_alert.system_alert import SystemAlert

    message = _("The roles of {0} could not be recalculated after a seat was removed.").format(user)
    SystemAlert.create_alert(
        f"role_profile_withdrawal_failed:{user}",
        "HIGH",
        message,
        {"user": user, "error": error},
    )


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def validate_role_profile_data_integrity():
    """
    Validate data integrity for role profile system.

    Checks for:
    - Orphaned board/team memberships (member/volunteer doesn't exist)
    - Invalid profile references (configured profiles that don't exist)
    - Users with incorrect profiles compared to calculated profiles
    - Chapters/teams with missing profile configurations

    Returns:
        dict: Comprehensive validation report
    """
    issues = {
        "orphaned_board_members": [],
        "orphaned_team_members": [],
        "invalid_chapter_profiles": [],
        "invalid_team_profiles": [],
        "profile_mismatches": [],
        "missing_profile_configs": [],
        "summary": {},
    }

    try:
        # Check 1: Orphaned board memberships
        board_members = frappe.db.get_all(
            "Chapter Board Member", filters={"is_active": 1}, fields=["name", "parent", "volunteer"]
        )

        for bm in board_members:
            if bm.volunteer:
                # Check if volunteer exists
                if not frappe.db.exists("Volunteer", bm.volunteer):
                    issues["orphaned_board_members"].append(
                        {
                            "record": bm.name,
                            "chapter": bm.parent,
                            "volunteer": bm.volunteer,
                            "issue": "Volunteer record does not exist",
                        }
                    )
                else:
                    # Check if volunteer's member exists
                    member = frappe.db.get_value("Volunteer", bm.volunteer, "member")
                    if member and not frappe.db.exists("Member", member):
                        issues["orphaned_board_members"].append(
                            {
                                "record": bm.name,
                                "chapter": bm.parent,
                                "volunteer": bm.volunteer,
                                "member": member,
                                "issue": "Member record does not exist",
                            }
                        )

        # Check 2: Orphaned team memberships
        team_members = frappe.db.get_all(
            "Team Member", filters={"status": "Active"}, fields=["name", "parent", "volunteer"]
        )

        for tm in team_members:
            if tm.volunteer:
                if not frappe.db.exists("Volunteer", tm.volunteer):
                    issues["orphaned_team_members"].append(
                        {
                            "record": tm.name,
                            "team": tm.parent,
                            "volunteer": tm.volunteer,
                            "issue": "Volunteer record does not exist",
                        }
                    )
                else:
                    member = frappe.db.get_value("Volunteer", tm.volunteer, "member")
                    if member and not frappe.db.exists("Member", member):
                        issues["orphaned_team_members"].append(
                            {
                                "record": tm.name,
                                "team": tm.parent,
                                "volunteer": tm.volunteer,
                                "member": member,
                                "issue": "Member record does not exist",
                            }
                        )

        # Check 3: Invalid chapter profile configurations
        chapters = frappe.db.get_all("Chapter", fields=["name", "default_board_role_profile"])

        for chapter in chapters:
            if chapter.default_board_role_profile:
                if not frappe.db.exists("Role Profile", chapter.default_board_role_profile):
                    issues["invalid_chapter_profiles"].append(
                        {
                            "chapter": chapter.name,
                            "profile": chapter.default_board_role_profile,
                            "issue": "Default board role profile does not exist",
                        }
                    )

            # Check role-specific profiles
            chapter_doc = frappe.get_doc("Chapter", chapter.name)
            if chapter_doc.enable_board_role_specific_profiles:
                for mapping in chapter_doc.board_role_specific_profiles or []:
                    if mapping.role_profile and not frappe.db.exists("Role Profile", mapping.role_profile):
                        issues["invalid_chapter_profiles"].append(
                            {
                                "chapter": chapter.name,
                                "role": mapping.chapter_role,
                                "profile": mapping.role_profile,
                                "issue": "Role-specific profile does not exist",
                            }
                        )

        # Check 4: Invalid team profile configurations
        teams = frappe.db.get_all("Team", fields=["name", "default_role_profile"])

        for team in teams:
            if team.default_role_profile:
                if not frappe.db.exists("Role Profile", team.default_role_profile):
                    issues["invalid_team_profiles"].append(
                        {
                            "team": team.name,
                            "profile": team.default_role_profile,
                            "issue": "Default role profile does not exist",
                        }
                    )

            # Check role-specific profiles
            team_doc = frappe.get_doc("Team", team.name)
            if team_doc.enable_role_specific_profiles:
                for mapping in team_doc.role_specific_profiles or []:
                    if mapping.role_profile and not frappe.db.exists("Role Profile", mapping.role_profile):
                        issues["invalid_team_profiles"].append(
                            {
                                "team": team.name,
                                "role": mapping.team_role,
                                "profile": mapping.role_profile,
                                "issue": "Role-specific profile does not exist",
                            }
                        )

        # Check 5: Users with incorrect profiles (sample check)
        users_to_check = get_users_holding_profiles(_DEFAULT_SYNC_PROFILES)[:100]  # Limit to avoid timeout

        for user_name in users_to_check:
            held = get_user_role_profiles(user_name)
            calculated_profile = calculate_user_role_profile(user_name)
            # The headline profile only has to be HELD: stacked profiles are legitimate (#2433).
            if calculated_profile and calculated_profile not in held:
                issues["profile_mismatches"].append(
                    {
                        "user": user_name,
                        "current_profile": frappe.db.get_value("User", user_name, "role_profile_name"),
                        "calculated_profile": calculated_profile,
                        "issue": "Current profile does not match calculated profile",
                    }
                )

        # Generate summary
        issues["summary"] = {
            "total_issues": sum(
                [
                    len(issues["orphaned_board_members"]),
                    len(issues["orphaned_team_members"]),
                    len(issues["invalid_chapter_profiles"]),
                    len(issues["invalid_team_profiles"]),
                    len(issues["profile_mismatches"]),
                ]
            ),
            "orphaned_board_members": len(issues["orphaned_board_members"]),
            "orphaned_team_members": len(issues["orphaned_team_members"]),
            "invalid_chapter_profiles": len(issues["invalid_chapter_profiles"]),
            "invalid_team_profiles": len(issues["invalid_team_profiles"]),
            "profile_mismatches": len(issues["profile_mismatches"]),
            "validation_timestamp": now_datetime().isoformat(),
        }

        return {"success": True, "issues": issues}

    except Exception as e:
        frappe.log_error(
            title="Role Profile Data Integrity Error",
            message=f"Error validating role profile data integrity: {str(e)}",
        )
        return {"success": False, "error": str(e)}
