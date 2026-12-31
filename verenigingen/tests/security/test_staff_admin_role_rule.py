"""Who may give or take Verenigingen Staff and Verenigingen Administrator.

Ruling: a holder of Verenigingen Staff may give and take the Staff role; only a System Manager or a
Verenigingen Administrator may give or take Verenigingen Administrator.

Users are provisioned through role profiles (the shipped ones), not hand-made role lists, except
where a case needs a user without a profile. Routes that Frappe's own permission check already
refuses to a non-administrator (the resource and client routes) are controls; the cases that tell
the rule from that check are the ones an application endpoint takes: a User saved with
``ignore_permissions``, a Has Role row written on its own, a Role Profile saved with
``ignore_permissions``. Results are read back from the database after every call.

Probe shortcuts, stated: the Team used for the system-flow case is saved by Administrator, and the
sync is then called directly in another user's session (the Team save itself would run as the
administrator who made it).
"""

import json

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

STAFF = "Verenigingen Staff"
ADMIN = "Verenigingen Administrator"
PROFILE_OF = {STAFF: "Verenigingen Staff", ADMIN: "Verenigingen Administrator"}
MEMBER_PROFILE = "Verenigingen Member"

CAN_GIVE_STAFF = {"staff", "treasurer", "nbm", "admin", "admin_role_only", "system_manager"}
CAN_GIVE_ADMIN = {"admin", "admin_role_only", "system_manager"}
# The actions sit behind the HIGH security tier, which is granted by a role PROFILE: a user holding only a
# bare role (here the two without a profile) is capped below it and uses the User form instead.
CAN_USE_ACTIONS = {"staff", "treasurer", "nbm", "admin"}


def _staffadmin_put_user(name, data):
    """The resource route `PUT /api/resource/User/<name>` (frappe.api.v1.update_doc)."""
    from frappe.api import v1

    frappe.form_dict["data"] = json.dumps(data)
    try:
        return v1.update_doc("User", name)
    finally:
        frappe.form_dict.pop("data", None)


