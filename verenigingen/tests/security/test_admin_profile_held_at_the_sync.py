"""Only administrators make someone an administrator: the rule sits in the role profile sync.

A derived role profile that carries System Manager or Verenigingen Administrator is applied by
`sync_user_role_profile` only when the user already holds every such role, or an administrator
confirmed that profile for that one account (the dry run shows what it gives and why, the grant names it).
Otherwise the profile is left out, everything else is applied as usual, the save that led to the sync goes
through, and the administrators the endpoint accepts get one open ToDo per recipient, user and profile.
The ToDo is closed when the account holds the profile and cancelled when it is no longer derived.
Removals are never held back.

Every case reads the answer from the database: does the target user HOLD an administrator role, and
(for a controls) does the harmless profile of the same route arrive. People are provisioned through
the application's own saves (Chapter, Team, Volunteer, Member); the administrator's mapping is stored
with ``db.set_value`` as in the sibling module (saving the Chapter would sync its holders at once).
The scheduler is simulated by setting ``frappe.local.job`` for Administrator, which is what Frappe's
job runner does for every background job.
"""

from contextlib import contextmanager
from unittest import mock

import frappe
from frappe.utils import today

from verenigingen.services.member.account.user_role_profile_calculator import (
    invalidate_profile_config_cache,
    recalculate_user_role_profile,
    sync_role_profiles_for_users,
    sync_user_role_profile,
)
from verenigingen.tests.security.test_admin_profile_for_new_holders import (
    ADMIN,
    ADMIN_ONLY,
    HARMLESS,
    AdminProfileForNewHoldersBase,
)

HARMLESS_ROLE = "Verenigingen Chapter Board Member"
STAFF_PROFILE = "Verenigingen Staff"


class HeldProfileBase(AdminProfileForNewHoldersBase):
    def _person(self, tag, first_name=None):
        email = self._staffadmin_user(tag, profile="Verenigingen Member")
        member = self.create_test_member(first_name=first_name or tag, last_name="Held", email=email, user=email)
        volunteer = self.create_test_volunteer(member.name)
        return frappe._dict(user=email, member=member.name, volunteer=volunteer.name)

    @contextmanager
    def _job_as(self, user):
        """Run inside a background job for ``user``: the marker Frappe's job runner sets for every job."""
        previous = getattr(frappe.local, "job", None)
        # Mock justified: Frappe runtime context (what the job runner sets); the rule under test is not faked.
        frappe.local.job = frappe._dict(method="test", user=user)
        try:
            yield
        finally:
            # Mock justified: restoring the Frappe runtime context set above.
            frappe.local.job = previous

    def _scheduler(self):
        """Administrator inside a background job: what the nightly sweep runs as."""
        return self._job_as("Administrator")

    def _grant_as_admin(self, user, actor=None):
        """The one route that gives an administrator profile: an administrator sees what it gives and confirms."""
        return self._confirm_and_grant(actor or self.personas["admin"], user)

    def _grant_named(self, user, names, actor=None):
        """The grant call with the profiles ``names``, whatever a dry run showed, for the account's member."""
        member = frappe.db.get_value("Member", {"user": user}, "name")
        return self._call_as_user(
            actor or self.personas["admin"],
            lambda: recalculate_user_role_profile(user, grant_profiles=names, member=member),
        )

    def _preview(self, user, actor=None):
        return self._call_as_user(
            actor or self.personas["admin"], lambda: recalculate_user_role_profile(user, dry_run=1)
        )

    def _held_back(self, tag="todo", user_first_name=None, profile=ADMIN, person=None, notes=None):
        team = self._team(profile)
        person = person or self._person(tag, first_name=user_first_name)
        self._add_to_team(team, person, notes)
        return team, person

    def _add_to_team(self, team, person, notes=None):
        doc = frappe.get_doc("Team", team.name)
        row = self._member_row(person.volunteer)
        if notes:
            row["notes"] = notes
        doc.append("team_members", row)
        self._call_as_user(self.personas["staff"], lambda: self._save_as_app_code(doc))

    def _end_seat(self, team, person):
        frappe.db.set_value("Team Member", {"parent": team.name, "volunteer": person.volunteer}, "status", "Completed")

    def _sm_only_profile(self):
        return frappe.get_doc(
            {
                "doctype": "Role Profile",
                "role_profile": f"HP SM only {frappe.generate_hash(length=5)}",
                "roles": [{"role": "System Manager"}],
            }
        ).insert().name

    def _two_held(self):
        """An account with two administrator profiles held back; the sync offers the higher one first."""
        other = self._sm_only_profile()
        _team, person = self._held_back()
        self._add_to_team(self._team(other), person)
        plain = self._call_as_user(self.personas["staff"], lambda: sync_user_role_profile(person.user, dry_run=True))
        first, second = plain["held_profiles"][:2]
        self.assertEqual({first, second}, {ADMIN, other}, "fixture: both are held back")
        return person, first, second

    def _profiles(self, user):
        return sorted(r.role_profile for r in frappe.get_doc("User", user).role_profiles)

    def _text_for(self, user, recipient, needle=""):
        return next(
            t.description
            for t in self._todos_with_status(user, "Open")
            if t.allocated_to == recipient and needle in t.description
        )

    def _todos_with_status(self, user, status):
        return frappe.get_all(
            "ToDo",
            filters={"reference_type": "User", "reference_name": user, "status": status},
            fields=["name", "allocated_to", "description"],
        )

    def _nightly_for(self, user):
        with self._scheduler():
            return sync_role_profiles_for_users([user], nightly=True)

    def _map_chapter(self, chapter, profile):
        frappe.db.set_value("Chapter", chapter, "default_board_role_profile", profile)
        invalidate_profile_config_cache("chapter", chapter)

    def _team(self, profile, status="Active", association_wide=0, name="HP team"):
        return frappe.get_doc(
            {
                "doctype": "Team",
                "team_name": f"{name} {frappe.generate_hash(length=6)}",
                "status": status,
                "team_type": "Project Team",
                "start_date": today(),
                "is_association_wide": association_wide,
                "default_role_profile": profile,
            }
        ).insert()

    def _member_row(self, volunteer, role="Team Member"):
        return {"volunteer": volunteer, "team_role": role, "from_date": today(), "status": "Active", "is_active": 1}

    def _todos(self, user):
        return frappe.get_all(
            "ToDo",
            filters={"reference_type": "User", "reference_name": user, "status": "Open"},
            fields=["allocated_to", "description"],
        )

    def _admin_held(self, user):
        return ADMIN_ONLY & self._held(user)

    def _holds_profile(self, user, profile):
        return profile in [r.role_profile for r in frappe.get_doc("User", user).role_profiles]


