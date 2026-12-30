"""Direct assignment of a privileged Role Profile needs an administrator (#1654).

Policy (maintainer, 2026-10-12): the Verenigingen Treasurer profile (payroll access
after #1606) is NATIONAL only. It is obtained through the national_board_chapter
mapping (#1616) or by a deliberate assignment by a System Manager or Verenigingen
Administrator, never by a heuristic and never by a holder of another national profile.

Before this fix:
  * get_recommended_role_profile() recommended Treasurer for every Staff user holding
    Accounts User, and the shipped Staff profile itself carried Accounts User (it no longer does; a user can
    still hold both, by hand or by another profile, which is the state built here).
  * the ADMIN-tier endpoints let holders of the Treasurer / National Board Member
    profiles (both CRITICAL in ROLE_PROFILE_SECURITY_MAPPING) assign ANY profile,
    "Verenigingen Administrator" (System Manager) included.

Entry points are driven the way the dispatcher drives them: frappe.is_whitelisted(fn),
then fn(...) under frappe.set_user(<real user holding the real profile>).

Probe shortcut, stated: the chapter / team mapping fixtures are saved through the real
document save as Administrator (national_board_chapter set), so the mapping is the one
an administrator could legitimately configure.
"""

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.constants import Roles

TREASURER = "Verenigingen Treasurer"
NBM = "Verenigingen National Board Member"
ADMIN_PROFILE = "Verenigingen Administrator"


