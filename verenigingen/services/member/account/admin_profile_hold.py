"""Administrator roles arrive only when an administrator names the account.

"Staff can add other staff, but only administrators can set other administrators." The derived role
profiles (seats, teams, membership types) are turned into roles in one place, `sync_user_role_profile`.
No automatic change gives these roles to an account, whoever makes the change. A profile that carries
System Manager or Verenigingen Administrator is applied when

(a) the user already holds every administrator-level role it carries (stored roles, before the sync), or
(b) an administrator recalculates that one account (`recalculate_user_role_profile`, the button on the
    User form) and names the profile (``grant_admin_profiles``). The button first shows what would be
    given and why (`held_profile_details`); only the profiles it showed are named, and only for the
    Member record it showed.

Otherwise it is left out, everything else is applied, nothing is refused, and the administrators the
button accepts get one open ToDo per recipient, user and profile (`report_held_profiles`). The same
holds for an administrator role named directly by a MijnRood role mapping (`report_held_role`). A
failure of the judgment itself leaves the profile out. A ToDo is closed once the account holds the
profile and cancelled once the profile is no longer derived (`settle_held_todos`). A ToDo is found
again by a fixed reference in its text (`_todo_key`), never by its wording: the wording depends on the
language of the session that wrote it and on the person's name. Only rows the system wrote count
(``SYSTEM_OWNER``), and only while their last change is the system's or an administrator's; nobody below
administrator level can change such a row (`refuse_change_of_held_todo`). A row that stopped counting, or
was deleted, while the profile is still held is replaced by a new ToDo.

Who is an administrator for the button: a session user holding System Manager or Verenigingen
Administrator. Administrator inside a background job (`frappe.local.job`, set by Frappe's job runner for
every scheduled and queued job) or during install or migration is the system, not someone who decided.
"""

import html
import re

import frappe
from frappe import _
from frappe.utils import add_days, escape_html, get_datetime, now, now_datetime, strip_html

from verenigingen.utils.constants import Roles
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

ADMIN_LEVEL = frozenset({Roles.SYSTEM_MANAGER, Roles.VERENIGINGEN_ADMIN})
# An account creation request keeps its ToDo alive while it is under way, and for this long after it was
# completed (time for an administrator to act on it; afterwards the request is history, not a wish).
ACCOUNT_REQUEST_UNDER_WAY = ("Requested", "Queued", "Processing")
ACCOUNT_REQUEST_KEEPS_DAYS = 30
# Every ToDo this module writes is owned by Administrator and stamped as last changed by Administrator.
# No session other than Administrator gets this owner: an insert takes the session user, a save refuses
# to change it. A row counts (and is closed or cancelled by the system) only with that owner AND when its
# last change is the system's or an administrator's: a row somebody else wrote is theirs whatever its
# text says, and a system row that somebody below administrator level changed stops counting. Such a
# change is also refused where it is made (`refuse_change_of_held_todo`, a ToDo validate hook).
SYSTEM_OWNER = "Administrator"
_LINE_ENDS = re.compile(r"<br\s*/?>|</(?:p|div|li|h[1-6])>", re.IGNORECASE)
_HELD_REFERENCE = re.compile(r"\[held-(?:profile|role): [^\n]*\][ \t\xa0]*$", re.MULTILINE)


def acting_person_is_administrator() -> bool:
    user = frappe.session.user
    if user == "Administrator":
        return not _is_system_context()
    return bool(set(frappe.get_roles(user)) & ADMIN_LEVEL)


def _is_system_context() -> bool:
    flags = frappe.flags
    return bool(
        getattr(frappe.local, "job", None)
        or flags.get("in_migrate")
        or flags.get("in_install")
        or flags.get("in_patch")
    )


def held_admin_profiles(user, profiles, grant=()) -> list:
    """The profiles among ``profiles`` that carry an administrator-level role and may not be applied now.

    ``grant`` are the profile names an administrator named for this one account."""
    held = []
    for profile in dict.fromkeys(profiles):
        try:
            if not _may_apply(user, profile, grant):
                held.append(profile)
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception:
            frappe.log_error(
                title="Administrator profile judgment failed",
                message=f"Profile {profile} for {user} was left out.\n{frappe.get_traceback()}",
            )
            held.append(profile)
    return held


def _may_apply(user, profile, grant=()) -> bool:
    carried = carried_admin_roles(profile)
    if not carried:
        return True
    stored = set(frappe.get_all("Has Role", filters={"parenttype": "User", "parent": user}, pluck="role"))
    return carried <= stored or profile in grant