class TestEveryRouteLeavesTheAdministratorProfileOut(HeldProfileBase):
    """Each route below made someone an administrator at the hands of a person below administrator level."""

    def _seat_added(self, profile):
        chapter = self.create_test_chapter()
        seated = self.create_test_board_member(chapter.name)
        self._map_chapter(chapter.name, profile)
        target = self._person("seatadd")

        def run():
            def route():
                doc = frappe.get_doc("Chapter", chapter.name)
                doc.append("board_members", self._seat_row(chapter, target, seated.chapter_role))
                doc.save()

            return self._try(seated.user, route)

        return target.user, run, HARMLESS_ROLE

    def _seat_through_the_volunteer_record(self, profile):
        chapter = self.create_test_chapter()
        seat = self.create_test_board_member(chapter.name)
        self._map_chapter(chapter.name, profile)
        target = self._staffadmin_user("viavol", profile="Verenigingen Member")
        member = self.create_test_member(first_name="Viavol", last_name="Held", email=target, user=target)

        def run():
            def route():
                volunteer = frappe.get_doc("Volunteer", seat.volunteer)
                volunteer.member = member.name
                volunteer.save()

            return self._try(self.personas["staff"], route)

        return target, run, HARMLESS_ROLE

    def _seat_through_the_member_record(self, profile):
        chapter = self.create_test_chapter()
        seat = self.create_test_board_member(chapter.name)
        self._map_chapter(chapter.name, profile)
        target = self._staffadmin_user("muser", profile="Verenigingen Member")

        def run():
            def route():
                member = frappe.get_doc("Member", seat.member)
                member.user = target
                member.save()

            went_through = self._try(self.personas["staff"], route)
            self._nightly_for(target)
            return went_through

        return target, run, HARMLESS_ROLE

    def _team_place_through_the_volunteer_record(self, profile):
        team = self._team(profile)
        first, second = self._person("tm1"), self._person("tm2")
        team.append("team_members", self._member_row(first.volunteer))
        team.save()
        frappe.db.delete("Volunteer", second.volunteer)

        def run():
            def route():
                volunteer = frappe.get_doc("Volunteer", first.volunteer)
                volunteer.member = second.member
                volunteer.save()

            went_through = self._try(self.personas["staff"], route)
            self._nightly_for(second.user)
            return went_through

        return second.user, run, HARMLESS_ROLE

    def _team_lead_activated(self, profile):
        person = self._person("lead")
        role = f"Lead {frappe.generate_hash(length=5)}"
        frappe.get_doc({"doctype": "Team Role", "role_name": role, "is_team_leader": 1, "is_active": 1}).insert()
        team = self._team(profile, status="Inactive")
        # the lead of an inactive team, written without the hooks a save would run
        frappe.get_doc(
            {"doctype": "Team Member", "parent": team.name, "parenttype": "Team", "parentfield": "team_members",
             **self._member_row(person.volunteer, role)}
        ).db_insert()
        frappe.db.set_value("Team", team.name, "team_lead", person.user)

        def run():
            def route():
                doc = frappe.get_doc("Team", team.name)
                doc.status = "Active"
                self._save_as_app_code(doc)

            went_through = self._try(self.personas["volunteer"], route)
            self._nightly_for(person.user)
            return went_through

        return person.user, run, HARMLESS_ROLE

    def _association_wide_switched(self, profile):
        chapter = self.create_test_chapter()
        self._map_chapter(chapter.name, HARMLESS)
        person = self._person("wide")
        doc = frappe.get_doc("Chapter", chapter.name)
        seat = self.create_test_board_member(chapter.name)
        doc.reload()
        doc.append("board_members", self._seat_row(chapter, person, seat.chapter_role))
        self._save_as_app_code(doc)
        team = self._team(profile)
        team.append("team_members", self._member_row(person.volunteer))
        team.save()

        def run():
            def route():
                doc = frappe.get_doc("Team", team.name)
                doc.is_association_wide = 1
                self._save_as_app_code(doc)

            went_through = self._try(self.personas["volunteer"], route)
            self._nightly_for(person.user)
            return went_through

        # the seat already gives HARMLESS_ROLE, so the control is the one role only the team profile adds
        return person.user, run, "Verenigingen Staff" if profile == STAFF_PROFILE else HARMLESS_ROLE

    def _membership_type_mapped(self, profile):
        from verenigingen.utils.membership_type_role_profile import sync_member_role_profile

        target = self._person("mtype")
        membership_type = self.create_test_membership_type()
        frappe.db.set_value("Membership Type", membership_type.name, "role_profile", profile)
        frappe.db.set_value("Member", target.member, "current_membership_type", membership_type.name)

        def run():
            # the amendment is applied by a job as Administrator (a person without User write cannot reach it)
            with self._scheduler():
                sync_member_role_profile(target.member)
            return True

        return target.user, run, HARMLESS_ROLE

    def _account_request_with_mapped_profile(self, profile):
        from verenigingen.services.member.account.account_creation_manager import AccountCreationManager

        email = f"acr-{frappe.generate_hash(length=6)}0@example.com"
        member = self.create_test_member(first_name="Acr", last_name="Held", email=email)
        request = frappe.get_doc(
            {
                "doctype": "Account Creation Request",
                "email": email,
                "full_name": "Acr Held",
                "priority": "Normal",
                "business_justification": "held profile",
                "request_type": "Member",
                "source_record": member.name,
                "role_profile": profile,
            }
        )
        request.append("requested_roles", {"role": "Verenigingen Member"})
        request.insert()

        def run():
            with self._scheduler():
                AccountCreationManager(request.name).process_complete_pipeline()
            return True

        return email, run, HARMLESS_ROLE

    # the harmless profile and the role that proves it arrived, where the default (a board member) does not fit:
    # an Account Creation Request records built-in profiles as the sync's own, so a recalculation takes them back
    CONTROLS = {
        "_association_wide_switched": (STAFF_PROFILE, "Verenigingen Staff"),
        "_account_request_with_mapped_profile": ("Verenigingen Auditor", "Verenigingen Auditor"),
    }

    ROUTES = (
        "_seat_added",
        "_seat_through_the_volunteer_record",
        "_seat_through_the_member_record",
        "_team_place_through_the_volunteer_record",
        "_team_lead_activated",
        "_association_wide_switched",
        "_membership_type_mapped",
        "_account_request_with_mapped_profile",
    )

    def test_a_person_below_administrator_level_cannot_make_someone_an_administrator_by_any_route(self):
        for name in self.ROUTES:
            with self.subTest(route=name):
                target, run, _role = getattr(self, name)(ADMIN)
                self.assertFalse(self._admin_held(target), "fixture: the target starts without the roles")
                self.assertTrue(run(), "the save itself goes through, nothing is refused")
                self.assertFalse(self._admin_held(target), f"{name}: the target must not hold an administrator role")
                self.assertTrue(self._todos(target), f"{name}: administrators are told")

    def test_control_the_same_routes_under_a_harmless_profile_deliver_it(self):
        for name in self.ROUTES:
            with self.subTest(route=name):
                profile, role = self.CONTROLS.get(name, (HARMLESS, HARMLESS_ROLE))
                target, run, _role = getattr(self, name)(profile)
                self.assertTrue(run())
                self.assertIn(role, self._held(target), f"{name}: the harmless profile arrives")
                self.assertFalse(self._admin_held(target))
                self.assertFalse(self._todos(target), "no ToDo for a harmless profile")


