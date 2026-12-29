"""
Two write rules, each judged on the STORED record.

1. `Member.user` (the member's login). Once it is set, only Roles.ADMIN_ROLES change or
   clear it. An empty link can be filled by whoever may write the member.

2. Role Profile mapping rows (Chapter Role Profile Mapping, Team Role Profile Assignment,
   MijnRood Role Mapping). A row saved on its own gets the same guard as its parent's save
   (same arguments: national_allowed, slot, the stored pairs of its parent), and a row stays
   with the parent it is stored under.
"""

import json

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

SYSTEM_PROFILE = "Verenigingen Administrator"  # grants System Manager
NATIONAL_PROFILE = "Verenigingen National Board Member"
PLAIN_PROFILE = "Verenigingen Auditor"  # a role the seat holder lacks
OWN_PROFILE = "Verenigingen Chapter Board Member"  # within the seat holder's own roles


def _put_row(doctype, name, data):
    """The resource route `PUT /api/resource/<doctype>/<name>` (frappe.api.v1.update_doc)."""
    from frappe.api import v1

    frappe.form_dict["data"] = json.dumps(data)
    try:
        return v1.update_doc(doctype, name)
    finally:
        frappe.form_dict.pop("data", None)


def _post_row(doctype, data):
    """The resource route `POST /api/resource/<doctype>` (frappe.api.v1.create_doc)."""
    from frappe.api import v1

    frappe.form_dict["data"] = json.dumps(data)
    try:
        return v1.create_doc(doctype)
    finally:
        frappe.form_dict.pop("data", None)


def _user_with_roles(first_name, *roles):
    email = f"{first_name.lower()}-{frappe.generate_hash(length=8)}0@example.com"
    frappe.get_doc(
        {
            "doctype": "User",
            "email": email,
            "first_name": first_name,
            "send_welcome_email": 0,
            "enabled": 1,
            "roles": [{"role": r} for r in roles],
        }
    ).insert()
    return email