class StaffAdminRoleRuleBase(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self.personas = {
            "staff": self._staffadmin_user("staff", profile="Verenigingen Staff"),
            "treasurer": self._staffadmin_user("treasurer", profile="Verenigingen Treasurer"),
            "nbm": self._staffadmin_user("nbm", profile="Verenigingen National Board Member"),
            "volunteer": self._staffadmin_user("volunteer", profile="Verenigingen Volunteer"),
            "member": self._staffadmin_user("member", profile=MEMBER_PROFILE),
            "admin": self._staffadmin_user("admin", profile=ADMIN),
            "admin_role_only": self._staffadmin_user("adminrole", roles=[MEMBER_PROFILE, ADMIN]),
            "system_manager": self._staffadmin_user("sysmgr", roles=[MEMBER_PROFILE, "System Manager"]),
        }

    def _staffadmin_user(self, tag, profile=None, roles=None):
        email = f"sar-{tag}-{frappe.generate_hash(length=8)}@example.com"
        doc = frappe.get_doc(
            {"doctype": "User", "email": email, "first_name": tag, "send_welcome_email": 0, "enabled": 1}
        )
        if profile:
            doc.set("role_profiles", [{"role_profile": profile}])
        else:
            doc.set("roles", [{"role": role} for role in roles])
        doc.insert()
        return email

    def _target(self, holding=None, via="profile"):
        """A user that holds ``holding`` through its profile (default) or as a bare role, or holds neither."""
        if via == "role":
            return self._staffadmin_user("target", roles=[MEMBER_PROFILE] + ([holding] if holding else []))
        return self._staffadmin_user("target", profile=PROFILE_OF[holding] if holding else MEMBER_PROFILE)

    def _roles_on_the_user(self, user):
        return set(frappe.get_all("Has Role", filters={"parent": user, "parenttype": "User"}, pluck="role"))

    # What an application endpoint does after its own checks: write with ignore_permissions. The rule must
    # judge these writes, because Frappe's own permission check is not applied to them.
    def _save_as_app_code(self, doc):
        doc.save(ignore_permissions=True)

    def _insert_as_app_code(self, doc):
        return doc.insert(ignore_permissions=True)

    def _delete_as_app_code(self, doctype, name):
        frappe.delete_doc(doctype, name, ignore_permissions=True)

    def _call_as_user(self, actor, route):
        frappe.set_user(actor)
        try:
            return route()
        finally:
            frappe.set_user("Administrator")

    def _confirm_and_grant(self, actor, user):
        """What the button does: the dry run shows the administrator profiles, then exactly those are named."""
        from verenigingen.services.member.account.user_role_profile_calculator import (
            recalculate_user_role_profile,
        )

        shown = self._call_as_user(actor, lambda: recalculate_user_role_profile(user, dry_run=True))
        named = [item["profile"] for item in shown.get("admin_profiles") or []]
        return self._call_as_user(
            actor,
            lambda: recalculate_user_role_profile(user, grant_profiles=named, member=shown.get("member")),
        )

    def _try(self, actor, route):
        """True when the route went through, False when it was refused as a permission error."""
        try:
            self._call_as_user(actor, route)
        except frappe.PermissionError:
            return False
        return True


class TestOnlyAdministratorsSetAdministrators(StaffAdminRoleRuleBase):
    """Routes an application endpoint takes (ignore_permissions), so Frappe's own User check is not what refuses."""

    def _save_user(self, target, mutate):
        def route():
            doc = frappe.get_doc("User", target)
            mutate(doc)
            self._save_as_app_code(doc)

        return route

    def _route_give_by_profile(self, role):
        return lambda target: self._save_user(
            target, lambda doc: doc.append("role_profiles", {"role_profile": PROFILE_OF[role]})
        )

    def _route_give_by_role_row(self, role):
        return lambda target: self._save_user(target, lambda doc: doc.append("roles", {"role": role}))

    def _route_take_by_profile(self, role):
        return lambda target: self._save_user(
            target, lambda doc: doc.set("role_profiles", [{"role_profile": MEMBER_PROFILE}])
        )

    def _route_take_by_role_row(self, role):
        return lambda target: self._save_user(
            target, lambda doc: doc.set("roles", [r for r in doc.roles if r.role != role])
        )

    def _route_give_by_has_role_row(self, role):
        def make(target):
            def route():
                self._insert_as_app_code(
                    frappe.get_doc(
                        {
                            "doctype": "Has Role",
                            "parent": target,
                            "parenttype": "User",
                            "parentfield": "roles",
                            "role": role,
                        }
                    )
                )

            return route

        return make

    def _route_take_by_has_role_row(self, role):
        def make(target):
            def route():
                row = frappe.db.get_value("Has Role", {"parent": target, "parenttype": "User", "role": role})
                self._delete_as_app_code("Has Role", row)

            return route

        return make

    def _matrix(self, role, allowed):
        gives = {
            "user saved with a role profile": (self._route_give_by_profile(role), None),
            "user saved with a role row": (self._route_give_by_role_row(role), "role"),
            "Has Role row inserted on its own": (self._route_give_by_has_role_row(role), "role"),
        }
        takes = {
            "user saved without the role profile": (self._route_take_by_profile(role), "profile"),
            "user saved without the role row": (self._route_take_by_role_row(role), "role"),
            "Has Role row deleted on its own": (self._route_take_by_has_role_row(role), "role"),
        }
        for label, (route, via) in gives.items():
            for persona, actor in self.personas.items():
                with self.subTest(change="give", route=label, persona=persona):
                    target = self._target(via="role") if via == "role" else self._target()
                    went_through = self._try(actor, route(target))
                    self.assertEqual(went_through, persona in allowed, persona)
                    self.assertEqual(role in self._roles_on_the_user(target), persona in allowed, persona)
        for label, (route, via) in takes.items():
            for persona, actor in self.personas.items():
                with self.subTest(change="take", route=label, persona=persona):
                    target = self._target(holding=role, via=via)
                    self.assertIn(role, self._roles_on_the_user(target), "control: the target holds the role")
                    went_through = self._try(actor, route(target))
                    self.assertEqual(went_through, persona in allowed, persona)
                    self.assertEqual(role not in self._roles_on_the_user(target), persona in allowed, persona)

    def test_administrator_is_given_and_taken_by_administrators_only(self):
        self._matrix(ADMIN, CAN_GIVE_ADMIN)

    def test_staff_is_given_and_taken_by_staff_and_administrators_only(self):
        self._matrix(STAFF, CAN_GIVE_STAFF)

    def test_system_manager_is_given_and_taken_by_administrators_only(self):
        role = "System Manager"
        for persona, actor in self.personas.items():
            allowed = persona in CAN_GIVE_ADMIN
            for label, give, take in (
                ("role row", self._route_give_by_role_row, self._route_take_by_role_row),
                ("Has Role row", self._route_give_by_has_role_row, self._route_take_by_has_role_row),
            ):
                with self.subTest(persona=persona, route=label):
                    target = self._target(via="role")
                    self.assertEqual(self._try(actor, give(role)(target)), allowed, persona)
                    self.assertEqual(role in self._roles_on_the_user(target), allowed, persona)
                    held = self._target(holding=role, via="role")
                    self.assertEqual(self._try(actor, take(role)(held)), allowed, persona)
                    self.assertEqual(role not in self._roles_on_the_user(held), allowed, persona)

    def test_a_new_user_is_created_with_either_role_by_those_allowed_only(self):
        for role, allowed in ((STAFF, CAN_GIVE_STAFF), (ADMIN, CAN_GIVE_ADMIN)):
            for persona, actor in self.personas.items():
                with self.subTest(role=role, persona=persona):
                    email = f"sar-new-{frappe.generate_hash(length=8)}@example.com"

                    def route():
                        self._insert_as_app_code(
                            frappe.get_doc(
                                {
                                    "doctype": "User",
                                    "email": email,
                                    "first_name": "New",
                                    "send_welcome_email": 0,
                                    "roles": [{"role": role}],
                                }
                            )
                        )

                    self.assertEqual(self._try(actor, route), persona in allowed, persona)
                    self.assertEqual(bool(frappe.db.exists("User", email)), persona in allowed, persona)

    def test_a_role_profile_gaining_or_losing_the_administrator_role_is_changed_by_administrators_only(self):
        """A profile without holders, so nothing but the rule on the profile itself can refuse."""
        for persona, actor in self.personas.items():
            for change in ("give", "take"):
                with self.subTest(persona=persona, change=change):
                    profile = frappe.get_doc(
                        {
                            "doctype": "Role Profile",
                            "role_profile": f"SAR profile {frappe.generate_hash(length=6)}",
                            "roles": [{"role": MEMBER_PROFILE}] + ([{"role": ADMIN}] if change == "take" else []),
                        }
                    ).insert()

                    def route():
                        doc = frappe.get_doc("Role Profile", profile.name)
                        doc.set(
                            "roles",
                            [{"role": MEMBER_PROFILE}] + ([{"role": ADMIN}] if change == "give" else []),
                        )
                        self._save_as_app_code(doc)

                    went_through = self._try(actor, route)
                    stored = set(
                        frappe.get_all(
                            "Has Role", filters={"parent": profile.name, "parenttype": "Role Profile"}, pluck="role"
                        )
                    )
                    self.assertEqual(went_through, persona in CAN_GIVE_ADMIN, persona)
                    self.assertEqual(ADMIN in stored, (change == "give") == (persona in CAN_GIVE_ADMIN), persona)

    def test_the_rule_reads_the_stored_roles_not_the_sent_ones(self):
        """Removal is judged from what is stored, and a save that leaves the roles alone is never refused."""
        target = self._target(holding=ADMIN, via="role")
        staff = self.personas["staff"]

        def drop_it():
            doc = frappe.get_doc("User", target)
            doc.set("roles", [r for r in doc.roles if r.role != ADMIN])
            self._save_as_app_code(doc)

        self.assertFalse(self._try(staff, drop_it))
        self.assertIn(ADMIN, self._roles_on_the_user(target))

        def edit_something_else():
            doc = frappe.get_doc("User", target)
            doc.bio = "edited by staff"
            self._save_as_app_code(doc)

        self.assertTrue(self._try(staff, edit_something_else), "control: a save that keeps the roles is not refused")
        self.assertEqual(frappe.db.get_value("User", target, "bio"), "edited by staff")
        self.assertIn(ADMIN, self._roles_on_the_user(target))

    def test_the_resource_and_client_routes_stay_refused_to_staff(self):
        """Controls: Frappe's own check already refuses these; the rule must not open them."""
        staff = self.personas["staff"]
        target = self._target()
        routes = {
            "resource PUT, role profile": lambda: _staffadmin_put_user(
                target, {"role_profiles": [{"role_profile": MEMBER_PROFILE}, {"role_profile": PROFILE_OF[ADMIN]}]}
            ),
            "client.set_value": lambda: frappe.client.set_value("User", target, "role_profile_name", PROFILE_OF[ADMIN]),
            "bulk_add_roles": lambda: __import__(
                "frappe.core.doctype.user.user", fromlist=["bulk_add_roles"]
            ).bulk_add_roles(json.dumps([target]), json.dumps([ADMIN])),
        }
        for label, route in routes.items():
            with self.subTest(route=label):
                self.assertFalse(self._try(staff, route))
                self.assertNotIn(ADMIN, self._roles_on_the_user(target))

    def test_an_administrator_may_give_the_role_through_the_resource_route(self):
        """Control for the refusals above: the same route works for an administrator."""
        target = self._target()
        self._call_as_user(
            self.personas["admin"],
            lambda: _staffadmin_put_user(
                target, {"role_profiles": [{"role_profile": MEMBER_PROFILE}, {"role_profile": PROFILE_OF[ADMIN]}]}
            ),
        )
        self.assertIn(ADMIN, self._roles_on_the_user(target))


class TestStaffGiveAndTakeStaff(StaffAdminRoleRuleBase):
    def _give(self, actor, target):
        from verenigingen.services.member.account.staff_role_actions import give_staff_role

        return self._call_as_user(actor, lambda: give_staff_role(target))

    def _take(self, actor, target):
        from verenigingen.services.member.account.staff_role_actions import take_staff_role

        return self._call_as_user(actor, lambda: take_staff_role(target))

    def test_staff_give_and_take_the_staff_role_and_others_cannot(self):
        for persona, actor in self.personas.items():
            with self.subTest(persona=persona):
                target = self._target()
                try:
                    self._give(actor, target)
                except frappe.PermissionError:
                    pass
                self.assertEqual(STAFF in self._roles_on_the_user(target), persona in CAN_USE_ACTIONS, persona)

                held = self._target(holding=STAFF)
                try:
                    self._take(actor, held)
                except frappe.PermissionError:
                    pass
                self.assertEqual(STAFF not in self._roles_on_the_user(held), persona in CAN_USE_ACTIONS, persona)

    def test_the_actions_change_only_the_staff_role(self):
        target = self._target()
        before = self._roles_on_the_user(target)
        self._give(self.personas["staff"], target)
        gained = self._roles_on_the_user(target) - before
        self.assertIn(STAFF, gained)
        self.assertFalse(gained & {ADMIN, "System Manager"}, gained)
        self._take(self.personas["staff"], target)
        self.assertNotIn(STAFF, self._roles_on_the_user(target))
        self.assertTrue(before <= self._roles_on_the_user(target) or MEMBER_PROFILE in self._roles_on_the_user(target))

    def test_staff_cannot_take_staff_from_someone_who_holds_it_another_way(self):
        """An administrator holds Staff through the Administrator profile: detaching the Staff profile does nothing."""
        admin_target = self._target(holding=ADMIN)
        with self.assertRaises(frappe.ValidationError):
            self._take(self.personas["staff"], admin_target)
        self.assertLessEqual({STAFF, ADMIN}, self._roles_on_the_user(admin_target))

    def test_staff_cannot_use_the_action_to_hand_out_administrator(self):
        """If the Staff profile ever carried an administrator role, the action would hand it out: refused for non-administrators."""
        row = self._insert_as_app_code(
            frappe.get_doc(
                {
                    "doctype": "Has Role",
                    "parent": STAFF,
                    "parenttype": "Role Profile",
                    "parentfield": "roles",
                    "role": ADMIN,
                }
            )
        )
        try:
            target = self._target()
            with self.assertRaises(frappe.PermissionError):
                self._give(self.personas["staff"], target)
            self.assertNotIn(ADMIN, self._roles_on_the_user(target))
        finally:
            frappe.delete_doc("Has Role", row.name, ignore_permissions=True, force=True)

    def test_the_actions_answer_for_an_unknown_user(self):
        with self.assertRaises(frappe.DoesNotExistError):
            self._give(self.personas["staff"], "nobody-sar@example.com")
        with self.assertRaises(frappe.DoesNotExistError):
            self._give(self.personas["staff"], "Administrator")

    def test_the_actions_refuse_a_whole_request_without_changing_anything_when_not_allowed(self):
        target = self._target()
        with self.assertRaises(frappe.PermissionError):
            self._give(self.personas["volunteer"], target)
        self.assertEqual(self._roles_on_the_user(target), {MEMBER_PROFILE})


class TestRoleChangesAreRecorded(StaffAdminRoleRuleBase):
    def _events(self, target):
        rows = frappe.get_all(
            "API Audit Log",
            filters={"event_type": "data_modification"},
            fields=["name", "user", "details"],
            order_by="creation asc, name asc",
        )
        out = []
        for row in rows:
            details = json.loads(row.details or "{}")
            if details.get("operation") == "staff_admin_role_change" and details.get("target_user") == target:
                out.append(frappe._dict(details, actor=row.user))
        return out

    def test_every_give_and_take_of_either_role_is_recorded_with_who_and_whom(self):
        from verenigingen.services.member.account.staff_role_actions import give_staff_role, take_staff_role

        staff = self.personas["staff"]
        target = self._target()
        self._call_as_user(staff, lambda: give_staff_role(target))
        self._call_as_user(staff, lambda: take_staff_role(target))
        admin_target = self._target()
        doc = frappe.get_doc("User", admin_target)
        doc.append("role_profiles", {"role_profile": PROFILE_OF[ADMIN]})
        doc.save()
        events = self._events(target)
        self.assertEqual([(e.role, e.change, e.actor) for e in events], [(STAFF, "added", staff), (STAFF, "removed", staff)])
        admin_events = self._events(admin_target)
        self.assertIn((ADMIN, "added", "Administrator"), [(e.role, e.change, e.actor) for e in admin_events])

    def test_a_refused_change_leaves_no_record(self):
        target = self._target()

        def route():
            doc = frappe.get_doc("User", target)
            doc.append("role_profiles", {"role_profile": PROFILE_OF[ADMIN]})
            self._save_as_app_code(doc)

        self.assertFalse(self._try(self.personas["staff"], route))
        self.assertEqual(self._events(target), [])

    def test_a_change_that_cannot_be_recorded_is_not_made(self):
        """The record is written in the same transaction; if it is missing the change is refused."""
        from verenigingen.utils.security.audit_logging import SEPAAuditLogger

        target = self._target()

        def route():
            doc = frappe.get_doc("User", target)
            doc.append("role_profiles", {"role_profile": PROFILE_OF[STAFF]})
            self._save_as_app_code(doc)

        original = SEPAAuditLogger.log_event
        SEPAAuditLogger.log_event = lambda *args, **kwargs: "audit_missing_record"
        frappe.db.savepoint("sar_unrecorded")
        try:
            with self.assertRaises(frappe.ValidationError):
                self._call_as_user(self.personas["staff"], route)
        finally:
            SEPAAuditLogger.log_event = original
            # what the request's own rollback does after the refusal
            frappe.db.rollback(save_point="sar_unrecorded")
        self.assertNotIn(STAFF, self._roles_on_the_user(target))


class TestSystemFlowsKeepWorking(StaffAdminRoleRuleBase):
    def test_the_role_profile_sync_gives_administrator_only_through_an_administrators_recalculation(self):
        """The sync derives roles from a Team's mapping; only an administrator's confirmed recalculation of the account applies the administrator profile.

        (Every other route leaves it out: test_admin_profile_held_at_the_sync.)
        """
        from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile

        email = self._staffadmin_user("seat", profile=MEMBER_PROFILE)
        member = self.create_test_member(first_name="Sync", last_name="Seat", email=email, user=email)
        volunteer = self.create_test_volunteer(member.name)
        team = frappe.get_doc(
            {
                "doctype": "Team",
                "team_name": f"SAR admins {frappe.generate_hash(length=5)}",
                "status": "Active",
                "team_type": "Project Team",
                "start_date": today(),
                "is_association_wide": 1,
                "default_role_profile": ADMIN,
            }
        ).insert()
        team.append(
            "team_members",
            {"volunteer": volunteer.name, "team_role": "Team Member", "from_date": today(), "status": "Active"},
        )
        team.save()
        self.assertNotIn(ADMIN, self._roles_on_the_user(email), "the Team save, even as an administrator, leaves it out")

        self._call_as_user(self.personas["volunteer"], lambda: sync_user_role_profile(email))
        self.assertNotIn(ADMIN, self._roles_on_the_user(email), "a sync by someone below administrator level does not give it")
        self._call_as_user(self.personas["admin"], lambda: sync_user_role_profile(email))
        self.assertNotIn(ADMIN, self._roles_on_the_user(email), "a plain sync by an administrator does not either")
        self._confirm_and_grant(self.personas["admin"], email)
        self.assertIn(ADMIN, self._roles_on_the_user(email))
        recorded = [
            e
            for e in TestRoleChangesAreRecorded._events(self, email)
            if e.role == ADMIN and e.change == "added" and e.actor == self.personas["admin"]
        ]
        self.assertTrue(recorded and recorded[0].system_flow, "recorded, marked as a system flow")


class TestTheSystemFlowFlag(StaffAdminRoleRuleBase):
    def test_the_flag_is_restored_after_an_exception(self):
        from verenigingen.services.member.account.staff_admin_role_rule import system_role_flow

        self.assertFalse(frappe.flags.get("in_system_role_flow"))
        with self.assertRaises(RuntimeError):
            with system_role_flow():
                self.assertTrue(frappe.flags.get("in_system_role_flow"))
                raise RuntimeError("inside")
        self.assertFalse(frappe.flags.get("in_system_role_flow"))

    def test_a_nested_flow_leaves_the_outer_one_on(self):
        from verenigingen.services.member.account.staff_admin_role_rule import system_role_flow

        with system_role_flow():
            with system_role_flow():
                pass
            self.assertTrue(frappe.flags.get("in_system_role_flow"), "the outer flow is still on")
        self.assertFalse(frappe.flags.get("in_system_role_flow"))

    def test_a_person_below_administrator_level_is_refused_again_after_a_flow_ended(self):
        from verenigingen.services.member.account.staff_admin_role_rule import system_role_flow

        target = self._target()

        def route():
            doc = frappe.get_doc("User", target)
            doc.append("role_profiles", {"role_profile": PROFILE_OF[ADMIN]})
            self._save_as_app_code(doc)

        with self.assertRaises(ZeroDivisionError):
            with system_role_flow():
                1 / 0
        self.assertFalse(self._try(self.personas["staff"], route))
        self.assertNotIn(ADMIN, self._roles_on_the_user(target))


class TestTakingStaffFromSomeoneWhoHoldsItAnotherWay(StaffAdminRoleRuleBase):
    def _take(self, target):
        from verenigingen.services.member.account.staff_role_actions import take_staff_role

        return self._call_as_user(self.personas["staff"], lambda: take_staff_role(target))

    def test_staff_held_through_a_national_board_profile_is_not_taken(self):
        target = self._staffadmin_user("nbmheld", profile="Verenigingen National Board Member")
        with self.assertRaises(frappe.ValidationError):
            self._take(target)
        self.assertIn(STAFF, self._roles_on_the_user(target))

    def test_staff_the_sync_would_give_again_is_not_taken(self):
        """Staff through an association-wide team: detaching the profile would be undone by the next sync."""
        email = self._staffadmin_user("teamheld", profile=MEMBER_PROFILE)
        member = self.create_test_member(first_name="Team", last_name="Staff", email=email, user=email)
        volunteer = self.create_test_volunteer(member.name)
        team = frappe.get_doc(
            {
                "doctype": "Team",
                "team_name": f"SAR staff {frappe.generate_hash(length=5)}",
                "status": "Active",
                "team_type": "Project Team",
                "start_date": today(),
                "is_association_wide": 1,
                "default_role_profile": STAFF,
            }
        ).insert()
        team.append(
            "team_members",
            {"volunteer": volunteer.name, "team_role": "Team Member", "from_date": today(), "status": "Active"},
        )
        team.save()
        self.assertIn(STAFF, self._roles_on_the_user(email), "control: the team made the user Staff")
        with self.assertRaises(frappe.ValidationError):
            self._take(email)
        self.assertIn(STAFF, self._roles_on_the_user(email))
        team.set("team_members", [])
        team.save()
        self.assertNotIn(STAFF, self._roles_on_the_user(email), "control: the sync withdrew it with the membership")


class TestTheActionsKeepWhatIsHeldOutsideProfiles(StaffAdminRoleRuleBase):
    def _give(self, target):
        from verenigingen.services.member.account.staff_role_actions import give_staff_role

        return self._call_as_user(self.personas["staff"], lambda: give_staff_role(target))

    def _take(self, target):
        from verenigingen.services.member.account.staff_role_actions import take_staff_role

        return self._call_as_user(self.personas["staff"], lambda: take_staff_role(target))

    def test_a_role_held_without_a_profile_is_not_dropped_by_giving_staff(self):
        for role in ("System Manager", "Verenigingen Auditor"):
            with self.subTest(role=role):
                target = self._staffadmin_user("direct", roles=[MEMBER_PROFILE, role])
                with self.assertRaises(frappe.ValidationError):
                    self._give(target)
                self.assertLessEqual({MEMBER_PROFILE, role}, self._roles_on_the_user(target))
                self.assertNotIn(STAFF, self._roles_on_the_user(target))

    def test_a_role_held_next_to_a_profile_is_not_dropped_by_giving_or_taking_staff(self):
        from verenigingen.utils.user_role_grant import ensure_role_survives_profile_resync

        target = self._staffadmin_user("beside", profile=MEMBER_PROFILE)
        ensure_role_survives_profile_resync(target, "Verenigingen Auditor")
        self.assertIn("Verenigingen Auditor", self._roles_on_the_user(target), "control: the direct role is held")
        with self.assertRaises(frappe.ValidationError):
            self._give(target)
        self.assertIn("Verenigingen Auditor", self._roles_on_the_user(target))
        self.assertNotIn(STAFF, self._roles_on_the_user(target))

        staffed = self._staffadmin_user("beside2", profile=STAFF)
        doc = frappe.get_doc("User", staffed)
        doc.append("role_profiles", {"role_profile": MEMBER_PROFILE})
        doc.save()
        ensure_role_survives_profile_resync(staffed, "Verenigingen Auditor")
        with self.assertRaises(frappe.ValidationError):
            self._take(staffed)
        self.assertIn(STAFF, self._roles_on_the_user(staffed))
        self.assertIn("Verenigingen Auditor", self._roles_on_the_user(staffed))

    def test_control_a_user_with_only_profile_roles_is_given_and_loses_nothing(self):
        target = self._target()
        before = self._roles_on_the_user(target)
        self.assertTrue(self._give(target)["changed"])
        self.assertLessEqual(before, self._roles_on_the_user(target))

    def test_a_disabled_user_is_not_given_staff(self):
        target = self._target()
        frappe.db.set_value("User", target, "enabled", 0)
        with self.assertRaises(frappe.ValidationError):
            self._give(target)
        self.assertNotIn(STAFF, self._roles_on_the_user(target))

    def test_the_confirmation_says_when_a_website_user_gains_desk_access(self):
        target = self._target()
        self.assertEqual(frappe.db.get_value("User", target, "user_type"), "Website User", "control")
        message = self._give(target)["message"]
        self.assertEqual(frappe.db.get_value("User", target, "user_type"), "System User")
        self.assertIn("desk", message)

    def test_the_confirmation_for_someone_who_already_has_desk_access_does_not_say_so(self):
        target = self._staffadmin_user("deskuser", profile="Verenigingen Auditor")
        self.assertEqual(frappe.db.get_value("User", target, "user_type"), "System User", "control")
        self.assertNotIn("access to the desk", self._give(target)["message"])


class TestTheRecordCoversEveryWriteAndHoldsNoSession(StaffAdminRoleRuleBase):
    def _events(self, **match):
        out = []
        for row in frappe.get_all(
            "API Audit Log",
            filters={"event_type": "data_modification"},
            fields=["name", "user", "details", "session_id"],
            order_by="creation asc, name asc",
        ):
            details = json.loads(row.details or "{}")
            if details.get("operation") == "staff_admin_role_change" and all(
                details.get(k) == v for k, v in match.items()
            ):
                out.append(frappe._dict(details, actor=row.user, session_id=row.session_id))
        return out

    def test_the_record_holds_no_session_id(self):
        target = self._target()
        doc = frappe.get_doc("User", target)
        doc.append("role_profiles", {"role_profile": PROFILE_OF[STAFF]})
        doc.save()
        events = self._events(target_user=target)
        self.assertTrue(events)
        self.assertEqual({e.session_id for e in events}, {""})

    def test_a_has_role_row_written_or_deleted_on_its_own_is_recorded(self):
        target = self._staffadmin_user("rowrec", roles=[MEMBER_PROFILE])
        row = frappe.get_doc(
            {"doctype": "Has Role", "parent": target, "parenttype": "User", "parentfield": "roles", "role": STAFF}
        )
        self._insert_as_app_code(row)
        self._delete_as_app_code("Has Role", row.name)
        self.assertEqual(
            [(e.role, e.change) for e in self._events(target_user=target)],
            [(STAFF, "added"), (STAFF, "removed")],
        )

    def test_a_role_profile_role_table_change_is_recorded(self):
        profile = frappe.get_doc(
            {
                "doctype": "Role Profile",
                "role_profile": f"SAR rec {frappe.generate_hash(length=6)}",
                "roles": [{"role": MEMBER_PROFILE}],
            }
        ).insert()
        profile.append("roles", {"role": STAFF})
        profile.save()
        profile.set("roles", [{"role": MEMBER_PROFILE}])
        profile.save()
        self.assertEqual(
            [(e.role, e.change) for e in self._events(role_profile=profile.name)],
            [(STAFF, "added"), (STAFF, "removed")],
        )