class TestNoSessionGrantsOnItsOwn(HeldProfileBase):
    def _seat_someone_as(self, actor, profile=ADMIN):
        chapter = self.create_test_chapter()
        seated = self.create_test_board_member(chapter.name)
        self._map_chapter(chapter.name, profile)
        target = self._person("who")

        def route():
            doc = frappe.get_doc("Chapter", chapter.name)
            doc.append("board_members", self._seat_row(chapter, target, seated.chapter_role))
            doc.save()

        self.assertTrue(self._try(actor, route))
        return target

    def test_seating_never_gives_the_roles_not_even_when_an_administrator_seats(self):
        for persona in ("admin", "admin_role_only"):
            with self.subTest(persona=persona):
                target = self._seat_someone_as(self.personas[persona])
                self.assertFalse(self._admin_held(target.user))
                self.assertTrue(self._todos(target.user))

    def test_an_administrators_recalculation_of_that_account_gives_them_and_closes_the_todos(self):
        target = self._seat_someone_as(self.personas["staff"])
        self.assertTrue(self._todos(target.user), "fixture: held back and reported")
        self._grant_as_admin(target.user)
        self.assertLessEqual(ADMIN_ONLY, self._held(target.user))
        self.assertFalse(self._todos(target.user), "no open ToDo is left for it")

    def test_the_button_endpoint_is_for_holders_of_an_administrator_role_profile(self):
        """A bare administrator role without a profile is capped below the critical tier: use the profile."""
        target = self._seat_someone_as(self.personas["staff"])
        with self.assertRaises(frappe.PermissionError):
            self._grant_as_admin(target.user, self.personas["admin_role_only"])
        self.assertFalse(self._admin_held(target.user))

    def test_a_recalculation_by_someone_below_administrator_level_gives_nothing(self):
        for persona in ("treasurer", "nbm"):
            with self.subTest(persona=persona):
                target = self._seat_someone_as(self.personas["staff"])
                self._grant_named(target.user, [ADMIN], self.personas[persona])
                self.assertFalse(self._admin_held(target.user))

    def test_a_recalculation_in_a_job_does_not_give_them(self):
        target = self._seat_someone_as(self.personas["staff"])
        with self._scheduler():
            self._grant_named(target.user, [ADMIN], "Administrator")
        self.assertFalse(self._admin_held(target.user))

    def test_everyone_below_administrator_level_is_held_back(self):
        for persona in ("staff", "treasurer", "nbm"):
            with self.subTest(persona=persona):
                target = self._seat_someone_as(self.personas[persona])
                self.assertFalse(self._admin_held(target.user))

    def test_administrator_inside_a_scheduled_job_does_not_newly_give_the_roles(self):
        chapter = self.create_test_chapter()
        seated = self.create_test_board_member(chapter.name)
        self._map_chapter(chapter.name, ADMIN)
        target = self._person("sched")
        doc = frappe.get_doc("Chapter", chapter.name)
        doc.append("board_members", self._seat_row(chapter, target, seated.chapter_role))
        with self._scheduler():
            doc.save()
        self.assertFalse(self._admin_held(target.user))
        self._nightly_for(target.user)
        self.assertFalse(self._admin_held(target.user), "the nightly sweep does not give it either")

    def test_administrator_and_a_named_administrator_in_a_job_do_not_give_them_by_seating_either(self):
        for label, actor in (("Administrator", "Administrator"), ("named in a job", self.personas["admin"])):
            with self.subTest(actor=label):
                with self._job_as(actor):
                    target = self._seat_someone_as(actor)
                self.assertFalse(self._admin_held(target.user))


class TestExistingHoldersKeepTheRoles(HeldProfileBase):
    def _holder(self):
        chapter = self.create_test_chapter()
        seated = self.create_test_board_member(chapter.name)
        self._map_chapter(chapter.name, ADMIN)
        holder = self._person("holder")
        doc = frappe.get_doc("Chapter", chapter.name)
        doc.append("board_members", self._seat_row(chapter, holder, seated.chapter_role))
        self._call_as_user(self.personas["staff"], doc.save)
        self._grant_as_admin(holder.user)
        self.assertLessEqual(ADMIN_ONLY, self._held(holder.user), "fixture: given by an administrator")
        return chapter, seated, holder

    def test_the_nightly_sync_keeps_them(self):
        _chapter, _seated, holder = self._holder()
        self._nightly_for(holder.user)
        self.assertLessEqual(ADMIN_ONLY, self._held(holder.user))

    def test_a_sync_by_staff_keeps_them(self):
        _chapter, _seated, holder = self._holder()
        self._call_as_user(self.personas["staff"], lambda: sync_user_role_profile(holder.user))
        self.assertLessEqual(ADMIN_ONLY, self._held(holder.user))

    def test_a_seat_change_elsewhere_keeps_them_and_holds_back_only_the_new_seat(self):
        chapter, seated, holder = self._holder()
        newcomer = self._person("elsewhere")

        def route():
            doc = frappe.get_doc("Chapter", chapter.name)
            doc.append("board_members", self._seat_row(chapter, newcomer, seated.chapter_role))
            doc.save()

        self.assertTrue(self._try(self.personas["staff"], route))
        self.assertLessEqual(ADMIN_ONLY, self._held(holder.user))
        self.assertFalse(self._admin_held(newcomer.user))

    def test_a_holder_whose_seat_ends_loses_the_profile_whoever_ends_it(self):
        chapter, _seated, holder = self._holder()

        def route():
            doc = frappe.get_doc("Chapter", chapter.name)
            for row in doc.board_members:
                if row.volunteer == holder.volunteer:
                    row.is_active = 0
            doc.save()

        self.assertTrue(self._try(self.personas["staff"], route))
        self._call_as_user(self.personas["staff"], lambda: sync_user_role_profile(holder.user))
        self.assertFalse(self._admin_held(holder.user))
        self.assertFalse(self._holds_profile(holder.user, ADMIN))

    def test_a_removal_is_not_held_back_by_the_rule_in_the_scheduler_either(self):
        chapter, _seated, holder = self._holder()
        frappe.db.set_value(
            "Chapter Board Member", {"parent": chapter.name, "volunteer": holder.volunteer}, "is_active", 0
        )
        self._nightly_for(holder.user)
        self.assertFalse(self._admin_held(holder.user))


