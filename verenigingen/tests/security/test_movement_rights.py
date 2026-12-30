"""Who may create or change a Movement, its member rows and its tag rows.

System Manager / Verenigingen Administrator: everything. Verenigingen Staff: everything but delete.
A national movement: also a live seat on the national chapter's board. A chapter movement: also a
live seat on that chapter's board. A movement without either: staff and administrators only.
The stored row and the sent row are both judged.

Personas are built with the app's own provisioning (role profiles, board seats from the test factory).
Probe shortcuts, said once: a seat is ended / not yet started / switched off with a direct write on its
Chapter Board Member row (the seat's role stays, as it does until the next role sync), and a legacy
movement with neither scope is made with a direct write on ``is_national``.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.singleton_backup import SingletonSnapshotMixin


class TestMovementRights(SingletonSnapshotMixin, EnhancedTestCase):
    protected_singletons = ["Verenigingen Settings"]

    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        # A bench worker can refill the shared hook cache with another checkout's hooks: read this checkout's
        # hooks afresh, and say so when the entry is still missing instead of failing in a refusal test.
        frappe.client_cache.delete_value("app_hooks")
        self.assertTrue(
            [m for m in frappe.get_hooks("has_permission").get("Movement", []) if m.endswith("has_movement_permission")],
            "the Movement permission hook is not in the hook cache: clear-cache with this checkout and run again",
        )
        self.suffix_mv = frappe.generate_hash(length=6)
        self.national_mv = self.create_test_chapter()
        self.chapter_a_mv = self.create_test_chapter()
        self.chapter_b_mv = self.create_test_chapter()
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", self.national_mv.name)

    # ------------------------------------------------------------------ personas

    def _user_mv(self, label, profile=None, roles=None):
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        email = f"{label}-mv-{self.suffix_mv}0@example.org"
        self.create_test_user(email, roles=roles or ["Verenigingen Member"])
        if profile:
            assign_role_profile_to_user(email, profile)
        return email

    def _seat_mv(self, chapter, level="Basic"):
        return self.create_test_board_member(chapter.name, permissions_level=level)

    def _strip_staff_roles_mv(self, person):
        """Probe shortcut: leave only the seat's own role, so the check can only go by the seat.

        A seat on the national board brings the national profile, which carries the staff role; this
        persona stands for a national seat holder without it.
        """
        frappe.db.delete(
            "Has Role",
            {"parent": person.user, "role": ["in", ["Verenigingen Staff", "Verenigingen National Board Member"]]},
        )
        frappe.clear_cache(user=person.user)
        self.assertNotIn("Verenigingen Staff", frappe.get_roles(person.user), "fixture: the staff role is gone")
        self.assertIn("Verenigingen Chapter Board Member", frappe.get_roles(person.user), "fixture: seat role stays")

    def _seat_row_mv(self, person, chapter):
        return frappe.db.get_value(
            "Chapter Board Member", {"parent": chapter.name, "volunteer": person.volunteer}, "name"
        )

    def _also_seat_mv(self, person, chapter):
        """The same volunteer also sits on `chapter`'s board."""
        role = frappe.db.get_value("Chapter Board Member", {"volunteer": person.volunteer}, "chapter_role")
        doc = frappe.get_doc("Chapter", chapter.name)
        doc.append(
            "board_members",
            {"volunteer": person.volunteer, "chapter_role": role, "from_date": today(), "is_active": 1},
        )
        doc.save()

    def _movement_mv(self, label="m", chapter=None, national=False, members=(), tags=()):
        doc = frappe.get_doc(
            {
                "doctype": "Movement",
                "movement_name": f"Mv {label} {self.suffix_mv}",
                "status": "Active",
                "is_national": 1 if national else 0,
                "chapter": chapter.name if chapter else None,
            }
        )
        for volunteer in members:
            doc.append("members", {"volunteer": volunteer, "status": "Active", "join_date": today()})
        doc.insert()
        self.track_doc("Movement", doc.name)
        return doc

    def _legacy_movement_mv(self, label="legacy"):
        """A movement from before the chapter link: not national, no chapter."""
        doc = self._movement_mv(label, national=True)
        frappe.db.set_value("Movement", doc.name, "is_national", 0)
        return doc

    def _scenario_mv(self):
        s = frappe._dict()
        s.admin = self._user_mv("admin", profile="Verenigingen Administrator")
        s.staff = self._user_mv("staff", profile="Verenigingen Staff")
        s.member = self._user_mv("member")
        s.nat = self._seat_mv(self.national_mv)
        s.natseat = self._seat_mv(self.national_mv)
        self._strip_staff_roles_mv(s.natseat)
        s.a = self._seat_mv(self.chapter_a_mv)
        s.b = self._seat_mv(self.chapter_b_mv)
        s.volunteer_row = s.a.volunteer
        return s

    # ------------------------------------------------------------------ calls

    def _as_mv(self, user, fn):
        """(None, result) when `fn` ran as `user`, else (exception class name, message)."""
        original = frappe.session.user
        frappe.set_user(user)
        try:
            return None, fn()
        except Exception as exc:
            return type(exc).__name__, str(exc)
        finally:
            frappe.set_user(original)

    def _insert_mv(self, user, chapter=None, national=False, label="new"):
        def run():
            doc = frappe.get_doc(
                {
                    "doctype": "Movement",
                    "movement_name": f"Mv {label} {self.suffix_mv}",
                    "status": "Active",
                    "is_national": 1 if national else 0,
                    "chapter": chapter.name if chapter else None,
                }
            )
            doc.insert()
            self.track_doc("Movement", doc.name)
            return doc.name

        return self._as_mv(user, run)

    def _edit_mv(self, user, movement, **changes):
        """Edit `movement` as `user` the way the form does: load, change, save."""

        def run():
            doc = frappe.get_doc("Movement", movement.name)
            doc.update(changes)
            doc.save()
            return doc.name

        return self._as_mv(user, run)

    def _stored_mv(self, movement, field):
        return frappe.db.get_value("Movement", movement.name, field)

    def _may_mv(self, user, movement, ptype):
        def run():
            return frappe.has_permission("Movement", ptype, doc=movement.name)

        error, allowed = self._as_mv(user, run)
        self.assertIsNone(error, allowed)
        return bool(allowed)

    def _assert_ok_mv(self, outcome, note=""):
        self.assertIsNone(outcome[0], f"{note}: {outcome}")

    def _assert_refused_mv(self, outcome, note=""):
        self.assertEqual(outcome[0], "PermissionError", f"{note}: {outcome}")

    # ------------------------------------------------------------------ create

    def test_creating_a_national_movement(self):
        s = self._scenario_mv()
        for number, (user, allowed) in enumerate(
            (
                (s.admin, True),
                (s.staff, True),
                (s.natseat.user, True),
                (s.a.user, False),
                (s.member, False),
            )
        ):
            with self.subTest(user=user):
                outcome = self._insert_mv(user, national=True, label=f"n{number}")
                if allowed:
                    self._assert_ok_mv(outcome)
                else:
                    self._assert_refused_mv(outcome)

    def test_creating_a_chapter_movement(self):
        s = self._scenario_mv()
        for number, (user, chapter, allowed) in enumerate(
            (
                (s.a.user, self.chapter_a_mv, True),
                (s.a.user, self.chapter_b_mv, False),
                (s.b.user, self.chapter_a_mv, False),
                (s.natseat.user, self.chapter_a_mv, False),
                (s.staff, self.chapter_a_mv, True),
                (s.admin, self.chapter_b_mv, True),
                (s.member, self.chapter_a_mv, False),
            )
        ):
            with self.subTest(user=user, chapter=chapter.name):
                outcome = self._insert_mv(user, chapter=chapter, label=f"c{number}")
                if allowed:
                    self._assert_ok_mv(outcome)
                else:
                    self._assert_refused_mv(outcome)

    def test_a_new_movement_is_national_or_attached_to_a_chapter_never_both_nor_neither(self):
        s = self._scenario_mv()
        neither = self._insert_mv(s.staff, label="neither")
        self.assertEqual(neither[0], "ValidationError", neither)
        both = self._insert_mv(s.admin, chapter=self.chapter_a_mv, national=True, label="both")
        self.assertEqual(both[0], "ValidationError", both)
        self.assertFalse(frappe.db.exists("Movement", {"movement_name": f"Mv neither {self.suffix_mv}"}))
        self.assertFalse(frappe.db.exists("Movement", {"movement_name": f"Mv both {self.suffix_mv}"}))

    # ------------------------------------------------------------------ write

    def test_a_chapter_movement_is_changed_by_a_live_seat_of_that_chapter_and_by_staff(self):
        s = self._scenario_mv()
        movement = self._movement_mv("w", chapter=self.chapter_a_mv)
        for user, allowed in (
            (s.a.user, True),
            (s.staff, True),
            (s.admin, True),
            (s.b.user, False),
            (s.natseat.user, False),
            (s.member, False),
        ):
            with self.subTest(user=user):
                note = f"by {user}"
                outcome = self._edit_mv(user, movement, description=note)
                if allowed:
                    self._assert_ok_mv(outcome)
                    self.assertEqual(self._stored_mv(movement, "description"), note)
                else:
                    self._assert_refused_mv(outcome)
                    self.assertNotEqual(self._stored_mv(movement, "description"), note)

    def test_a_national_movement_is_changed_by_a_live_national_seat_and_by_staff(self):
        s = self._scenario_mv()
        movement = self._movement_mv("wn", national=True)
        for user, allowed in ((s.natseat.user, True), (s.staff, True), (s.a.user, False), (s.b.user, False)):
            with self.subTest(user=user):
                outcome = self._edit_mv(user, movement, description=f"by {user}")
                if allowed:
                    self._assert_ok_mv(outcome)
                else:
                    self._assert_refused_mv(outcome)

    def test_the_stored_row_and_the_sent_row_are_both_judged(self):
        s = self._scenario_mv()
        in_a = self._movement_mv("ma", chapter=self.chapter_a_mv)
        in_b = self._movement_mv("mb", chapter=self.chapter_b_mv)
        in_nat = self._movement_mv("mn", national=True)
        # stored side only: A's seat holder may not move A's movement out
        self._assert_refused_mv(self._edit_mv(s.a.user, in_a, chapter=self.chapter_b_mv.name), "A -> B")
        self.assertEqual(self._stored_mv(in_a, "chapter"), self.chapter_a_mv.name)
        # sent side only: B's seat holder may not pull A's movement into B
        self._assert_refused_mv(self._edit_mv(s.b.user, in_a, chapter=self.chapter_b_mv.name), "pull into B")
        self.assertEqual(self._stored_mv(in_a, "chapter"), self.chapter_a_mv.name)
        # to and from national
        self._assert_refused_mv(self._edit_mv(s.a.user, in_a, chapter=None, is_national=1), "A -> national")
        self._assert_refused_mv(self._edit_mv(s.natseat.user, in_nat, is_national=0, chapter=self.chapter_a_mv.name))
        self.assertEqual(self._stored_mv(in_a, "is_national"), 0)
        self.assertEqual(self._stored_mv(in_nat, "chapter"), None)
        # control: the right on both sides allows it, and staff may always move
        self._also_seat_mv(s.a, self.chapter_b_mv)
        self._assert_ok_mv(self._edit_mv(s.a.user, in_a, chapter=self.chapter_b_mv.name), "both seats")
        self.assertEqual(self._stored_mv(in_a, "chapter"), self.chapter_b_mv.name)
        self._assert_ok_mv(self._edit_mv(s.staff, in_b, chapter=self.chapter_a_mv.name), "staff moves")

    def test_a_movement_cannot_be_saved_both_national_and_attached_nor_scoped_to_neither(self):
        s = self._scenario_mv()
        scoped = self._movement_mv("sc", chapter=self.chapter_a_mv)
        both = self._edit_mv(s.staff, scoped, is_national=1)
        self.assertEqual(both[0], "ValidationError", both)
        neither = self._edit_mv(s.staff, scoped, chapter=None)
        self.assertEqual(neither[0], "ValidationError", neither)
        self.assertEqual(self._stored_mv(scoped, "chapter"), self.chapter_a_mv.name)

    def test_a_movement_without_a_scope_is_for_staff_and_administrators_only(self):
        s = self._scenario_mv()
        legacy = self._legacy_movement_mv()
        frappe.db.set_value("Movement", legacy.name, "coordinator", s.a.user)
        for user in (s.a.user, s.natseat.user, s.b.user):
            with self.subTest(user=user, note="the coordinator field gives no right"):
                self._assert_refused_mv(self._edit_mv(user, legacy, description=f"by {user}"))
        self._assert_ok_mv(self._edit_mv(s.staff, legacy, description="by staff"), "staff keeps saving it")
        self._assert_ok_mv(self._edit_mv(s.admin, legacy, description="by admin"))
        self.assertEqual(self._stored_mv(legacy, "description"), "by admin")
        self.assertEqual(self._stored_mv(legacy, "is_national"), 0)

    def test_only_a_live_seat_counts(self):
        s = self._scenario_mv()
        movement = self._movement_mv("seat", chapter=self.chapter_a_mv)
        row = self._seat_row_mv(s.a, self.chapter_a_mv)
        self._assert_ok_mv(self._edit_mv(s.a.user, movement, description="live"), "control: live seat")
        for label, values in (
            ("ended", {"to_date": add_days(today(), -1)}),
            ("not started", {"from_date": add_days(today(), 1)}),
            ("switched off", {"is_active": 0}),
        ):
            with self.subTest(seat=label):
                before = {key: frappe.db.get_value("Chapter Board Member", row, key) for key in values}
                for key, value in values.items():
                    frappe.db.set_value("Chapter Board Member", row, key, value)
                self.assertIn("Verenigingen Chapter Board Member", frappe.get_roles(s.a.user), "role stays")
                self._assert_refused_mv(self._edit_mv(s.a.user, movement, description=label), label)
                self.assertNotEqual(self._stored_mv(movement, "description"), label)
                for key, value in before.items():
                    frappe.db.set_value("Chapter Board Member", row, key, value)
        self._assert_ok_mv(self._edit_mv(s.a.user, movement, description="live again"), "control restored")

    def test_a_seat_on_a_deactivated_chapter_role_does_not_count(self):
        s = self._scenario_mv()
        movement = self._movement_mv("role", chapter=self.chapter_a_mv)
        role = frappe.db.get_value("Chapter Board Member", {"volunteer": s.a.volunteer}, "chapter_role")
        frappe.db.set_value("Chapter Role", role, "is_active", 0)
        self._assert_refused_mv(self._edit_mv(s.a.user, movement, description="role off"))

    def test_the_national_seat_is_the_one_of_the_configured_national_chapter(self):
        s = self._scenario_mv()
        movement = self._movement_mv("nc", national=True)
        self._assert_ok_mv(self._edit_mv(s.natseat.user, movement, description="n"))
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", self.chapter_b_mv.name)
        self._assert_refused_mv(self._edit_mv(s.natseat.user, movement, description="old national"))
        self._assert_ok_mv(self._edit_mv(s.b.user, movement, description="new national"))
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", None)
        self._assert_refused_mv(self._edit_mv(s.b.user, movement, description="none configured"))
        self._assert_ok_mv(self._edit_mv(s.staff, movement, description="staff"))

    # ------------------------------------------------------------------ who reaches the check

    def test_provisioned_national_board_users_reach_the_check_with_roles_that_have_rights_on_the_doctype(self):
        s = self._scenario_mv()
        roles = frappe.get_roles(s.nat.user)
        for role in ("Verenigingen Chapter Board Member", "Verenigingen Staff"):
            self.assertIn(role, roles, "a seat on the national board brings the national profile")
        national = self._movement_mv("np", national=True)
        in_a = self._movement_mv("npa", chapter=self.chapter_a_mv)
        self._assert_ok_mv(self._edit_mv(s.nat.user, national, description="by national board"))
        # Characterisation, not a wish: the staff role in that profile is what lets this user change
        # every movement. A seat-only holder (s.natseat, same seat without the staff role) may not.
        self._assert_ok_mv(self._edit_mv(s.nat.user, in_a, description="by staff role"))
        self._assert_refused_mv(self._edit_mv(s.natseat.user, in_a, description="by seat only"))

    # ------------------------------------------------------------------ delete and share

    def test_staff_cannot_delete_and_administrators_can(self):
        s = self._scenario_mv()
        movement = self._movement_mv("del", chapter=self.chapter_a_mv)
        self.assertFalse(self._may_mv(s.staff, movement, "delete"))
        self.assertFalse(self._may_mv(s.a.user, movement, "delete"))
        self.assertTrue(self._may_mv(s.admin, movement, "delete"))
        self._assert_refused_mv(self._as_mv(s.staff, lambda: frappe.delete_doc("Movement", movement.name)))
        self.assertTrue(frappe.db.exists("Movement", movement.name))

    def test_form_permissions_follow_the_same_rule_and_reading_follows_the_reading_rule(self):
        s = self._scenario_mv()
        movement = self._movement_mv("form", chapter=self.chapter_a_mv)
        for ptype in ("write", "share"):
            self.assertTrue(self._may_mv(s.a.user, movement, ptype), ptype)
            self.assertFalse(self._may_mv(s.b.user, movement, ptype), ptype)
            self.assertFalse(self._may_mv(s.natseat.user, movement, ptype), ptype)
        # Reading: whoever may change it and staff; test_movement_read_scope covers the rule in full.
        for user, reads in ((s.a.user, True), (s.staff, True), (s.member, False), (s.b.user, False)):
            self.assertEqual(self._may_mv(user, movement, "read"), reads, user)
            error, names = self._as_mv(user, lambda: frappe.get_list("Movement", pluck="name", limit_page_length=0))
            self.assertIsNone(error, names)
            self.assertEqual(movement.name in names, reads, user)

    # ------------------------------------------------------------------ rows on their own

    def _insert_row_mv(self, user, doctype, movement, **values):
        def run():
            row = frappe.get_doc(
                {
                    "doctype": doctype,
                    "parent": movement.name,
                    "parenttype": "Movement",
                    "parentfield": "members" if doctype == "Movement Member" else "related_tags",
                    **values,
                }
            )
            row.insert()
            return row.name

        return self._as_mv(user, run)

    def _member_row_values_mv(self, volunteer):
        return {"volunteer": volunteer, "status": "Active", "join_date": today()}

    def test_a_member_row_saved_on_its_own_follows_the_movement_rule(self):
        s = self._scenario_mv()
        in_a = self._movement_mv("ra", chapter=self.chapter_a_mv)
        in_b = self._movement_mv("rb", chapter=self.chapter_b_mv)
        in_nat = self._movement_mv("rn", national=True)
        legacy = self._legacy_movement_mv("rl")
        values = self._member_row_values_mv(s.b.volunteer)
        for user, movement, allowed in (
            (s.a.user, in_a, True),
            (s.a.user, in_b, False),
            (s.a.user, in_nat, False),
            (s.a.user, legacy, False),
            (s.natseat.user, in_nat, True),
            (s.natseat.user, in_a, False),
            (s.staff, in_b, True),
            (s.member, in_a, False),
        ):
            with self.subTest(user=user, movement=movement.name):
                before = frappe.db.count("Movement Member", {"parent": movement.name})
                outcome = self._insert_row_mv(user, "Movement Member", movement, **values)
                if allowed:
                    self._assert_ok_mv(outcome)
                    self.assertEqual(frappe.db.count("Movement Member", {"parent": movement.name}), before + 1)
                else:
                    self._assert_refused_mv(outcome)
                    self.assertEqual(frappe.db.count("Movement Member", {"parent": movement.name}), before)

    def test_a_member_row_cannot_be_changed_or_moved_on_its_own_without_the_right(self):
        s = self._scenario_mv()
        in_a = self._movement_mv("ra2", chapter=self.chapter_a_mv, members=[s.a.volunteer])
        in_b = self._movement_mv("rb2", chapter=self.chapter_b_mv, members=[s.b.volunteer])
        row_a = frappe.db.get_value("Movement Member", {"parent": in_a.name}, "name")
        row_b = frappe.db.get_value("Movement Member", {"parent": in_b.name}, "name")

        def set_status(user, row, status):
            return self._as_mv(user, lambda: frappe.client.set_value("Movement Member", row, "status", status))

        self._assert_ok_mv(set_status(s.a.user, row_a, "Inactive"), "control: own chapter's row")
        self.assertEqual(frappe.db.get_value("Movement Member", row_a, "status"), "Inactive")
        self._assert_refused_mv(set_status(s.a.user, row_b, "Inactive"), "other chapter's row")
        self.assertEqual(frappe.db.get_value("Movement Member", row_b, "status"), "Active")

        def move(user, row, parent):
            def run():
                doc = frappe.get_doc("Movement Member", row)
                doc.parent = parent
                doc.save()

            return self._as_mv(user, run)

        self._assert_refused_mv(move(s.a.user, row_a, in_b.name), "A's seat moves a row to B")
        self.assertEqual(frappe.db.get_value("Movement Member", row_a, "parent"), in_a.name)
        self._also_seat_mv(s.a, self.chapter_b_mv)
        self._assert_refused_mv(move(s.a.user, row_a, in_b.name), "seats on both sides still keep the row in place")
        self.assertEqual(frappe.db.get_value("Movement Member", row_a, "parent"), in_a.name)
        self._assert_refused_mv(move(s.staff, row_b, in_a.name), "staff too")

    def test_a_movement_save_does_not_take_over_a_row_of_another_movement(self):
        s = self._scenario_mv()
        self._also_seat_mv(s.a, self.chapter_b_mv)
        in_a = self._movement_mv("ra3", chapter=self.chapter_a_mv, members=[s.a.volunteer])
        in_b = self._movement_mv("rb3", chapter=self.chapter_b_mv)
        row_a = frappe.db.get_value("Movement Member", {"parent": in_a.name}, "name")

        def take_over():
            doc = frappe.get_doc("Movement", in_b.name)
            doc.append(
                "members",
                {"name": row_a, "volunteer": s.a.volunteer, "status": "Active", "join_date": today()},
            )
            doc.save()

        self._assert_refused_mv(self._as_mv(s.a.user, take_over))
        self.assertEqual(frappe.db.get_value("Movement Member", row_a, "parent"), in_a.name)

        def add_own_row():
            doc = frappe.get_doc("Movement", in_b.name)
            doc.append("members", {"volunteer": s.b.volunteer, "status": "Active", "join_date": today()})
            doc.save()

        self._assert_ok_mv(self._as_mv(s.a.user, add_own_row), "control: a new row on a movement the user may change")
        self.assertEqual(frappe.db.count("Movement Member", {"parent": in_b.name}), 1)

    def test_a_tag_row_saved_on_its_own_follows_the_movement_rule(self):
        s = self._scenario_mv()
        tag = self._tag_mv()
        in_a = self._movement_mv("ta", chapter=self.chapter_a_mv)
        in_b = self._movement_mv("tb", chapter=self.chapter_b_mv)
        self._assert_ok_mv(self._insert_row_mv(s.a.user, "Movement Tag", in_a, tag=tag), "control")
        self._assert_refused_mv(self._insert_row_mv(s.a.user, "Movement Tag", in_b, tag=tag))
        self._assert_ok_mv(self._insert_row_mv(s.staff, "Movement Tag", in_b, tag=tag), "staff")

    def test_a_tag_row_stays_under_its_movement(self):
        s = self._scenario_mv()
        self._also_seat_mv(s.a, self.chapter_b_mv)
        in_a = self._movement_mv("tc", chapter=self.chapter_a_mv)
        in_b = self._movement_mv("td", chapter=self.chapter_b_mv)
        self._assert_ok_mv(self._insert_row_mv(s.a.user, "Movement Tag", in_a, tag=self._tag_mv()), "control")
        row = frappe.db.get_value("Movement Tag", {"parent": in_a.name}, "name")

        def move():
            doc = frappe.get_doc("Movement Tag", row)
            doc.parent = in_b.name
            doc.save()

        for user in (s.a.user, s.staff):
            self._assert_refused_mv(self._as_mv(user, move), "the right on both movements does not move a row")
            self.assertEqual(frappe.db.get_value("Movement Tag", row, "parent"), in_a.name)

    def _tag_mv(self):
        name = f"Mv tag {self.suffix_mv}"
        if not frappe.db.exists("Activity Tag", name):
            doc = frappe.get_doc({"doctype": "Activity Tag", "tag_name": name})
            doc.insert()
            self.track_doc("Activity Tag", doc.name)
        return name

    def test_a_member_row_cannot_be_deleted_on_its_own_by_a_seat_holder_or_staff(self):
        s = self._scenario_mv()
        movement = self._movement_mv("rd", chapter=self.chapter_a_mv, members=[s.a.volunteer])
        row = frappe.db.get_value("Movement Member", {"parent": movement.name}, "name")
        for user in (s.a.user, s.b.user, s.staff):
            self._assert_refused_mv(self._as_mv(user, lambda: frappe.delete_doc("Movement Member", row)), user)
        self.assertTrue(frappe.db.exists("Movement Member", row))

        def drop_row_in_the_form():
            doc = frappe.get_doc("Movement", movement.name)
            doc.set("members", [])
            doc.save()

        self._assert_ok_mv(self._as_mv(s.a.user, drop_row_in_the_form), "the form's way stays open to the seat")
        self.assertFalse(frappe.db.exists("Movement Member", row))