def report_held_profiles(user, profiles, sources=None, nightly=False, on_user_form=False) -> None:
    """One open ToDo per administrator, user and profile, in the caller's transaction. Never raises.

    Only for an enabled account. ``sources`` maps a profile to where it came from, as plain text
    already worded by the caller; when absent the sync looks the source up. The nightly sync writes none
    when a ToDo for the same account and profile is Open or Closed (an administrator who closed it is
    not told again every night; a Cancelled one, whose seat is gone, does not count); a new change by a
    person only looks at the open ones. ``on_user_form``: the profile is not derived (an account creation
    request asked for it), so the button cannot give it and the text points at the User form.
    """
    try:
        if not profiles or not frappe.db.get_value("User", user, "enabled"):
            return
        recipients, fallback = _recipients(user)
        facts = member_facts(user=user)
        for profile in profiles:
            source = (sources or {}).get(profile) or describe_sources(user, profile)
            key = _todo_key("profile", profile)
            text = _with_key(
                [
                    _first_sentence(user, profile),
                    _("It carries the administrator roles {0}.").format(
                        _and_list(sorted(carried_admin_roles(profile)))
                    ),
                    _("No automatic change gives administrator roles, whoever made it."),
                    source,
                    *_member_sentences(facts),
                    _how_to_give_profile(user, fallback, on_user_form),
                    _hand_given_stays(),
                ],
                key,
            )
            for recipient in recipients:
                _create_todo(recipient, "User", user, key, text, closed_counts=nightly)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception:
        frappe.log_error(
            title="Administrator profile ToDo not created",
            message=f"User {user}, profiles {profiles}\n{frappe.get_traceback()}",
        )


def report_held_role(member, role, source, user=None) -> None:
    """The same ToDo for an administrator role a MijnRood role mapping names directly. Only for an enabled
    account, as for a profile. Never raises."""
    try:
        if user and not frappe.db.get_value("User", user, "enabled"):
            return
        reference = ("User", user) if user else ("Member", member)
        name = frappe.db.get_value("User", user, "full_name") if user else None
        name = name or frappe.db.get_value("Member", member, "full_name") or member
        first = _("{0} ({1}) was not given the role {2}.").format(
            escape_html(name), escape_html(user or member), escape_html(role)
        )
        recipients, _fallback = _recipients(user or "")
        key = _todo_key("role", role)
        text = _with_key(
            [
                first,
                _("It is an administrator role, and no automatic change gives administrator roles."),
                source,
                *_member_sentences(member_facts(user=user, member=member)),
                _("To give it, an administrator adds the role on the User form of this account."),
                _hand_given_stays(),
            ],
            key,
        )
        for recipient in recipients:
            _create_todo(recipient, reference[0], reference[1], key, text)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception:
        frappe.log_error(
            title="Administrator role ToDo not created", message=f"{member} {role}\n{frappe.get_traceback()}"
        )


def settle_held_todos(user, derived, account_profiles) -> None:
    """After each sync of ``user``: an Open ToDo for a profile the account now holds is Closed (given by
    the button or by hand); an Open or Closed one for a profile that is no longer derived is Cancelled.

    Closing is a lasting "no" for this seat: the nightly sync does not write the ToDo again while it is
    Open or Closed. A Cancelled one is not counted, so a later new seat gives a new ToDo. A profile an
    account creation request asked for is not derived; its ToDo lasts while that request is under way or
    was completed recently (`_requested_by_account_request`). Never raises.
    """
    try:
        rows = frappe.get_all(
            "ToDo",
            filters={
                "reference_type": "User",
                "reference_name": user,
                "status": ["in", ["Open", "Closed"]],
                "owner": SYSTEM_OWNER,
            },
            fields=["name", "description", "status", "modified_by"],
        )
        rows = [row for row in rows if _is_administrator_level(row.modified_by)]
        if not rows:
            return
        settled = None
        for profile in _administrator_profiles():
            key = _todo_key("profile", profile)
            kept = profile in derived or _requested_by_account_request(user, profile)
            for row in rows:
                if _carries_key(row.description, key):
                    status = _settled_status(profile in account_profiles, kept, row.status)
                    if status:
                        _write_as_system(row.name, {"status": status})
                        settled = row.name
        if settled:
            # The column write runs no ToDo hook: let the framework rebuild the account's list of assignees.
            frappe.get_doc("ToDo", settled).update_in_reference()
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception:
        frappe.log_error(
            title="Administrator profile ToDo not settled", message=f"{user}\n{frappe.get_traceback()}"
        )


def _settled_status(held_now, still_wanted, status):
    """The status a ToDo moves to, or None. ``still_wanted``: the profile is derived (or was requested)."""
    if not still_wanted:
        return "Cancelled"
    return "Closed" if held_now and status == "Open" else None