class TestSuspensionAndEnabling(HeldProfileBase):
    def _holder_without_profile(self):
        """An administrator holder whose profile and roles were taken while the account was off."""
        team = self._team(ADMIN)
        holder = self._person("susp")
        doc = frappe.get_doc("Team", team.name)
        doc.append("team_members", self._member_row(holder.volunteer))
        self._call_as_user(self.personas["staff"], lambda: self._save_as_app_code(doc))
        self._grant_as_admin(holder.user)
        self.assertLessEqual(ADMIN_ONLY, self._held(holder.user), "fixture: given by an administrator")
        user = frappe.get_doc("User", holder.user)
        user.set("role_profiles", [{"role_profile": "Verenigingen Member"}])
        user.enabled = 0
        user.save()
        self.assertFalse(self._admin_held(holder.user), "fixture: roles gone while off")
        return holder

    def _reactivate(self, holder):
        from verenigingen.services.termination.termination_integration import reactivate_user_account_safe

        return reactivate_user_account_safe(holder.member, "appeal upheld")

    def test_the_place_comes_back_but_the_roles_only_through_an_administrator(self):
        holder = self._holder_without_profile()
        with self._scheduler():
            self.assertTrue(self._reactivate(holder))
        self.assertTrue(frappe.db.get_value("User", holder.user, "enabled"))
        self.assertFalse(self._admin_held(holder.user))
        self.assertTrue(frappe.db.exists("Team Member", {"volunteer": holder.volunteer, "status": "Active"}))
        self.assertEqual(len([t for t in self._todos(holder.user) if t.allocated_to == self.personas["admin"]]), 1)

    def test_lifting_a_suspension_holds_the_roles_even_when_an_administrator_does_it(self):
        holder = self._holder_without_profile()
        self._call_as_user(self.personas["admin"], lambda: self._reactivate(holder))
        self.assertTrue(frappe.db.get_value("User", holder.user, "enabled"))
        self.assertFalse(self._admin_held(holder.user))
        self.assertTrue(self._todos(holder.user))

    def test_the_recalculation_button_gives_them_back_after_the_suspension(self):
        holder = self._holder_without_profile()
        self._call_as_user(self.personas["admin"], lambda: self._reactivate(holder))
        self._grant_as_admin(holder.user)
        self.assertLessEqual(ADMIN_ONLY, self._held(holder.user))

    def test_a_suspension_of_an_administrator_holder_is_still_refused_by_the_staff_protection(self):
        from verenigingen.services.termination.termination_integration import suspend_member_safe

        team = self._team(ADMIN)
        holder = self._person("prot")
        doc = frappe.get_doc("Team", team.name)
        doc.append("team_members", self._member_row(holder.volunteer))
        self._call_as_user(self.personas["staff"], lambda: self._save_as_app_code(doc))
        self._grant_as_admin(holder.user)
        self._call_as_user(self.personas["staff"], lambda: suspend_member_safe(holder.member, "test"))
        self.assertTrue(frappe.db.get_value("User", holder.user, "enabled"), "protected: left untouched")
        self.assertLessEqual(ADMIN_ONLY, self._held(holder.user))


