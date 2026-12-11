"""A seat on an INACTIVE Chapter Role grants nothing in the remaining seat-only readers (#3135 slice B).

Slice A (test_seat_readers_inactive_role_3135) covered four display readers. These are the GRANT sites:
permissions.py chapter-list/treasurer/termination/Chapter Member gates, ChapterPermissionService
shared-chapter access and project_permissions chapter gates. Seats are real rows from
``create_test_board_member``; the role is deactivated through a real Chapter Role save (Desk path).
"""

import frappe

from verenigingen import permissions
from verenigingen.services.chapter.chapter_permission_service import ChapterPermissionService
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils import project_permissions as pp


class TestSeatReadersInactiveRole3135B(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        run = frappe.generate_hash(length=6)
        self.chapter = self.create_test_chapter(chapter_name=f"TEST 3135B {run}")
        self.live = self.create_test_board_member(
            self.chapter.name, role_name=f"Seat 3135B live {run}", permissions_level="Financial"
        )
        self.dead_role = self.create_test_board_member(
            self.chapter.name,
            role_name=f"Seat 3135B dead {run}",
            permissions_level="Financial",
            first_name="Dead",
        )
        self.dead_seat = self.create_test_board_member(
            self.chapter.name,
            role_name=f"Seat 3135B seat {run}",
            permissions_level="Financial",
            first_name="Seat",
        )
        role = frappe.get_doc("Chapter Role", self._role_of(self.dead_role))
        role.is_active = 0
        with self.as_user("Administrator"):
            role.save()
        frappe.db.set_value(
            "Chapter Board Member",
            {"parent": self.chapter.name, "volunteer": self.dead_seat.volunteer},
            "is_active",
            0,
        )
        permissions.invalidate_board_seat_memo()
        pp.invalidate_volunteer_lookup_memo()

    def _role_of(self, who):
        return frappe.db.get_value(
            "Chapter Board Member",
            {"parent": self.chapter.name, "volunteer": who.volunteer},
            "chapter_role",
        )

    def _project(self):
        with self.as_user("Administrator"):
            project = frappe.get_doc(
                {
                    "doctype": "Project",
                    "project_name": f"3135B project {frappe.generate_hash(length=6)}",
                    "custom_chapter": self.chapter.name,
                }
            ).insert()
        self.factory.track_document("Project", project.name, priority=2)
        return project

    def _indirect_project(self):
        """No custom_chapter: only the 'project name contains chapter name' path can match."""
        with self.as_user("Administrator"):
            project = frappe.get_doc(
                {"doctype": "Project", "project_name": f"{self.chapter.name} 3135B indirect"}
            ).insert()
        self.factory.track_document("Project", project.name, priority=2)
        return project

    def _target_member(self):
        target = self.create_test_member(first_name="Target", last_name="Three135b")
        frappe.get_doc(
            {
                "doctype": "Chapter Member",
                "parent": self.chapter.name,
                "parenttype": "Chapter",
                "parentfield": "members",
                "member": target.name,
                "enabled": 1,
                "status": "Active",
            }
        ).db_insert()
        return target

    # Each reader maps a seat holder to "does this seat grant access to the chapter?"
    def _grant_readers_3135b(self):
        chapter = self.chapter.name
        project = self._project()
        indirect_project = self._indirect_project()
        target = self._target_member()
        service = ChapterPermissionService()

        def in_list(rows):
            return chapter in rows

        def chapter_mentioned(sql):
            return chapter in (sql or "")

        return {
            "permissions._query_user_chapter_memberships": lambda w: in_list(
                permissions._query_user_chapter_memberships(w.user)
            ),
            "permissions._query_user_treasurer_chapters": lambda w: in_list(
                permissions._query_user_treasurer_chapters(w.user)
            ),
            "permissions._get_board_chapters_for_member": lambda w: in_list(
                permissions._get_board_chapters_for_member(w.member)
            ),
            "permissions.can_access_termination_functions": lambda w: bool(
                permissions.can_access_termination_functions(w.user)
            ),
            "permissions.get_chapter_member_permission_query": lambda w: chapter_mentioned(
                permissions.get_chapter_member_permission_query(w.user)
            ),
            "permissions.get_termination_permission_query": lambda w: chapter_mentioned(
                permissions.get_termination_permission_query(w.user)
            ),
            "ChapterPermissionService._has_shared_chapter_access": lambda w: service._has_shared_chapter_access(
                w.member, target.name
            ),
            "project_permissions.user_has_any_chapter_projects": lambda w: bool(
                pp.user_has_any_chapter_projects(w.user)
            ),
            "project_permissions.user_has_project_chapter_access": lambda w: bool(
                pp.user_has_project_chapter_access(w.user, project.name, "read")
            ),
            "project_permissions.user_has_project_chapter_access (indirect, name match)": lambda w: bool(
                pp.user_has_project_chapter_access(w.user, indirect_project.name, "read")
            ),
            "project_permissions.get_chapter_permission_level": lambda w: bool(
                pp.get_chapter_permission_level(chapter, w.volunteer, "read")
            ),
            "project_permissions.get_project_permission_query_conditions": lambda w: chapter_mentioned(
                pp.get_project_permission_query_conditions(w.user)
            ),
            "project_permissions.get_user_project_teams": lambda w: any(
                c.get("chapter_name") == chapter
                for c in (pp.get_user_project_teams(w.user) or {}).get("chapters", [])
            ),
        }

    def _check(self, who, expected):
        for name, reader in self._grant_readers_3135b().items():
            with self.subTest(reader=name):
                permissions.invalidate_board_seat_memo()
                pp.invalidate_volunteer_lookup_memo()
                with self.as_user(who.user):
                    got = reader(who)
                self.assertEqual(got, expected)

    def test_active_seat_on_active_role_grants(self):
        self.assertEqual(frappe.db.get_value("Chapter Role", self._role_of(self.live), "is_active"), 1)
        self._check(self.live, True)

    def test_active_seat_on_inactive_role_grants_nothing(self):
        self.assertEqual(frappe.db.get_value("Chapter Role", self._role_of(self.dead_role), "is_active"), 0)
        self.assertEqual(
            frappe.db.get_value(
                "Chapter Board Member",
                {"parent": self.chapter.name, "volunteer": self.dead_role.volunteer},
                "is_active",
            ),
            1,
        )
        self._check(self.dead_role, False)

    def test_inactive_seat_grants_nothing(self):
        self._check(self.dead_seat, False)

    def test_seat_whose_role_row_is_gone_grants_nothing(self):
        """Fail closed: an inner join drops a seat with no Chapter Role row (a LEFT JOIN would admit it)."""
        orphan = self.create_test_board_member(
            self.chapter.name,
            role_name=f"Seat 3135B gone {frappe.generate_hash(length=6)}",
            permissions_level="Financial",
            first_name="Gone",
        )
        role_name = self._role_of(orphan)
        # #3480: delete_doc now refuses a role a seat still names, force included. The premise is
        # already-corrupt state, which delete_doc can no longer build, so remove the row raw.
        frappe.db.delete("Chapter Role", {"name": role_name})
        self.assertFalse(frappe.db.exists("Chapter Role", role_name))
        self.assertEqual(
            frappe.db.get_value(
                "Chapter Board Member",
                {"parent": self.chapter.name, "volunteer": orphan.volunteer},
                "is_active",
            ),
            1,
        )
        self._check(orphan, False)