class TestNationalProfileAssignmentGuard(VereningingenTestCase):
    def _make_user_holding_profile(self, profile, extra_roles=()):
        email = f"np1654-{frappe.generate_hash(length=8)}@example.com"
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "NP",
                "send_welcome_email": 0,
                "roles": [{"role": r} for r in extra_roles],
                "role_profiles": [{"role_profile": profile}] if profile else [],
            }
        ).insert(ignore_permissions=True)
        self.track_doc("User", user.name)
        return user.name

    def _profiles_of(self, email):
        return set(frappe.get_all("User Role Profile", filters={"parent": email}, pluck="role_profile"))

    def _call_as(self, actor, fn, *args, **kwargs):
        """Dispatcher-shaped call: whitelist check, then the function as `actor`."""
        frappe.is_whitelisted(fn)  # raises PermissionError when the dispatcher would refuse it
        previous = frappe.session.user
        frappe.set_user(actor)
        try:
            return fn(*args, **kwargs)
        finally:
            frappe.set_user(previous)

    def _assert_assignment_refused(self, actor, profile, fn, *args):
        """One exception type and the specific message for the reason: a national profile
        is refused as such, any other as a roles-held refusal. Both name the profile."""
        with self.assertRaises(frappe.PermissionError) as ctx:
            self._call_as(actor, fn, *args)
        if profile in (TREASURER, NBM):
            reason = "can only be assigned by a system manager"
        elif set(frappe.get_all("Has Role", filters={"parent": profile}, pluck="role")) & Roles.PAYROLL_ROLES:
            reason = "grants payroll access"
        else:
            reason = "grants roles you do not hold"
        message = str(ctx.exception).lower()
        self.assertIn(f"'{profile}'".lower(), message)
        self.assertIn(reason, message)

    # -- the heuristic ------------------------------------------------------

    def _staff_member_with_accounts_user(self):
        email = f"np1654-s-{frappe.generate_hash(length=8)}@example.com"
        self.create_test_user(email, roles=[Roles.VERENIGINGEN_STAFF, "Accounts User"])
        self.create_test_member(user=email, chapter=False)
        return email

    def test_the_staff_member_really_holds_accounts_user(self):
        """Control: the premise of the heuristic bug. If this fails the tests below prove nothing. It used to
        ask the Staff profile; that profile no longer carries the role, so the user of the tests is asked."""
        self.assertIn("Accounts User", frappe.get_roles(self._staff_member_with_accounts_user()))

    def test_auto_assign_never_hands_out_the_treasurer_profile(self):
        from verenigingen.setup.role_profile_setup import auto_assign_role_profiles

        email = self._staff_member_with_accounts_user()
        self.assertNotIn(TREASURER, self._profiles_of(email))

        auto_assign_role_profiles()  # tests run as Administrator

        self.assertEqual(self._profiles_of(email), {"Verenigingen Staff"})

    def test_the_cli_ladder_never_hands_out_the_treasurer_profile(self):
        from verenigingen.setup.role_profile_setup import setup_role_profiles_cli

        email = self._staff_member_with_accounts_user()
        try:
            setup_role_profiles_cli()
            # read BEFORE the rollback: user saves after the CLI's last commit are
            # uncommitted, and a rollback first would make this pass vacuously
            profiles = self._profiles_of(email)
        finally:
            frappe.db.rollback()
        self.assertEqual(profiles, {"Verenigingen Staff"})

    # -- assign_role_profile_to_user ---------------------------------------

    def test_a_treasurer_holder_cannot_assign_a_privileged_profile(self):
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        actor = self._make_user_holding_profile(TREASURER)
        for target_profile in (ADMIN_PROFILE, "Verenigingen System Administrator", NBM, TREASURER):
            victim = self._make_user_holding_profile(None)
            self._assert_assignment_refused(actor, target_profile, assign_role_profile_to_user, victim, target_profile)
            self.assertNotIn(target_profile, self._profiles_of(victim), target_profile)

    def test_a_national_board_member_cannot_assign_a_privileged_profile(self):
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        actor = self._make_user_holding_profile(NBM)
        victim = self._make_user_holding_profile(None)
        self._assert_assignment_refused(actor, TREASURER, assign_role_profile_to_user, victim, TREASURER)
        self.assertNotIn(TREASURER, self._profiles_of(victim))

    def test_an_ordinary_profile_can_still_be_assigned_by_the_same_actor(self):
        """Control: the guard refuses privileged profiles, not the whole endpoint."""
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        actor = self._make_user_holding_profile(TREASURER)
        victim = self._make_user_holding_profile(None)
        self._call_as(actor, assign_role_profile_to_user, victim, "Verenigingen Member")
        self.assertIn("Verenigingen Member", self._profiles_of(victim))

    def test_an_administrator_can_deliberately_assign_the_treasurer_profile(self):
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        for actor in ("Administrator", self._make_user_holding_profile(ADMIN_PROFILE)):
            victim = self._make_user_holding_profile(None)
            self._call_as(actor, assign_role_profile_to_user, victim, TREASURER)
            self.assertIn(TREASURER, self._profiles_of(victim), actor)

    def _profile_granting(self, *roles):
        name = f"NP1654 {frappe.generate_hash(length=6)}"
        frappe.get_doc(
            {"doctype": "Role Profile", "role_profile": name, "roles": [{"role": r} for r in roles]}
        ).insert()
        self.track_doc("Role Profile", name)
        return name

    def test_a_profile_granting_roles_the_actor_lacks_is_refused(self):
        """HR Manager is Treasurer-only (#1606 ruling) and the stock "HR" / "Accounts" profiles
        grant it / Accounts Manager. The NBM lacks HR Manager and is refused by the roles-held
        rule; the Treasurer HOLDS it and is refused by the payroll rule (holding is not enough)."""
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        hr = self._profile_granting("HR Manager")
        accounts = self._profile_granting("Accounts Manager")
        for actor_profile, target in ((NBM, hr), (TREASURER, hr), (NBM, accounts)):
            actor_roles = set(frappe.get_all("Has Role", filters={"parent": actor_profile}, pluck="role"))
            granted_role = frappe.db.get_value("Has Role", {"parent": target}, "role")
            if actor_profile == TREASURER:
                self.assertIn(granted_role, actor_roles)  # control: the actor really holds it
            else:
                self.assertNotIn(granted_role, actor_roles)
            actor = self._make_user_holding_profile(actor_profile)
            victim = self._make_user_holding_profile(None)
            self._assert_assignment_refused(actor, target, assign_role_profile_to_user, victim, target)
            self.assertNotIn(target, self._profiles_of(victim), (actor_profile, target))

    def test_the_unheld_role_need_not_be_the_first_one_in_the_profile(self):
        """Mutant guard: only the first granted role is compared. Projects User (held by NBM)
        comes first, Accounts Manager (not held) second."""
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        mixed = self._profile_granting("Projects User", "Accounts Manager")
        actor = self._make_user_holding_profile(NBM)
        victim = self._make_user_holding_profile(None)
        self._assert_assignment_refused(actor, mixed, assign_role_profile_to_user, victim, mixed)
        self.assertNotIn(mixed, self._profiles_of(victim))

    def test_a_national_profile_is_refused_even_to_an_actor_holding_every_role_it_grants(self):
        """The roles-held rule alone would let this through, so the national refusal is
        pinned separately: a test-created profile named like the real one is not possible, so
        the actor is given the whole role set of the real profile directly."""
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        granted = frappe.get_all("Has Role", filters={"parenttype": "Role Profile", "parent": NBM}, pluck="role")
        actor = self._make_user_holding_profile(None, extra_roles=granted)
        # Control: the actor holds every role bar Employee / Employee Self Service, which User
        # validation strips without an Employee record and which #1649/#1661 exempts from the
        # roles-held rule. So the roles-held rule cannot be what refuses below; the message
        # asserted below ("can only be assigned") is the national refusal's.
        self.assertFalse(set(granted) - set(frappe.get_roles(actor)) - {"Employee", "Employee Self Service"})
        victim = self._make_user_holding_profile(None)
        # Reach the ADMIN tier through a CRITICAL profile whose roles are all granted too.
        actor_doc = frappe.get_doc("User", actor)
        actor_doc.append("role_profiles", {"role_profile": NBM})
        actor_doc.save()
        self._assert_assignment_refused(actor, NBM, assign_role_profile_to_user, victim, NBM)
        self.assertNotIn(NBM, self._profiles_of(victim))

    def test_the_stock_hr_profile_is_refused_to_a_national_board_member(self):
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        if not frappe.db.exists("Role Profile", "HR"):
            self.skipTest("stock ERPNext 'HR' Role Profile is not installed on this site")
        actor = self._make_user_holding_profile(NBM)
        victim = self._make_user_holding_profile(None)
        self._assert_assignment_refused(actor, "HR", assign_role_profile_to_user, victim, "HR")

    def test_the_treasurer_holds_hr_manager_yet_cannot_assign_a_profile_granting_it(self):
        """#1606: the roles-held rule alone lets the Treasurer (who HOLDS HR Manager) hand the
        payroll role to anybody. The payroll rule refuses it, with its own message."""
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        hr = self._profile_granting("HR Manager")
        actor = self._make_user_holding_profile(TREASURER)
        self.assertIn("HR Manager", frappe.get_roles(actor))  # control: roles-held would allow it
        victim = self._make_user_holding_profile(None)
        self._assert_assignment_refused(actor, hr, assign_role_profile_to_user, victim, hr)
        self.assertNotIn(hr, self._profiles_of(victim))

    def test_hr_user_is_a_payroll_role_too(self):
        """A profile granting only HR User, to an actor who holds HR User, is refused for
        assignment AND mapping (a guard covering only HR Manager would let it through)."""
        from verenigingen.services.member.account.role_profile_mapping_guard import validate_mapped_profiles
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        payroll = self._profile_granting("HR User")
        # Direct roles are stripped by the profile sync, so the HR User holder gets it through a
        # second profile alongside NBM (which keeps the actor in an ADMIN-capable tier).
        actor = self._make_user_holding_profile(NBM)
        holder = frappe.get_doc("User", actor)
        holder.append("role_profiles", {"role_profile": self._profile_granting("HR User")})
        holder.save()
        victim = self._make_user_holding_profile(None)
        self._assert_assignment_refused(actor, payroll, assign_role_profile_to_user, victim, payroll)
        previous = frappe.session.user
        frappe.set_user(actor)
        try:
            self.assertIn("HR User", frappe.get_roles())  # control: roles-held would allow it
            with self.assertRaisesRegex(frappe.ValidationError, "payroll access"):
                validate_mapped_profiles({("default", payroll)}, set(), national_allowed=False)
        finally:
            frappe.set_user(previous)

    def test_a_bare_payroll_role_cannot_be_mapped_by_a_holder_of_it(self):
        """MijnRood's bare-role mapping (#1633): the Treasurer holds HR Manager, so the
        roles-held rule alone would pass it."""
        from verenigingen.services.member.account.role_profile_mapping_guard import validate_editor_holds_roles

        actor = self._make_user_holding_profile(TREASURER)
        previous = frappe.session.user
        frappe.set_user(actor)
        try:
            self.assertIn("HR Manager", frappe.get_roles())  # control
            for role in ("HR Manager", "HR User"):
                with self.subTest(role=role), self.assertRaisesRegex(frappe.ValidationError, "payroll access"):
                    validate_editor_holds_roles({("default", role)}, set())
            validate_editor_holds_roles({("default", "Projects Manager")}, set())  # control: not payroll
        finally:
            frappe.set_user(previous)

    def test_a_profile_whose_roles_the_actor_all_holds_can_be_assigned(self):
        """Control for the test above, with a real profile built from roles NBM holds."""
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        held = self._profile_granting("Projects User", "Expense Approver")
        actor = self._make_user_holding_profile(NBM)
        victim = self._make_user_holding_profile(None)
        self._call_as(actor, assign_role_profile_to_user, victim, held)
        self.assertIn(held, self._profiles_of(victim))

    # -- chapter / team assignment endpoints (removed, #1659) ----------------

    def test_there_is_no_endpoint_that_hands_a_chapter_or_team_profile_to_an_unseated_user(self):
        """#1659: assign_chapter_board_role_profile / assign_team_role_profile gave the mapped
        profile to ANY user and replaced every profile the user held. Nothing called them and
        the seat sync grants these profiles, so they are gone.

        Controls: the sibling endpoints in the same modules are still there and still
        whitelisted, so this cannot pass because an import failed or a module was emptied.
        """
        from verenigingen.services.chapter import chapter_role_profile_manager as chapter_mod
        from verenigingen.utils import team_role_profile_manager as team_mod

        for module, gone, kept in (
            (chapter_mod, "assign_chapter_board_role_profile", "bulk_assign_chapter_board_role_profiles"),
            (team_mod, "assign_team_role_profile", "bulk_assign_team_role_profiles"),
        ):
            with self.subTest(module=module.__name__):
                frappe.is_whitelisted(getattr(module, kept))  # control: raises if not whitelisted
                self.assertFalse(hasattr(module, gone), gone)
                self.assertNotIn(gone, getattr(module, "__all__", ()))

    # -- the team bulk endpoint replaced a member's profiles (#1659) ----------

    AUDITOR = "Verenigingen Auditor"  # not derived for every member, unlike "Verenigingen Member"

    def _seated_team_member(self, mapped_profile):
        """A member who holds Staff (via the guarded endpoint) and Volunteer (via the sync), on a
        team mapped to `mapped_profile`, with the team row INACTIVE so that nothing derives the
        team's profile yet. Returns (team, victim, team_member_row_name).

        Probe shortcut, stated: the Team Member row's status is flipped with db.set_value
        (here and in the tests), because saving the Team runs the seating sync itself and
        would hide what the bulk endpoint does. Each test asserts the pre-state as a control.
        """
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user
        from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile

        frappe.db.set_single_value("Verenigingen Settings", "creation_user", "Administrator")
        team = self.factory.create_test_team()
        self.track_doc("Team", team.name)
        victim = self._make_user_holding_profile(None)
        member = self.create_test_member(user=victim, chapter=False)
        volunteer = self.create_test_volunteer(member=member.name)
        assign_role_profile_to_user(victim, "Verenigingen Staff")
        doc = frappe.get_doc("Team", team.name)
        doc.enable_role_profiles = 1
        doc.default_role_profile = mapped_profile
        doc.append(
            "team_members",
            {
                "volunteer": volunteer.name,
                "team_role": "Team Member",
                "from_date": frappe.utils.today(),
                "status": "Inactive",
            },
        )
        doc.save()
        sync_user_role_profile(victim)
        row = frappe.db.get_value("Team Member", {"parent": team.name, "volunteer": volunteer.name}, "name")
        return team.name, victim, row

    def test_the_team_bulk_endpoint_gives_the_derived_team_profile_and_keeps_staff(self):
        from verenigingen.services.member.account.user_role_profile_calculator import (
            calculate_user_role_profile_set,
            sync_user_role_profile,
        )
        from verenigingen.utils.team_role_profile_manager import bulk_assign_team_role_profiles

        team, victim, row = self._seated_team_member(self.AUDITOR)
        before = self._profiles_of(victim)
        self.assertIn("Verenigingen Staff", before, "control: Staff held before")
        self.assertNotIn(self.AUDITOR, before, "control: the team profile is not held yet")
        frappe.db.set_value("Team Member", row, "status", "Active")
        derived = set(calculate_user_role_profile_set(victim))
        self.assertIn(self.AUDITOR, derived, "control: the sync derives the team profile for an Active member")
        actor = self._make_user_holding_profile(ADMIN_PROFILE)

        result = self._call_as(actor, bulk_assign_team_role_profiles, team)

        self.assertTrue(result.get("success"), result)
        after = self._profiles_of(victim)
        self.assertIn(self.AUDITOR, after)
        self.assertIn("Verenigingen Staff", after, "bulk must not replace what the member holds")

        # The next sync agrees (no flip-flop), and withdraws the team profile once the member
        # leaves the team while Staff stays.
        sync_user_role_profile(victim)
        self.assertEqual(self._profiles_of(victim), after)
        again = self._call_as(actor, bulk_assign_team_role_profiles, team)
        self.assertEqual([r["result"]["action"] for r in again["results"]], ["already_assigned"])
        frappe.db.set_value("Team Member", row, "status", "Inactive")
        sync_user_role_profile(victim)
        gone = self._profiles_of(victim)
        self.assertNotIn(self.AUDITOR, gone)
        self.assertIn("Verenigingen Staff", gone)

    # -- the team bulk endpoint's count (#1687) --------------------------------

    def _add_team_member_row(self, team_name, status):
        """A member with a user and a volunteer, seated on `team_name` with the given row status."""
        user = self._make_user_holding_profile(None)
        member = self.create_test_member(user=user, chapter=False)
        volunteer = self.create_test_volunteer(member=member.name)
        doc = frappe.get_doc("Team", team_name)
        doc.append(
            "team_members",
            {
                "volunteer": volunteer.name,
                "team_role": "Team Member",
                "from_date": frappe.utils.today(),
                "status": status,
            },
        )
        doc.save()
        row = doc.team_members[-1].name
        return user, row

    def test_the_team_bulk_endpoint_reports_the_members_it_synced(self):
        """#1687: team.js read `members_updated`, which this endpoint never returned (the chapter
        endpoint does), so the alert always said 0. Users whose
        sync succeeded, whether or not it changed anything.

        Fixture: one member the bulk call CHANGES (row flipped Active with db.set_value, a probe
        shortcut stated as in _seated_team_member), one already in sync (seated Active through a
        real save), one Inactive row that must not be counted. 'changed' would give 1, len of the
        team rows 3, the synced users 2.
        """
        team, _changed_user, row = self._seated_team_member(self.AUDITOR)
        self._add_team_member_row(team, "Active")
        self._add_team_member_row(team, "Inactive")
        frappe.db.set_value("Team Member", row, "status", "Active")
        actor = self._make_user_holding_profile(ADMIN_PROFILE)

        result = self._call_as(actor, bulk_assign_team_role_profiles_endpoint(), team)

        actions = sorted(r["result"]["action"] for r in result["results"])
        self.assertEqual(actions, ["already_assigned", "assigned"], "control: one changed, one not")
        self.assertEqual(result["members_updated"], 2)

        again = self._call_as(actor, bulk_assign_team_role_profiles_endpoint(), team)
        self.assertEqual(again["members_updated"], 2, "an up-to-date member still counts, it is a sync count, not a change count")

    def _team_with_pending_members(self, count):
        """A team mapped to AUDITOR with `count` seated members whose rows are Inactive (so the
        seating save derived nothing), then flipped Active with db.set_value (the probe shortcut
        stated above), so that the bulk call has a real change to make for each.
        Returns (team, [(user, row), ...])."""
        team, first_user, first_row = self._seated_team_member(self.AUDITOR)
        pending = [(first_user, first_row)]
        for _ in range(count - 1):
            pending.append(self._add_team_member_row(team, "Inactive"))
        for _user, row in pending:
            frappe.db.set_value("Team Member", row, "status", "Active")
        return team, pending

    def _call_bulk_failing_for(self, team, failing_user):
        """Run the endpoint with the User save refused for `failing_user` only.

        Mock justified: no real data shape makes the sync refuse one user's save (the sync is
        built to succeed for any enabled user), so the failure is injected at the DB boundary,
        Document.save, for that one User. Everything else, the endpoint, manager, sync and the
        other users' saves, is real.
        """
        from frappe.model.document import Document
        from unittest.mock import patch

        real_save = Document.save

        def save(doc, *args, **kwargs):
            if doc.doctype == "User" and doc.name == failing_user:
                frappe.throw("injected save failure for #1687")
            return real_save(doc, *args, **kwargs)

        actor = self._make_user_holding_profile(ADMIN_PROFILE)
        with patch.object(Document, "save", save):  # Mock justified: see docstring
            return self._call_as(actor, bulk_assign_team_role_profiles_endpoint(), team)

    def test_a_minority_of_failing_members_is_not_counted(self):
        """2 sync, 1 fails: the run succeeds and members_updated is 2, not len(results) == 3."""
        team, pending = self._team_with_pending_members(3)
        failing = pending[2][0]

        result = self._call_bulk_failing_for(team, failing)

        self.assertEqual(len(result["results"]), 3, "control: the failing member is in results")
        failed = [r["user"] for r in result["results"] if not r["result"]["success"]]
        self.assertEqual(failed, [failing], "control: exactly the injected member failed")
        self.assertTrue(result["success"], result)
        self.assertEqual(result["members_updated"], 2)

    def test_a_tied_run_rolls_back_and_reports_zero_members_updated(self):
        """1 syncs, 1 fails: the manager rolls the run back, so nothing was applied."""
        team, pending = self._team_with_pending_members(2)
        ok_user, failing = pending[0][0], pending[1][0]
        before = self._profiles_of(ok_user)

        result = self._call_bulk_failing_for(team, failing)

        self.assertEqual(
            sorted(r["result"]["success"] for r in result["results"]), [False, True], "control: a tie"
        )
        self.assertFalse(result["success"], result)
        self.assertEqual(result["members_updated"], 0)
        self.assertEqual(self._profiles_of(ok_user), before, "the rolled-back sync left no profile behind")

    def test_a_user_in_two_active_rows_is_counted_once(self):
        """The chapter endpoint selects DISTINCT users; the team count must not double-count."""
        team, pending = self._team_with_pending_members(1)
        user, row = pending[0]
        volunteer = frappe.db.get_value("Team Member", row, "volunteer")
        doc = frappe.get_doc("Team", team)
        doc.append(
            "team_members",
            {
                "volunteer": volunteer,
                "team_role": "Team Member",
                "from_date": frappe.utils.add_days(frappe.utils.today(), -1),
                "status": "Active",
            },
        )
        doc.save()
        frappe.db.set_value("Team Member", row, "status", "Active")  # the save reset it (probe shortcut)
        actor = self._make_user_holding_profile(ADMIN_PROFILE)

        result = self._call_as(actor, bulk_assign_team_role_profiles_endpoint(), team)

        self.assertEqual([r["user"] for r in result["results"]], [user, user], "control: two rows, one user")
        self.assertEqual(result["members_updated"], 1)

    def test_the_team_bulk_endpoint_reports_zero_when_nothing_was_applied(self):
        """A refused call (no profile configuration) carries members_updated: 0."""
        team = self.factory.create_test_team()
        self.track_doc("Team", team.name)
        actor = self._make_user_holding_profile(ADMIN_PROFILE)

        result = self._call_as(actor, bulk_assign_team_role_profiles_endpoint(), team.name)

        self.assertFalse(result["success"], result)
        self.assertEqual(result["members_updated"], 0)


def bulk_assign_team_role_profiles_endpoint():
    from verenigingen.utils.team_role_profile_manager import bulk_assign_team_role_profiles

    return bulk_assign_team_role_profiles