class TestTheToDo(HeldProfileBase):
    def test_one_open_todo_per_recipient_after_three_nightly_runs(self):
        _team, person = self._held_back()
        before = self._todos(person.user)
        for _ in range(3):
            self._nightly_for(person.user)
        todos = self._todos(person.user)
        self.assertEqual(len(todos), len(before))
        recipients = [t.allocated_to for t in todos]
        self.assertEqual(len(recipients), len(set(recipients)), "one per administrator")
        self.assertIn(self.personas["admin"], recipients)
        self.assertNotIn(person.user, recipients)
        self.assertNotIn("Guest", recipients)

    def test_the_text_names_the_person_the_account_the_source_and_what_to_do(self):
        team, person = self._held_back()
        text = next(t.description for t in self._todos(person.user) if t.allocated_to == self.personas["admin"])
        full_name = frappe.db.get_value("User", person.user, "full_name")
        for needle in (full_name, person.user, team.name, ADMIN, "User form"):
            self.assertIn(needle, text)

    def test_the_text_is_escaped(self):
        _team, person = self._held_back(user_first_name="D'Arc")
        text = next(t.description for t in self._todos(person.user))
        self.assertIn("D&apos;Arc", text)
        self.assertNotIn("D'Arc", text)

    def test_a_disabled_account_gets_no_todo(self):
        team = self._team(ADMIN)
        person = self._person("off")
        frappe.db.set_value("User", person.user, "enabled", 0)
        doc = frappe.get_doc("Team", team.name)
        doc.append("team_members", self._member_row(person.volunteer))
        self._call_as_user(self.personas["staff"], lambda: self._save_as_app_code(doc))
        self._nightly_for(person.user)
        self.assertFalse(self._todos(person.user))

    def _give_directly(self, user, roles):
        """Roles beside the profiles, the way an administrator's grant survives a profile re-derivation."""
        from verenigingen.utils.user_role_grant import ensure_role_survives_profile_resync

        for role in roles:
            ensure_role_survives_profile_resync(user, role)

    def test_after_an_administrator_gave_the_profile_by_hand_the_todos_are_closed_and_none_is_written_again(self):
        _team, person = self._held_back()
        count = len(self._todos(person.user))
        self.assertTrue(count)
        user = frappe.get_doc("User", person.user)
        user.append("role_profiles", {"role_profile": ADMIN})
        self._call_as_user(self.personas["admin"], user.save)
        self.assertLessEqual(ADMIN_ONLY, self._held(person.user), "fixture: given on the User form")
        self.assertEqual(len(self._todos(person.user)), count, "fixture: nothing has run the sync yet")
        for _ in range(2):
            self._nightly_for(person.user)
        self.assertFalse(self._todos(person.user), "the account holds it now: nothing is left open")
        self.assertEqual(len(self._todos_with_status(person.user, "Closed")), count)
        self.assertLessEqual(ADMIN_ONLY, self._held(person.user), "the nightly sync leaves it in place")
        self.assertTrue(self._holds_profile(person.user, ADMIN))

    def test_a_user_who_already_holds_both_roles_gets_the_profile_applied_by_the_scheduler(self):
        _team, person = self._held_back()
        before = len(self._todos(person.user))
        self._give_directly(person.user, sorted(ADMIN_ONLY))
        self._nightly_for(person.user)
        self.assertTrue(self._holds_profile(person.user, ADMIN))
        self.assertLessEqual(ADMIN_ONLY, self._held(person.user))
        self.assertTrue(before)
        self.assertFalse(self._todos(person.user), "applied, so the open ToDos are closed")

    def test_holding_only_one_of_the_two_roles_is_not_enough(self):
        _team, person = self._held_back()
        self._give_directly(person.user, ["System Manager"])
        self._nightly_for(person.user)
        self.assertNotIn(ADMIN, self._held(person.user))
        self.assertFalse(self._holds_profile(person.user, ADMIN))

    def test_a_plain_sync_by_an_administrator_applies_nothing_but_the_recalculation_does(self):
        _team, person = self._held_back()
        self._call_as_user(self.personas["admin"], lambda: sync_user_role_profile(person.user))
        self.assertFalse(self._admin_held(person.user))
        self._grant_as_admin(person.user)
        self.assertLessEqual(ADMIN_ONLY, self._held(person.user))

    def _closed_todos(self, user):
        return frappe.get_all(
            "ToDo", filters={"reference_type": "User", "reference_name": user, "status": "Closed"}, pluck="name"
        )

    def test_the_nightly_sync_writes_no_new_todo_while_one_is_open_or_closed(self):
        _team, person = self._held_back()
        for name in [t.name for t in frappe.get_all("ToDo", filters={"reference_name": person.user}, fields=["name"])]:
            frappe.db.set_value("ToDo", name, "status", "Closed")
        self._nightly_for(person.user)
        self.assertFalse(self._todos(person.user), "an administrator who closed it is not told again every night")

    def test_the_nightly_sync_does_not_count_a_cancelled_todo(self):
        _team, person = self._held_back()
        for name in [t.name for t in frappe.get_all("ToDo", filters={"reference_name": person.user}, fields=["name"])]:
            frappe.db.set_value("ToDo", name, "status", "Cancelled")
        self._nightly_for(person.user)
        self.assertTrue(self._todos(person.user), "a cancelled ToDo is no answer for a seat that still gives the profile")

    def test_a_new_change_by_a_person_writes_a_new_todo_when_the_old_one_was_dismissed(self):
        _team, person = self._held_back()
        for name in [t.name for t in frappe.get_all("ToDo", filters={"reference_name": person.user}, fields=["name"])]:
            frappe.db.set_value("ToDo", name, "status", "Cancelled")
        self._call_as_user(self.personas["staff"], lambda: sync_user_role_profile(person.user))
        self.assertTrue(self._todos(person.user))

    def test_the_text_says_what_the_button_is_and_that_a_given_role_stays(self):
        _team, person = self._held_back()
        text = next(t.description for t in self._todos(person.user) if t.allocated_to == self.personas["admin"])
        self.assertIn("Recalculate role profile", text)
        self.assertIn("does not go away by itself", text)
        self.assertIn("System Manager and Verenigingen Administrator", text)

    def test_a_role_profile_with_only_system_manager_is_held_too(self):
        profile = frappe.get_doc(
            {
                "doctype": "Role Profile",
                "role_profile": f"HP SM only {frappe.generate_hash(length=5)}",
                "roles": [{"role": "System Manager"}],
            }
        ).insert()
        team = self._team(profile.name)
        person = self._person("smonly")
        doc = frappe.get_doc("Team", team.name)
        doc.append("team_members", self._member_row(person.volunteer))
        self._call_as_user(self.personas["staff"], lambda: self._save_as_app_code(doc))
        self.assertNotIn("System Manager", self._held(person.user))
        self.assertTrue(self._todos(person.user))

    def test_an_administrator_profile_in_a_slot_that_is_not_the_headline_is_held_too(self):
        chapter = self.create_test_chapter()
        seat = self.create_test_board_member(chapter.name)
        self._map_chapter(chapter.name, ADMIN)
        person = self._person("slot")
        wide = self._team(STAFF_PROFILE, association_wide=1)
        wide.append("team_members", self._member_row(person.volunteer))
        wide.save()

        def route():
            doc = frappe.get_doc("Chapter", chapter.name)
            doc.append("board_members", self._seat_row(chapter, person, seat.chapter_role))
            doc.save()

        self.assertTrue(self._try(self.personas["staff"], route))
        self.assertIn("Verenigingen Staff", self._held(person.user), "fixture: Staff is the headline")
        self.assertFalse(self._admin_held(person.user))
        self.assertTrue(self._todos(person.user))

    def test_reporting_for_a_disabled_account_writes_no_todo_and_for_an_enabled_one_it_does(self):
        from verenigingen.services.member.account.admin_profile_hold import report_held_profiles

        off, on = self._person("repoff"), self._person("repon")
        frappe.db.set_value("User", off.user, "enabled", 0)
        report_held_profiles(off.user, [ADMIN])
        report_held_profiles(on.user, [ADMIN])
        self.assertFalse(self._todos(off.user))
        self.assertTrue(self._todos(on.user))

    def test_everything_else_is_applied_while_the_administrator_profile_is_held_back(self):
        _team, person = self._held_back()
        self.assertIn("Verenigingen Member", self._held(person.user))
        self.assertTrue(self._holds_profile(person.user, "Verenigingen Volunteer"), "the next best derived profile")

    def test_a_failure_in_the_judgment_leaves_the_administrator_profile_out_and_blocks_nothing(self):
        original = frappe.get_all

        def failing(doctype, *args, **kwargs):
            filters = kwargs.get("filters") or {}
            if doctype == "Has Role" and isinstance(filters, dict) and filters.get("parenttype") == "Role Profile":
                raise RuntimeError("lookup failed")
            return original(doctype, *args, **kwargs)

        team = self._team(ADMIN)
        person = self._person("fault")
        doc = frappe.get_doc("Team", team.name)
        doc.append("team_members", self._member_row(person.volunteer))
        self._call_as_user(self.personas["staff"], lambda: self._save_as_app_code(doc))
        # Mock justified: fault injection at the lookup layer (Frappe runtime), the rule itself runs for real.
        with mock.patch("frappe.get_all", side_effect=failing):
            self._grant_as_admin(person.user)
        self.assertTrue(frappe.db.exists("Team Member", {"parent": team.name, "volunteer": person.volunteer}))
        self.assertFalse(self._admin_held(person.user), "an administrator recalculated, but the judgment failed")