def _requested_by_account_request(user, profile) -> bool:
    """A request for this account and profile that is under way, or was completed recently. A failed or
    cancelled request asks for nothing any more (a retry sets it back to Requested), and neither does one
    completed long ago."""
    rows = frappe.get_all(
        "Account Creation Request",
        filters={
            "email": user,
            "role_profile": profile,
            "status": ["in", [*ACCOUNT_REQUEST_UNDER_WAY, "Completed"]],
        },
        fields=["status", "completed_at"],
    )
    recent = add_days(now_datetime(), -ACCOUNT_REQUEST_KEEPS_DAYS)
    return any(
        row.status != "Completed" or (row.completed_at and get_datetime(row.completed_at) >= recent)
        for row in rows
    )


def _administrator_profiles() -> list:
    return sorted(
        set(
            frappe.get_all(
                "Has Role",
                filters={"parenttype": "Role Profile", "role": ["in", list(ADMIN_LEVEL)]},
                pluck="parent",
            )
        )
    )


def member_facts(user=None, member=None, markup=True) -> dict:
    """The Member record behind an account (or a member name): record, name, e-mail, and a plain warning
    when the member's e-mail is not the address of the account."""
    filters = {"user": user} if user else {"name": member}
    row = frappe.db.get_value("Member", filters, ["name", "full_name", "email"], as_dict=True)
    if not row:
        return {"member": None, "member_name": None, "member_email": None, "warning": ""}
    differs = user and (row.email or "").strip().lower() != user.strip().lower()
    warning = (
        _(
            "The e-mail address of the member record ({0}) is not the address of this account ({1}). Check that the account belongs to this person before giving the roles."
        ).format(_shown(row.email or _("none"), markup), _shown(user, markup))
        if differs
        else ""
    )
    return {
        "member": row.name,
        "member_name": row.full_name,
        "member_email": row.email,
        "warning": warning,
    }


def _shown(value, markup) -> str:
    """Text for a ToDo is escaped (it is rendered as HTML); values for the confirmation are left to the screen."""
    return escape_html(value) if markup else value


def _member_sentences(facts) -> list:
    if not facts["member"]:
        return []
    line = _("Member record {0}: {1}, e-mail address {2}.").format(
        escape_html(facts["member"]),
        escape_html(facts["member_name"] or ""),
        escape_html(facts["member_email"] or _("none")),
    )
    return [line, facts["warning"]] if facts["warning"] else [line]


def held_profile_details(user, profile) -> dict:
    """What the confirmation shows for one profile an administrator is about to give: the profile, the
    administrator roles it carries, where each part of it comes from (a seat, a team, a membership type
    or the MijnRood sync) and the Member record behind the account. Plain values; the screen escapes them."""
    parts = source_parts(user, profile, markup=False)
    facts = member_facts(user=user, markup=False)
    return {
        "profile": profile,
        "roles": sorted(carried_admin_roles(profile)),
        "sources": parts,
        "member": facts["member"],
        "member_name": facts["member_name"],
        "member_email": facts["member_email"],
        "warning": facts["warning"],
    }


def outcome_feedback(result) -> dict:
    """What the button tells the administrator: green only when something was changed and nothing was held."""
    if not result.get("success"):
        return {"indicator": "red", "message": _("The role profile could not be recalculated.")}
    if result.get("skipped") == "user_disabled":
        return {"indicator": "orange", "message": _("The account is disabled. Nothing was changed.")}
    held = result.get("held_profiles") or []
    if held:
        names = ", ".join(escape_html(name) for name in held)
        prefix = (
            _("The role profile was recalculated.") if result.get("changed") else _("Nothing was changed.")
        )
        return {
            "indicator": "orange",
            "message": prefix
            + " "
            + _("Not given, because they were not part of the confirmation: {0}.").format(names),
        }
    if not result.get("changed"):
        return {
            "indicator": "blue",
            "message": _("Nothing was changed: the account already has the role profiles it should have."),
        }
    return {"indicator": "green", "message": _("The role profile was recalculated.")}


def _how_to_give_profile(user, fallback=False, on_user_form=False) -> str:
    if on_user_form:
        return _(
            "A role profile that an account creation request asked for is not given by the button: an administrator gives it on the User form of this account ({0})."
        ).format(escape_html(user))
    if fallback:
        return _(
            "None of the administrators can use the button for this: the roles must be given on the User form of this account ({0}) by a System Manager."
        ).format(escape_html(user))
    return _(
        'To give them, an administrator opens the User form of this account ({0}), chooses the button "Recalculate role profile", checks what it shows and confirms.'
    ).format(escape_html(user))