class TestMemberUserLinkIsStaffOnceSet(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.chapter = self.create_test_chapter()
        self.seat = self.create_test_board_member(self.chapter.name)
        self.other_user = _user_with_roles("Other", "Verenigingen Member")
        self.own_user = _user_with_roles("Own", "Verenigingen Member")
        self.target = self.create_test_member(
            first_name="Linked", last_name="Target", email=self.own_user, user=self.own_user
        )
        self._enrol_in_chapter_for_login_tests(self.target.name)

    def _enrol_in_chapter_for_login_tests(self, member_name):
        frappe.get_doc(
            {
                "doctype": "Chapter Member",
                "parent": self.chapter.name,
                "parenttype": "Chapter",
                "parentfield": "members",
                "member": member_name,
                "chapter_join_date": today(),
                "enabled": 1,
                "status": "Active",
            }
        ).insert()

    def _stored_user(self, member_name=None):
        return frappe.db.get_value("Member", member_name or self.target.name, "user")

    def test_control_the_seat_may_write_this_member_but_not_move_the_login(self):
        """Control: the refusal below is about the login link, not about write access."""
        with self.as_user(self.seat.user):
            doc = frappe.get_doc("Member", self.target.name)
            self.assertTrue(doc.has_permission("write"))
            doc.notes = "edited by the seat"
            doc.save()
        self.assertEqual(frappe.db.get_value("Member", self.target.name, "notes"), "edited by the seat")
        self.assertEqual(self._stored_user(), self.own_user)

    def test_a_chapter_seat_cannot_move_or_clear_a_set_login(self):
        routes = {
            "doc.save, other account": lambda: self._save_as_doc({"user": self.other_user}),
            "doc.save, cleared": lambda: self._save_as_doc({"user": None}),
            "resource PUT": lambda: _put_row("Member", self.target.name, {"user": self.other_user}),
            "client.set_value": lambda: frappe.client.set_value(
                "Member", self.target.name, "user", self.other_user
            ),
        }
        with self.as_user(self.seat.user):
            for label, route in routes.items():
                with self.subTest(route=label):
                    with self.assertRaises(frappe.PermissionError):
                        route()
                    self.assertEqual(self._stored_user(), self.own_user)

    def _save_as_doc(self, values):
        doc = frappe.get_doc("Member", self.target.name)
        doc.update(values)
        doc.save()

    def test_a_save_that_leaves_the_login_alone_passes(self):
        """The same value sent back unchanged is not a change, whoever sends it."""
        with self.as_user(self.seat.user):
            self._save_as_doc({"user": self.own_user, "notes": "unchanged login"})
        self.assertEqual(self._stored_user(), self.own_user)

    def test_staff_may_change_and_clear_it(self):
        for role in ("Verenigingen Staff", "Verenigingen Administrator", "System Manager"):
            with self.subTest(role=role):
                actor = _user_with_roles("Staffer", role)
                with self.as_user(actor):
                    self._save_as_doc({"user": self.other_user})
                self.assertEqual(self._stored_user(), self.other_user)
                with self.as_user(actor):
                    self._save_as_doc({"user": None})
                self.assertFalse(self._stored_user())
                frappe.db.set_value("Member", self.target.name, "user", self.own_user)

    def test_filling_an_empty_login_stays_open_to_a_seat(self):
        member = self.create_test_member(first_name="Empty", last_name="Login", email=self.other_user)
        self._enrol_in_chapter_for_login_tests(member.name)
        self.assertFalse(self._stored_user(member.name))
        with self.as_user(self.seat.user):
            doc = frappe.get_doc("Member", member.name)
            doc.user = self.other_user
            doc.save()
        self.assertEqual(self._stored_user(member.name), self.other_user)

    def test_an_empty_string_counts_as_clearing_a_set_login(self):
        with self.as_user(self.seat.user):
            with self.assertRaises(frappe.PermissionError):
                self._save_as_doc({"user": ""})
        self.assertEqual(self._stored_user(), self.own_user)

    def test_a_member_changing_their_own_email_keeps_the_login_linked(self):
        new_email = f"renamed-{frappe.generate_hash(length=8)}0@example.com"
        with self.as_user(self.own_user):
            doc = frappe.get_doc("Member", self.target.name)
            doc.email = new_email
            doc.save()
        self.assertEqual(self._stored_user(), new_email)
        self.assertTrue(frappe.db.exists("User", new_email))

    def test_account_creation_in_a_seat_session_fills_an_empty_login(self):
        from verenigingen.services.member.account.member_user_account_service import (
            get_member_user_account_service,
        )

        member = self.create_test_member(first_name="Fill", last_name="Empty", email=self.other_user)
        self._enrol_in_chapter_for_login_tests(member.name)
        self.assertFalse(self._stored_user(member.name))
        with self.as_user(self.seat.user):
            result = get_member_user_account_service().create_member_user_account(
                member.name, send_welcome_email=False
            )
        self.assertTrue(result.success, getattr(result, "message", result))
        self.assertEqual(self._stored_user(member.name), self.other_user)


class _MappingRowBase(EnhancedTestCase):
    """Shared helpers: a mapped parent made by Administrator, rows read back from the database."""

    ROW = None
    SLOT = None
    PARENT_FIELD = None

    def _rows_stored_for_parent(self, parent):
        return frappe.get_all(
            self.ROW,
            filters={"parent": parent, "parenttype": self.PARENT},
            fields=["name", self.SLOT, "role_profile", "parent", "parenttype", "parentfield"],
            order_by="creation asc",
        )

    def _row_data(self, parent, slot_value, profile):
        return {
            "doctype": self.ROW,
            "parent": parent,
            "parenttype": self.PARENT,
            "parentfield": self.PARENT_FIELD,
            self.SLOT: slot_value,
            "role_profile": profile,
        }

    def _assert_row_unchanged(self, row):
        stored = frappe.db.get_value(
            self.ROW, row.name, [self.SLOT, "role_profile", "parent", "parenttype", "parentfield"], as_dict=True
        )
        self.assertEqual(stored.role_profile, row.role_profile)
        self.assertEqual(stored.parent, row.parent)
        self.assertEqual(stored.parenttype, row.parenttype)
        self.assertEqual(stored.parentfield, row.parentfield)


class TestChapterMappingRowsOnTheirOwn(_MappingRowBase):
    ROW = "Chapter Role Profile Mapping"
    PARENT = "Chapter"
    SLOT = "chapter_role"
    PARENT_FIELD = "board_role_specific_profiles"

    def setUp(self):
        super().setUp()
        old = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
        self.addCleanup(frappe.db.set_single_value, "Verenigingen Settings", "national_board_chapter", old)
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", None)
        self.chapter = self.create_test_chapter()
        self.other_chapter = self.create_test_chapter()
        self.role_a = self._new_chapter_role_for_rows("A")
        self.role_b = self._new_chapter_role_for_rows("B")
        self.row = self._map_row_as_administrator(self.chapter.name, self.role_a, OWN_PROFILE)
        self.other_row = self._map_row_as_administrator(self.other_chapter.name, self.role_b, OWN_PROFILE)

    def _new_chapter_role_for_rows(self, tag):
        return (
            frappe.get_doc(
                {
                    "doctype": "Chapter Role",
                    "role_name": f"Row Guard {tag} {frappe.generate_hash(length=6)}",
                    "permissions_level": "Basic",
                    "is_active": 1,
                }
            )
            .insert()
            .name
        )

    def _map_row_as_administrator(self, chapter_name, role, profile):
        doc = frappe.get_doc("Chapter", chapter_name)
        doc.enable_board_role_specific_profiles = 1
        doc.append(self.PARENT_FIELD, {"chapter_role": role, "role_profile": profile})
        doc.save()
        return self._rows_stored_for_parent(chapter_name)[-1]

    def test_a_seat_cannot_remap_a_row_to_a_profile_it_does_not_hold(self):
        seat = self.create_test_board_member(self.chapter.name)

        def by_doc_save(profile):
            row = frappe.get_doc(self.ROW, self.row.name)
            row.role_profile = profile
            row.save()

        routes = {
            "resource PUT": lambda p: _put_row(self.ROW, self.row.name, {"role_profile": p}),
            "doc.save on the row": by_doc_save,
            "client.set_value": lambda p: frappe.client.set_value(self.ROW, self.row.name, "role_profile", p),
        }
        for label, route in routes.items():
            for profile in (SYSTEM_PROFILE, PLAIN_PROFILE):
                with self.subTest(route=label, profile=profile):
                    try:
                        with self.as_user(seat.user):
                            self.assertNotIn("Verenigingen Auditor", frappe.get_roles())  # control
                            with self.assertRaises(frappe.ValidationError):
                                route(profile)
                        self._assert_row_unchanged(self.row)
                    finally:
                        frappe.db.set_value(self.ROW, self.row.name, "role_profile", self.row.role_profile)

    def test_a_seat_cannot_insert_a_row_with_a_profile_it_does_not_hold(self):
        seat = self.create_test_board_member(self.chapter.name)
        before = len(self._rows_stored_for_parent(self.chapter.name))
        data = self._row_data(self.chapter.name, self.role_b, SYSTEM_PROFILE)
        with self.as_user(seat.user):
            with self.assertRaises(frappe.ValidationError):
                _post_row(self.ROW, {k: v for k, v in data.items() if k != "doctype"})
            with self.assertRaises(frappe.ValidationError):
                frappe.get_doc(data).insert()
        self.assertEqual(len(self._rows_stored_for_parent(self.chapter.name)), before)

    def test_moving_a_stored_profile_to_another_role_counts_as_new(self):
        """Same pair test as the parent save: a profile mapped to one role, moved to a role of
        its own choosing, is a new pair and needs the editor's roles."""
        seat = self.create_test_board_member(self.chapter.name)
        admin_row = self._map_row_as_administrator(self.chapter.name, self.role_b, PLAIN_PROFILE)
        role_c = self._new_chapter_role_for_rows("C")
        with self.as_user(seat.user):
            with self.assertRaises(frappe.ValidationError):
                _put_row(self.ROW, admin_row.name, {self.SLOT: role_c})
        self._assert_row_unchanged(admin_row)

    def test_a_seat_may_still_do_what_its_roles_allow(self):
        seat = self.create_test_board_member(self.chapter.name)
        stored_by_admin = self._map_row_as_administrator(self.chapter.name, self.role_b, PLAIN_PROFILE)
        with self.as_user(seat.user):
            # a profile within the seat holder's own roles
            _put_row(self.ROW, self.row.name, {"role_profile": "Verenigingen Chapter Board Member"})
            # an unrelated field of a row whose stored profile the seat does not hold
            _put_row(self.ROW, stored_by_admin.name, {"description": "edited by the board"})
        self.assertEqual(frappe.db.get_value(self.ROW, stored_by_admin.name, "role_profile"), PLAIN_PROFILE)
        self.assertEqual(frappe.db.get_value(self.ROW, stored_by_admin.name, "description"), "edited by the board")

    def test_a_system_manager_may_map_what_the_parent_save_lets_it_map(self):
        manager = _user_with_roles("Sysman", "System Manager", "Verenigingen Administrator")
        with self.as_user(manager):
            _put_row(self.ROW, self.row.name, {"role_profile": SYSTEM_PROFILE})
        self.assertEqual(frappe.db.get_value(self.ROW, self.row.name, "role_profile"), SYSTEM_PROFILE)

    def test_the_national_profile_belongs_to_the_national_chapter_only(self):
        with self.assertRaisesRegex(frappe.ValidationError, "national"):
            _put_row(self.ROW, self.row.name, {"role_profile": NATIONAL_PROFILE})
        self._assert_row_unchanged(self.row)
        with self.assertRaisesRegex(frappe.ValidationError, "national"):
            frappe.get_doc(self._row_data(self.chapter.name, self.role_b, NATIONAL_PROFILE)).insert()
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", self.chapter.name)
        _put_row(self.ROW, self.row.name, {"role_profile": NATIONAL_PROFILE})
        self.assertEqual(frappe.db.get_value(self.ROW, self.row.name, "role_profile"), NATIONAL_PROFILE)

    def test_the_system_flag_of_the_parent_save_applies_to_a_row_too(self):
        row = frappe.get_doc(self._row_data(self.chapter.name, self.role_b, SYSTEM_PROFILE))
        row.flags.system_profile_mapping = True
        seat = self.create_test_board_member(self.chapter.name)
        with self.as_user(seat.user):
            row.insert()
        self.assertEqual(frappe.db.get_value(self.ROW, row.name, "role_profile"), SYSTEM_PROFILE)

    def test_a_row_never_moves_to_another_parent(self):
        """Even for an administrator: the row's parent is the stored one."""
        admin = _user_with_roles("Vadmin", "Verenigingen Administrator")
        cases = (
            ("ordinary to ordinary", None, self.row, self.other_chapter.name),
            ("national as source", self.chapter.name, self.row, self.other_chapter.name),
            ("national as target", self.other_chapter.name, self.row, self.other_chapter.name),
        )
        for label, national, row, target in cases:
            with self.subTest(case=label):
                frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", national)
                with self.as_user(admin):
                    for change in (
                        {"parent": target},
                        {"parenttype": "Team"},
                        {"parentfield": "default_board_role_profile"},
                    ):
                        with self.assertRaises(frappe.PermissionError):
                            _put_row(self.ROW, row.name, change)
                self._assert_row_unchanged(row)

    def test_a_parent_save_cannot_carry_a_row_stored_under_another_parent(self):
        doc = frappe.get_doc("Chapter", self.chapter.name)
        doc.append(
            self.PARENT_FIELD,
            {"name": self.other_row.name, "chapter_role": self._new_chapter_role_for_rows("C"), "role_profile": OWN_PROFILE},
        )
        with self.assertRaises(frappe.PermissionError):
            doc.save()
        self._assert_row_unchanged(self.other_row)
        self.assertEqual(
            [r.name for r in self._rows_stored_for_parent(self.other_chapter.name)], [self.other_row.name]
        )

    def test_a_parent_save_with_its_own_rows_passes(self):
        doc = frappe.get_doc("Chapter", self.chapter.name)
        doc.introduction = "own rows only"
        doc.save()
        self.assertEqual([r.name for r in self._rows_stored_for_parent(self.chapter.name)], [self.row.name])


class TestTeamMappingRowsOnTheirOwn(_MappingRowBase):
    ROW = "Team Role Profile Assignment"
    PARENT = "Team"
    SLOT = "team_role"
    PARENT_FIELD = "role_specific_profiles"

    def setUp(self):
        super().setUp()
        self.team = self.create_test_team()
        self.other_team = self.create_test_team()
        self.role_a = self._new_team_role_for_rows("A")
        self.role_b = self._new_team_role_for_rows("B")
        self.row = self._map_row_as_administrator(self.team.name, self.role_a, OWN_PROFILE)
        self.other_row = self._map_row_as_administrator(self.other_team.name, self.role_b, OWN_PROFILE)
        # A Verenigingen Administrator without System Manager may edit any team
        self.editor = _user_with_roles("Teamedit", "Verenigingen Administrator")

    def _new_team_role_for_rows(self, tag):
        return (
            frappe.get_doc(
                {
                    "doctype": "Team Role",
                    "role_name": f"Row Guard {tag} {frappe.generate_hash(length=6)}",
                    "is_active": 1,
                }
            )
            .insert()
            .name
        )

    def _map_row_as_administrator(self, team_name, role, profile):
        doc = frappe.get_doc("Team", team_name)
        doc.append(self.PARENT_FIELD, {"team_role": role, "role_profile": profile})
        doc.save()
        return self._rows_stored_for_parent(team_name)[-1]

    def test_an_editor_cannot_remap_or_add_a_row_beyond_their_roles(self):
        before = len(self._rows_stored_for_parent(self.team.name))
        with self.as_user(self.editor):
            self.assertNotIn("System Manager", frappe.get_roles())
            self.assertNotIn("Auditor", frappe.get_roles())
            with self.assertRaises(frappe.ValidationError):
                _put_row(self.ROW, self.row.name, {"role_profile": PLAIN_PROFILE})
            with self.assertRaises(frappe.ValidationError):
                frappe.client.set_value(self.ROW, self.row.name, "role_profile", PLAIN_PROFILE)
            with self.assertRaises(frappe.ValidationError):
                _post_row(self.ROW, {k: v for k, v in self._row_data(self.team.name, self.role_b, PLAIN_PROFILE).items() if k != "doctype"})
        self._assert_row_unchanged(self.row)
        self.assertEqual(len(self._rows_stored_for_parent(self.team.name)), before)

    def test_the_national_profile_never_belongs_on_a_team_row(self):
        with self.assertRaisesRegex(frappe.ValidationError, "national"):
            _put_row(self.ROW, self.row.name, {"role_profile": NATIONAL_PROFILE})
        self._assert_row_unchanged(self.row)

    def test_a_system_manager_and_the_system_flag_are_not_stopped(self):
        _put_row(self.ROW, self.row.name, {"role_profile": SYSTEM_PROFILE})
        self.assertEqual(frappe.db.get_value(self.ROW, self.row.name, "role_profile"), SYSTEM_PROFILE)
        row = frappe.get_doc(self._row_data(self.team.name, self.role_b, PLAIN_PROFILE))
        row.flags.system_profile_mapping = True
        with self.as_user(self.editor):
            row.insert()
        self.assertEqual(frappe.db.get_value(self.ROW, row.name, "role_profile"), PLAIN_PROFILE)

    def test_a_row_never_moves_to_another_team(self):
        with self.as_user(self.editor):
            with self.assertRaises(frappe.PermissionError):
                _put_row(self.ROW, self.row.name, {"parent": self.other_team.name})
        self._assert_row_unchanged(self.row)

    def test_a_parent_save_cannot_carry_a_row_stored_under_another_team(self):
        doc = frappe.get_doc("Team", self.team.name)
        doc.append(
            self.PARENT_FIELD,
            {"name": self.other_row.name, "team_role": self._new_team_role_for_rows("C"), "role_profile": OWN_PROFILE},
        )
        with self.assertRaises(frappe.PermissionError):
            doc.save()
        self._assert_row_unchanged(self.other_row)
        self.assertEqual([r.name for r in self._rows_stored_for_parent(self.other_team.name)], [self.other_row.name])


class TestMijnroodMappingRowsOnTheirOwn(_MappingRowBase):
    ROW = "MijnRood Role Mapping"
    PARENT = "MijnRood Sync Settings"
    SLOT = "mijnrood_role"
    PARENT_FIELD = "role_mapping"

    def setUp(self):
        super().setUp()
        settings = frappe.get_single(self.PARENT)
        settings.set(self.PARENT_FIELD, [])
        settings.append(
            self.PARENT_FIELD,
            {
                "mijnrood_role": "ROLE_ADMIN",
                "label": "Row guard",
                "create_volunteer": 1,
                "role_profile": OWN_PROFILE,
            },
        )
        settings.flags.ignore_validate = True  # set-up only; the rule under test is the row's own
        settings.save()
        self.row = self._rows_stored_for_parent(self.PARENT)[0]
        self.editor = _user_with_roles("Mrsync", "Verenigingen Administrator")

    def _rows_stored_for_parent(self, parent):
        return frappe.get_all(
            self.ROW,
            filters={"parent": parent, "parenttype": self.PARENT},
            fields=["name", self.SLOT, "role_profile", "verenigingen_role", "parent", "parenttype", "parentfield"],
            order_by="creation asc",
        )

    def test_an_editor_cannot_remap_a_row_beyond_their_roles(self):
        changes = {
            "profile": {"role_profile": PLAIN_PROFILE},
            "bare role": {"verenigingen_role": "System Manager"},
        }
        for label, change in changes.items():
            for route in ("PUT", "doc.save"):
                with self.subTest(change=label, route=route):
                    with self.as_user(self.editor):
                        self.assertNotIn("System Manager", frappe.get_roles())  # control
                        with self.assertRaises(frappe.ValidationError):
                            if route == "PUT":
                                _put_row(self.ROW, self.row.name, change)
                            else:
                                row = frappe.get_doc(self.ROW, self.row.name)
                                row.update(change)
                                row.save()
                    self._assert_row_unchanged(self.row)
                    self.assertFalse(frappe.db.get_value(self.ROW, self.row.name, "verenigingen_role"))

    def test_an_unrelated_edit_and_a_manager_are_not_stopped(self):
        with self.as_user(self.editor):
            row = frappe.get_doc(self.ROW, self.row.name)
            row.label = "Renamed by the editor"
            row.save()
        self.assertEqual(frappe.db.get_value(self.ROW, self.row.name, "label"), "Renamed by the editor")
        row = frappe.get_doc(self.ROW, self.row.name)
        row.role_profile = SYSTEM_PROFILE
        row.verenigingen_role = "System Manager"
        row.save()
        self.assertEqual(frappe.db.get_value(self.ROW, self.row.name, "role_profile"), SYSTEM_PROFILE)

    def test_a_row_never_moves_and_a_parent_save_carries_only_its_own(self):
        with self.as_user(self.editor):
            with self.assertRaises(frappe.PermissionError):
                _put_row(self.ROW, self.row.name, {"parent": "Some Other Settings"})
        self._assert_row_unchanged(self.row)