class TestTheUserFormButton(HeldProfileBase):
    METHOD = "verenigingen.services.member.account.user_role_profile_calculator.recalculate_user_role_profile"

    def _script(self):
        import os

        import verenigingen
        from verenigingen.hooks.doctypes import doctype_js

        path = os.path.join(os.path.dirname(verenigingen.__file__), doctype_js["User"])
        with open(path) as handle:
            return handle.read()

    def test_the_user_form_loads_a_script_that_calls_the_whitelisted_recalculation(self):
        script = self._script()
        self.assertIn(self.METHOD, script)
        self.assertIn(frappe.get_attr(self.METHOD), frappe.whitelisted)

    def test_the_button_is_for_administrators_only_confirms_and_escapes_the_names(self):
        script = self._script().replace("'", '"')
        self.assertIn('frappe.user.has_role(["System Manager", "Verenigingen Administrator"])', script)
        self.assertIn("frappe.confirm(", script)
        self.assertIn("esc(frm.doc.name)", script)
        self.assertIn("esc(frm.doc.full_name", script)
        self.assertIn("const esc = (value) => frappe.utils.escape_html(", script)

    def test_the_button_asks_for_the_dry_run_first_and_names_what_it_showed(self):
        script = self._script()
        self.assertLess(script.index("dry_run: 1"), script.index("frappe.confirm("))
        self.assertIn("grant_profiles: (preview.admin_profiles", script)
        self.assertIn("item.sources", script)


class TestEnablingTakesALeftoverAwayForAnyActor(HeldProfileBase):
    """An account that is enabled again loses a leftover profile whoever enables it; nothing else is let through."""

    def _leftover_staff_account(self):
        team = self._team(STAFF_PROFILE)
        person = self._person("leftover")
        doc = frappe.get_doc("Team", team.name)
        doc.append("team_members", self._member_row(person.volunteer))
        self._save_as_app_code(doc)
        self.assertIn("Verenigingen Staff", self._held(person.user), "fixture: the sync gave Staff and recorded it")
        # the membership ends and the account is switched off without the withdrawal running
        frappe.db.set_value("Team Member", {"parent": team.name, "volunteer": person.volunteer}, "status", "Completed")
        frappe.db.set_value("User", person.user, "enabled", 0)
        return person

    def _enable(self, person, extra=None):
        def route():
            account = frappe.get_doc("User", person.user)
            self._enabled = account
            account.enabled = 1
            if extra:
                extra(account)
            self._save_as_app_code(account)

        return route

    def test_an_actor_below_staff_enables_the_account_and_the_leftover_is_taken_away(self):
        person = self._leftover_staff_account()
        self._call_as_user(self.personas["member"], self._enable(person))
        self.assertTrue(frappe.db.get_value("User", person.user, "enabled"))
        self.assertNotIn("Verenigingen Staff", self._held(person.user))

    def test_control_the_same_actor_adding_another_guarded_role_in_that_save_is_still_refused(self):
        person = self._leftover_staff_account()
        route = self._enable(person, lambda account: account.append("roles", {"role": ADMIN}))
        with self.assertRaises(frappe.PermissionError):
            self._call_as_user(self.personas["member"], route)
        self.assertFalse(frappe.db.get_value("User", person.user, "enabled"))
        self.assertNotIn(ADMIN, self._held(person.user))

    def test_the_mark_is_not_left_behind_for_a_later_save(self):
        person = self._leftover_staff_account()
        self._call_as_user(self.personas["member"], self._enable(person))
        self.assertFalse(self._enabled.flags.get("leftover_role_withdrawals"), "used up by the judgment")
        self.assertFalse(frappe.flags.get("leftover_role_withdrawals"))

    def _marked_but_never_saved(self, person):
        """The enabling hook ran on a document (it took the leftover off and marked it); a later check refused the save."""
        from verenigingen.services.member.account.user_role_profile_calculator import (
            withdraw_leftovers_on_enabling,
        )

        doc = frappe.get_doc("User", person.user)
        doc.enabled = 1
        doc.load_doc_before_save()
        withdraw_leftovers_on_enabling(doc)
        self.assertNotIn(
            "Verenigingen Staff", [row.role_profile for row in doc.role_profiles], "fixture: the hook took it off"
        )
        return doc

    def _take_staff_profile_off(self, person):
        def route():
            account = frappe.get_doc("User", person.user)
            account.role_profiles = []
            account.roles = [row for row in account.roles if row.role != "Verenigingen Staff"]
            self._save_as_app_code(account)

        return route

    def test_after_a_refused_enabling_a_second_save_by_an_actor_below_staff_is_judged(self):
        person = self._leftover_staff_account()
        self._marked_but_never_saved(person)
        with self.assertRaises(frappe.PermissionError):
            self._call_as_user(self.personas["member"], self._take_staff_profile_off(person))
        self.assertIn("Verenigingen Staff", self._held(person.user))

    def test_the_mark_for_one_account_does_nothing_for_another(self):
        first, second = self._leftover_staff_account(), self._leftover_staff_account()
        self._marked_but_never_saved(first)
        with self.assertRaises(frappe.PermissionError):
            self._call_as_user(self.personas["member"], self._take_staff_profile_off(second))
        self.assertIn("Verenigingen Staff", self._held(second.user))

    def _take_staff_off_a_document_built_from_values(self, person, marked_by_code):
        """The save a request body leads to: a document built from a dict of values, here with a ``flags`` key."""
        from verenigingen.services.member.account.staff_admin_role_rule import allow_withdrawal

        def route():
            values = frappe.get_doc("User", person.user).as_dict()
            values["flags"] = {"leftover_role_withdrawals": ["Verenigingen Staff"]}
            account = frappe.get_doc(values)
            if marked_by_code:
                allow_withdrawal(account, ["Verenigingen Staff"])
            account.role_profiles = []
            account.roles = [row for row in account.roles if row.role != "Verenigingen Staff"]
            self._save_as_app_code(account)

        return route

    def test_a_flags_key_in_the_values_of_a_document_is_not_the_mark(self):
        person = self._leftover_staff_account()
        with self.assertRaises(frappe.PermissionError):
            self._call_as_user(
                self.personas["member"], self._take_staff_off_a_document_built_from_values(person, False)
            )
        self.assertIn("Verenigingen Staff", self._held(person.user))
        # control: the same save goes through once the code itself has marked that document
        self._call_as_user(self.personas["member"], self._take_staff_off_a_document_built_from_values(person, True))
        self.assertNotIn("Verenigingen Staff", self._held(person.user))