def _hand_given_stays() -> str:
    return _(
        "A role given by hand on the User form does not go away by itself when the seat or the team membership ends; take it off on the form then."
    )


def _and_list(items) -> str:
    items = [escape_html(i) for i in items]
    return items[0] if len(items) < 2 else _("{0} and {1}").format(", ".join(items[:-1]), items[-1])


def _recipients(user) -> tuple:
    """(recipients, fallback): the enabled administrators the button's endpoint accepts. When there are
    none, the enabled holders of an administrator role (or Administrator) and ``fallback`` is True."""
    holders = set(
        frappe.get_all(
            "Has Role", filters={"role": ["in", list(ADMIN_LEVEL)], "parenttype": "User"}, pluck="parent"
        )
    )
    holders -= {user, "Administrator", "Guest"}
    found = (
        frappe.get_all(
            "User",
            filters={"name": ["in", list(holders)], "enabled": 1, "user_type": "System User"},
            pluck="name",
        )
        if holders
        else []
    )
    accepted = [name for name in found if _endpoint_accepts(name)]
    if accepted:
        return sorted(accepted), False
    return sorted(found) or ["Administrator"], True


def _endpoint_accepts(user) -> bool:
    """Would the recalculation endpoint let this user in (its own authorization, not a copy of it)?"""
    from verenigingen.utils.security.authorization_engine import get_authorization_engine
    from verenigingen.utils.security.types import SecurityLevel

    try:
        return bool(get_authorization_engine().authorize(user, SecurityLevel.CRITICAL).granted)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception:
        return False


def _todo_key(kind, name) -> str:
    """The fixed reference by which a ToDo is found again: ``kind`` is "profile" or "role". It is not
    translated and names neither the person nor the account (the ToDo's reference does that), so a ToDo
    written in one language is recognised in another, and after the person was renamed."""
    return f"[held-{kind}: {escape_html(name)}]"


def _with_key(sentences, key) -> str:
    """The text of a ToDo: the sentences on one line (a quoted name cannot start a new one), then the key."""
    return " ".join([*" ".join(sentences).split(), key])


def _carries_key(description, key) -> bool:
    """A line of the text ends with the key. The text is written as one line that ends with it, so a team
    or chapter name quoted earlier in that line can never pass for it, while a note an administrator adds
    on a line of its own does not hide it. Compared as plain text: what an editor does on a re-save (tags
    around the text, entities written out or not, a non-breaking space at the end, which ``rstrip`` takes off
    like any other space) makes no difference."""
    lines = _plain(_LINE_ENDS.sub("\n", description or "")).split("\n")
    return any(line.rstrip().endswith(_plain(key)) for line in lines)


def _plain(text) -> str:
    return html.unescape(strip_html(text))


def _first_sentence(user, profile) -> str:
    user, name = frappe.db.get_value("User", user, ["name", "full_name"]) or (user, None)
    name = name or user
    return _("{0} ({1}) was not given the role profile {2}.").format(
        escape_html(name), escape_html(user), escape_html(profile)
    )


def _create_todo(recipient, ref_type, ref_name, key, text, closed_counts=False) -> None:
    """One ToDo per recipient, reference and key, among the rows the system wrote. ``closed_counts``: a
    row an administrator closed also stops a new one."""
    filters = {
        "reference_type": ref_type,
        "reference_name": ref_name,
        "allocated_to": recipient,
        "owner": SYSTEM_OWNER,
        "status": ["in", ["Open", "Closed"]] if closed_counts else "Open",
    }
    rows = frappe.get_all("ToDo", filters=filters, fields=["description", "status", "modified_by"])
    if any(_carries_key(row.description, key) and _still_an_answer(row) for row in rows):
        return
    todo = frappe.get_doc(
        {
            "doctype": "ToDo",
            "description": text,
            "priority": "High",
            "status": "Open",
            "allocated_to": recipient,
            "reference_type": ref_type,
            "reference_name": ref_name,
        }
    )
    # Security: ignore_permissions is safe here: a system-generated note for administrators, its text built from ids and escaped names; the actor may be a person with no ToDo rights.
    todo.insert(ignore_permissions=True)
    # The insert made the acting person the owner and the last to change it; the row is the system's.
    _write_as_system(todo.name, {"owner": SYSTEM_OWNER})


def _write_as_system(name, values) -> None:
    """A direct column write that leaves the row stamped as last changed by the system, whoever acts."""
    frappe.db.set_value(
        "ToDo", name, {**values, "modified_by": SYSTEM_OWNER, "modified": now()}, update_modified=False
    )