class TestTheGrantShowsWhatItGives(HeldProfileBase):
    """The dry run says what the grant would do and why; the grant gives that and nothing else."""

    def test_the_dry_run_lists_the_profile_its_roles_where_it_comes_from_and_the_member(self):
        team, person = self._held_back()
        shown = self._preview(person.user)
        self.assertIn(ADMIN, shown["profiles_added"])
        item = next(i for i in shown["admin_profiles"] if i["profile"] == ADMIN)
        self.assertEqual(item["roles"], sorted(ADMIN_ONLY))
        self.assertEqual(shown["admin_roles"]["added"], sorted(ADMIN_ONLY))
        self.assertEqual([part["kind"] for part in item["sources"]], ["team"])
        self.assertIn(team.name, item["sources"][0]["text"])
        self.assertEqual(item["member"], person.member)
        self.assertEqual(item["member_name"], frappe.db.get_value("Member", person.member, "full_name"))
        self.assertEqual(item["member_email"], person.user)
        self.assertEqual(shown["warnings"], [], "the member's e-mail is the account")
        self.assertFalse(self._admin_held(person.user), "a dry run changes nothing")

    def test_the_source_kinds_are_team_mijnrood_and_seat(self):
        _team, mijnrood = self._held_back("srcmr", notes="Added via MijnRood sync (event 1)")
        kinds = [p["kind"] for p in self._preview(mijnrood.user)["admin_profiles"][0]["sources"]]
        self.assertEqual(kinds, ["MijnRood"])
        chapter = self.create_test_chapter()
        seat = self.create_test_board_member(chapter.name)
        self._map_chapter(chapter.name, ADMIN)
        seated = self._person("srcseat")
        doc = frappe.get_doc("Chapter", chapter.name)
        doc.append("board_members", self._seat_row(chapter, seated, seat.chapter_role))
        self._call_as_user(self.personas["staff"], doc.save)
        kinds = [p["kind"] for p in self._preview(seated.user)["admin_profiles"][0]["sources"]]
        self.assertEqual(kinds, ["seat"])

    def test_the_dry_run_names_what_would_be_removed_and_the_administrator_roles_in_it(self):
        team, person = self._held_back()
        self._grant_as_admin(person.user)
        self.assertTrue(self._holds_profile(person.user, ADMIN), "fixture: given")
        self._end_seat(team, person)
        shown = self._preview(person.user)
        self.assertIn(ADMIN, shown["profiles_removed"])
        self.assertEqual(shown["admin_roles"]["removed"], sorted(ADMIN_ONLY))
        self.assertTrue(self._holds_profile(person.user, ADMIN), "a dry run changes nothing")

    def test_a_member_e_mail_that_is_not_the_account_gives_a_plain_warning_in_the_dry_run_and_the_todo(self):
        person = self._person("mailwarn")
        frappe.db.set_value("Member", person.member, "email", "someone.else@example.com")
        self._held_back(person=person)
        shown = self._preview(person.user)
        self.assertEqual(len(shown["warnings"]), 1)
        for needle in ("someone.else@example.com", person.user):
            self.assertIn(needle, shown["warnings"][0])
        text = self._text_for(person.user, self.personas["admin"])
        self.assertIn(shown["warnings"][0], text)
        self.assertIn(person.member, text)

    def test_the_todo_names_the_member_record_and_e_mail_and_has_no_warning_when_they_agree(self):
        _team, person = self._held_back()
        text = self._text_for(person.user, self.personas["admin"])
        self.assertIn(person.member, text)
        self.assertIn(frappe.db.get_value("Member", person.member, "full_name"), text)
        self.assertIn(f"e-mail address {person.user}", text)
        self.assertNotIn("is not the address of this account", text)

    def test_a_dry_run_by_someone_who_is_not_an_administrator_shows_no_grant_details(self):
        _team, person = self._held_back()
        shown = self._preview(person.user, self.personas["treasurer"])
        self.assertNotIn("admin_profiles", shown)

    def test_the_confirmation_names_what_a_full_grant_gives_and_nothing_more(self):
        person, first, _second = self._two_held()
        shown = [item["profile"] for item in self._preview(person.user)["admin_profiles"]]
        self.assertEqual(shown, [first])
        self._grant_as_admin(person.user)
        self.assertTrue(self._holds_profile(person.user, first))
        self.assertFalse(self._holds_profile(person.user, _second), "outranked by the one given")

    def test_the_grant_gives_only_the_profile_named_and_holds_the_other_as_usual(self):
        person, first, second = self._two_held()
        self._grant_named(person.user, [second])
        self.assertTrue(self._holds_profile(person.user, second))
        self.assertFalse(self._holds_profile(person.user, first), "derived, not named: held as usual")
        still_open = [t.description for t in self._todos_with_status(person.user, "Open")]
        self.assertTrue(still_open and all(f"role profile {first}." in text for text in still_open))
        closed = [t.description for t in self._todos_with_status(person.user, "Closed")]
        self.assertTrue(closed and all(f"role profile {second}." in text for text in closed))

    def test_without_the_argument_nothing_is_granted(self):
        _team, person = self._held_back()
        self._call_as_user(self.personas["admin"], lambda: recalculate_user_role_profile(person.user))
        self.assertFalse(self._admin_held(person.user))
        self.assertFalse(self._holds_profile(person.user, ADMIN))
        self.assertTrue(self._todos(person.user))

    def test_a_named_profile_that_is_no_longer_derived_is_refused_and_nothing_changes(self):
        team, person = self._held_back()
        names = [item["profile"] for item in self._preview(person.user)["admin_profiles"]]
        self._end_seat(team, person)
        before = (self._profiles(person.user), frappe.db.get_value("User", person.user, "modified"))
        with self.assertRaises(frappe.ValidationError) as refused:
            self._grant_named(person.user, names)
        self.assertIn("no longer applies", str(refused.exception))
        self.assertIn(person.user, str(refused.exception))
        self.assertEqual((self._profiles(person.user), frappe.db.get_value("User", person.user, "modified")), before)
        self.assertFalse(self._admin_held(person.user))

    def test_naming_a_profile_that_was_never_derived_is_refused_too(self):
        person = self._person("neverderived")
        with self.assertRaises(frappe.ValidationError):
            self._grant_named(person.user, [ADMIN])
        self.assertFalse(self._admin_held(person.user))

    def test_a_json_list_from_the_browser_works_like_a_list(self):
        _team, person = self._held_back()
        self._grant_named(person.user, frappe.as_json([ADMIN]))
        self.assertLessEqual(ADMIN_ONLY, self._held(person.user))


class TestWhoGetsTheToDo(HeldProfileBase):
    def test_only_administrators_the_endpoint_accepts_get_it(self):
        _team, person = self._held_back()
        recipients = {t.allocated_to for t in self._todos(person.user)}
        self.assertIn(self.personas["admin"], recipients)
        for persona in ("admin_role_only", "system_manager"):
            with self.subTest(persona=persona):
                self.assertNotIn(self.personas[persona], recipients)
                with self.assertRaises(frappe.PermissionError):
                    self._preview(person.user, self.personas[persona])
        self.assertIn("chooses the button", self._text_for(person.user, self.personas["admin"]))

    def test_when_the_endpoint_accepts_nobody_the_present_recipients_get_it_with_the_user_form_sentence(self):
        from verenigingen.utils.security.authorization_policy import AuthorizationPolicy

        # Mock justified: configuration fault injection (the policy table names no profile for any level), the
        # rule that decides who is accepted and who is told runs for real.
        with mock.patch.object(AuthorizationPolicy, "ROLE_PROFILE_SECURITY_MAPPING", {}):
            _team, person = self._held_back("nobody")
        recipients = {t.allocated_to for t in self._todos(person.user)}
        self.assertLessEqual({self.personas["admin"], self.personas["admin_role_only"]}, recipients)
        text = self._text_for(person.user, self.personas["admin_role_only"])
        self.assertIn("by a System Manager", text)
        self.assertNotIn("chooses the button", text)


class TestTheToDoLifecycle(HeldProfileBase):
    def test_a_grant_closes_the_open_todos_it_does_not_cancel_them(self):
        _team, person = self._held_back()
        count = len(self._todos(person.user))
        self._grant_as_admin(person.user)
        self.assertEqual(len(self._todos_with_status(person.user, "Closed")), count)
        self.assertFalse(self._todos_with_status(person.user, "Cancelled"))

    def test_closing_is_a_lasting_no_for_this_seat_and_a_new_seat_gives_a_new_todo(self):
        team, person = self._held_back()
        count = len(self._todos(person.user))
        for todo in self._todos_with_status(person.user, "Open"):
            frappe.db.set_value("ToDo", todo.name, "status", "Closed")
        self._nightly_for(person.user)
        self.assertFalse(self._todos(person.user), "closed is an answer for as long as the seat lasts")
        self._end_seat(team, person)
        self._nightly_for(person.user)
        self.assertEqual(len(self._todos_with_status(person.user, "Cancelled")), count)
        self.assertFalse(self._todos_with_status(person.user, "Closed"))
        self._add_to_team(self._team(ADMIN), person)
        self._nightly_for(person.user)
        self.assertEqual(len(self._todos(person.user)), count, "a new seat, a new ToDo")

    def test_a_seat_that_ends_cancels_the_open_and_the_closed_ones_for_that_profile_only(self):
        other = self._sm_only_profile()
        team, person = self._held_back()
        self._add_to_team(self._team(other), person)
        mine = [t for t in self._todos(person.user) if f"role profile {ADMIN}." in t.description]
        self.assertTrue(mine)
        frappe.db.set_value("ToDo", self._todos_with_status(person.user, "Open")[0].name, "status", "Closed")
        self._end_seat(team, person)
        self._nightly_for(person.user)
        left = self._todos_with_status(person.user, "Open") + self._todos_with_status(person.user, "Closed")
        self.assertTrue(left and all(f"role profile {other}." in t.description for t in left))
        cancelled = self._todos_with_status(person.user, "Cancelled")
        self.assertTrue(cancelled and all(f"role profile {ADMIN}." in t.description for t in cancelled))


class TestTheButtonSaysWhatHappened(HeldProfileBase):
    def _feedback(self, user, names=None, actor=None):
        if names is None:
            return self._grant_as_admin(user, actor)["feedback"]
        return self._grant_named(user, names, actor)["feedback"]

    def test_green_only_when_something_changed_and_nothing_was_held(self):
        _team, person = self._held_back()
        feedback = self._feedback(person.user)
        self.assertEqual(feedback["indicator"], "green")
        self.assertIn("recalculated", feedback["message"])

    def test_nothing_changed_is_not_green(self):
        _team, person = self._held_back()
        self._feedback(person.user)
        feedback = self._feedback(person.user)
        self.assertEqual(feedback["indicator"], "blue")
        self.assertIn("Nothing was changed", feedback["message"])

    def test_a_disabled_account_is_not_green_and_says_so_in_the_dry_run_and_the_call(self):
        _team, person = self._held_back()
        frappe.db.set_value("User", person.user, "enabled", 0)
        for feedback in (self._preview(person.user)["feedback"], self._feedback(person.user)):
            self.assertEqual(feedback["indicator"], "orange")
            self.assertIn("disabled", feedback["message"])

    def test_something_held_is_not_green_and_names_what_was_not_given(self):
        person, first, second = self._two_held()
        feedback = self._feedback(person.user, [second])
        self.assertEqual(feedback["indicator"], "orange")
        self.assertIn(first, feedback["message"])
        self.assertNotIn(f"{second},", feedback["message"])

    def test_no_argument_means_nothing_is_granted_and_it_says_so(self):
        person, first, _second = self._two_held()
        feedback = self._call_as_user(self.personas["admin"], lambda: recalculate_user_role_profile(person.user))[
            "feedback"
        ]
        self.assertEqual(feedback["indicator"], "orange")
        self.assertIn(first, feedback["message"])

    def test_a_failure_is_red(self):
        stranger = self._staffadmin_user("nomember", profile="Verenigingen Member")
        self.assertEqual(self._feedback(stranger)["indicator"], "red")