def _still_an_answer(row) -> bool:
    """Open or Closed, a row is an answer only while its last change is the system's or an administrator's."""
    return _is_administrator_level(row.modified_by)


def refuse_change_of_held_todo(doc, method=None) -> None:
    """ToDo validate hook: a ToDo the system wrote for a held profile or role is changed by administrators
    only. Judged on the stored row, so no new value (a new recipient, another text) makes it someone
    else's. Every other ToDo is left alone."""
    if doc.is_new():
        return
    stored = frappe.db.get_value("ToDo", doc.name, ["owner", "description"], as_dict=True)
    if not stored or stored.owner != SYSTEM_OWNER or not _has_held_reference(stored.description):
        return
    if not _is_administrator_level(frappe.session.user):
        frappe.throw(_("Only an administrator can change this ToDo."), frappe.PermissionError)


def _has_held_reference(description) -> bool:
    return bool(_HELD_REFERENCE.search(_plain(_LINE_ENDS.sub("\n", description or ""))))


def _is_administrator_level(user) -> bool:
    return user == "Administrator" or bool(
        frappe.db.exists(
            "Has Role", {"parenttype": "User", "parent": user, "role": ["in", list(ADMIN_LEVEL)]}
        )
    )


def carried_admin_roles(profile) -> set:
    return (
        set(
            frappe.get_all(
                "Has Role", filters={"parenttype": "Role Profile", "parent": profile}, pluck="role"
            )
        )
        & ADMIN_LEVEL
    )


def describe_sources(user, profile) -> str:
    """Where the held profile came from: the teams, chapters and membership types that map it for this user."""
    parts = source_parts(user, profile, markup=True)
    if not parts:
        return _("Where it came from could not be determined.")
    return _("It came from {0}.").format("; ".join(part["text"] for part in parts))


def source_parts(user, profile, markup=True) -> list:
    """[{"kind": "seat" | "team" | "membership type" | "MijnRood", "text": ...}] for this user and profile."""
    parts = []
    member = frappe.db.get_value("Member", {"user": user}, ["name", "current_membership_type"], as_dict=True)
    volunteer = frappe.db.get_value("Volunteer", {"member": member.name}, "name") if member else None
    if volunteer:
        parts += _team_sources(user, volunteer, profile, markup) + _chapter_sources(
            volunteer, profile, markup
        )
    if member and member.current_membership_type:
        if frappe.db.get_value("Membership Type", member.current_membership_type, "role_profile") == profile:
            text = _("the membership type {0}").format(_shown(member.current_membership_type, markup))
            parts.append({"kind": "membership type", "text": text})
    return parts


def _team_sources(user, volunteer, profile, markup) -> list:
    teams = {}
    rows = frappe.get_all(
        "Team Member",
        filters={"volunteer": volunteer, "status": "Active", "parenttype": "Team"},
        fields=["parent", "team_role", "notes"],
    )
    for row in rows:
        mapped = frappe.get_all(
            "Team Role Profile Assignment",
            filters={"parent": row.parent, "team_role": row.team_role, "role_profile": profile},
            pluck="name",
        )
        if mapped or frappe.db.get_value("Team", row.parent, "default_role_profile") == profile:
            teams[row.parent] = row.notes or ""
    for lead_team in frappe.get_all(
        "Team", filters={"team_lead": user, "status": "Active", "default_role_profile": profile}, pluck="name"
    ):
        teams.setdefault(lead_team, "")
    return [_team_part(name, notes, markup) for name, notes in sorted(teams.items())]


def _team_part(team, notes, markup) -> dict:
    if (notes or "").startswith("Added via MijnRood sync"):
        text = _("the team {0}, where the MijnRood sync added them ({1})").format(
            _shown(team, markup), _shown(notes, markup)
        )
        return {"kind": "MijnRood", "text": text}
    return {"kind": "team", "text": _("the team {0}").format(_shown(team, markup))}


def _chapter_sources(volunteer, profile, markup) -> list:
    chapters = set()
    rows = frappe.get_all(
        "Chapter Board Member",
        filters={"volunteer": volunteer, "is_active": 1, "parenttype": "Chapter"},
        fields=["parent", "chapter_role"],
    )
    for row in rows:
        mapped = frappe.get_all(
            "Chapter Role Profile Mapping",
            filters={"parent": row.parent, "chapter_role": row.chapter_role, "role_profile": profile},
            pluck="name",
        )
        if mapped or frappe.db.get_value("Chapter", row.parent, "default_board_role_profile") == profile:
            chapters.add(row.parent)
    return [
        {"kind": "seat", "text": _("the chapter {0}").format(_shown(c, markup))} for c in sorted(chapters)
    ]
