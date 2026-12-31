"""Who may read a Movement, its member rows and its tag rows.

System Manager / Verenigingen Administrator / Verenigingen Staff: every movement. Whoever may change
a movement (a live seat on the board the movement falls under) reads it. Anyone else reads only the
movements they belong to: an ACTIVE member row for their own Volunteer. The list, the form, the member
and tag rows on their own, search, the report view and single-value reads all follow that one rule.

Every desk call is a real ``frappe.handler.execute_cmd`` dispatch with test mode off. Personas are built
with the app's own provisioning (test factory, role profiles, board seats). Probe shortcuts, said once:
``Member.user`` is linked with a direct write (the link an account-creation request would write), and the
national seat holder's staff role is taken away with a direct write so that only the seat can speak.
"""

import json

import frappe
from frappe.utils import today
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.singleton_backup import SingletonSnapshotMixin

_NO_DEV_MODE_MRS = object()
READ_PTYPES_MRS = ("read", "select", "print", "email", "export", "report")


class TestMovementReadScope(SingletonSnapshotMixin, EnhancedTestCase):
    protected_singletons = ["Verenigingen Settings"]

    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        # A bench worker can refill the shared hook cache with another checkout's hooks.
        frappe.client_cache.delete_value("app_hooks")
        self.suffix_mrs = frappe.generate_hash(length=6)
        self.national_mrs = self.create_test_chapter()
        self.chapter_a_mrs = self.create_test_chapter()
        self.chapter_b_mrs = self.create_test_chapter()
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", self.national_mrs.name)
        self._build_scenario_mrs()

    # ------------------------------------------------------------------ personas and rows

    def _person_mrs(self, label, volunteer=True):
        email = f"{label}-mrs-{self.suffix_mrs}0@example.org"
        member = self.create_test_member(first_name=label, last_name="Mrs", email=email, status="Active")
        user = self.create_test_user(email, roles=["Verenigingen Member"])
        user.append("role_profiles", {"role_profile": "Verenigingen Volunteer"})
        user.save()
        member.db_set("user", user.name, update_modified=False)
        volunteer_name = None
        if volunteer:
            volunteer_name = self.create_test_volunteer(member=member.name).name
            frappe.db.set_value("Volunteer", volunteer_name, "status", "Active")
        return frappe._dict(user=user.name, member=member.name, volunteer=volunteer_name)

    def _profile_user_mrs(self, label, profile):
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        email = f"{label}-mrs-{self.suffix_mrs}0@example.org"
        self.create_test_user(email, roles=["Verenigingen Member"])
        assign_role_profile_to_user(email, profile)
        return email

    def _seat_without_staff_role_mrs(self, chapter):
        """A seat holder whose only extra role is the seat's own (a national seat brings the staff role)."""
        person = self.create_test_board_member(chapter.name, permissions_level="Basic")
        frappe.db.delete(
            "Has Role",
            {"parent": person.user, "role": ["in", ["Verenigingen Staff", "Verenigingen National Board Member"]]},
        )
        frappe.clear_cache(user=person.user)
        self.assertNotIn("Verenigingen Staff", frappe.get_roles(person.user), "fixture: no staff role")
        return person

    def _movement_mrs(self, label, chapter=None, national=False, rows=()):
        doc = frappe.get_doc(
            {
                "doctype": "Movement",
                "movement_name": f"Mrs {label} {self.suffix_mrs}",
                "description": f"about {label}",
                "status": "Active",
                "is_national": 1 if national else 0,
                "chapter": chapter.name if chapter else None,
                "related_tags": [{"tag": self.tag_mrs}],
            }
        )
        for volunteer, status in rows:
            doc.append("members", {"volunteer": volunteer, "status": status, "join_date": today()})
        doc.insert()
        self.track_doc("Movement", doc.name)
        return doc.name

    def _build_scenario_mrs(self):
        self.tag_mrs = f"mrs-tag-{self.suffix_mrs}"
        frappe.get_doc({"doctype": "Activity Tag", "tag_name": self.tag_mrs}).insert()
        self.track_doc("Activity Tag", self.tag_mrs)

        self.joined = self._person_mrs("joined")  # active in A, inactive in the national one
        self.lapsed = self._person_mrs("lapsed")  # only an inactive row, in A
        self.outsider = self._person_mrs("outsider")  # a volunteer in no movement
        self.plain = self._person_mrs("plain", volunteer=False)  # a member without a Volunteer
        self.admin = self._profile_user_mrs("admin", "Verenigingen Administrator")
        self.staff = self._profile_user_mrs("staff", "Verenigingen Staff")
        self.seat_a = self.create_test_board_member(self.chapter_a_mrs.name, permissions_level="Basic")
        self.seat_b = self.create_test_board_member(self.chapter_b_mrs.name, permissions_level="Basic")
        self.seat_nat = self._seat_without_staff_role_mrs(self.national_mrs)

        self.mv_a = self._movement_mrs(
            "a", chapter=self.chapter_a_mrs, rows=[(self.joined.volunteer, "Active"), (self.lapsed.volunteer, "Inactive")]
        )
        self.mv_b = self._movement_mrs("b", chapter=self.chapter_b_mrs, rows=[(self.seat_a.volunteer, "Active")])
        self.mv_nat = self._movement_mrs("nat", national=True, rows=[(self.joined.volunteer, "Inactive")])
        self.all_mrs = {self.mv_a, self.mv_b, self.mv_nat}
        # (user, the movements of this test they may read)
        self.expected_mrs = (
            ("joined", self.joined.user, {self.mv_a}),
            ("lapsed", self.lapsed.user, set()),
            ("outsider", self.outsider.user, set()),
            ("plain", self.plain.user, set()),
            ("seat_a", self.seat_a.user, {self.mv_a, self.mv_b}),  # own chapter's, and a member of b
            ("seat_b", self.seat_b.user, {self.mv_b}),
            ("seat_nat", self.seat_nat.user, {self.mv_nat}),
            ("staff", self.staff, set(self.all_mrs)),
            ("admin", self.admin, set(self.all_mrs)),
            ("Administrator", "Administrator", set(self.all_mrs)),
        )

    # ------------------------------------------------------------------ calls

    def _call_mrs(self, user, cmd, **args):
        """Real dispatch as `user`: (None, response message) or (exception class name, text)."""
        args = {k: (json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in args.items()}
        env = EnvironBuilder(path=f"/api/method/{cmd}", data=args, method="POST").get_environ()
        original, in_test = frappe.session.user, frappe.flags.in_test
        dev_mode = frappe.conf.get("developer_mode", _NO_DEV_MODE_MRS)
        frappe.conf["developer_mode"] = 0
        frappe.set_user(user)
        frappe.flags.in_test = False  # Mock justified: Infrastructure - real dispatch outside test mode
        frappe.local.request = Request(env)  # Mock justified: Infrastructure - request context
        frappe.local.form_dict = frappe._dict(args)  # Mock justified: Infrastructure - request-local form data
        frappe.local.response = frappe._dict(docs=[])  # Mock justified: Infrastructure - request-local response
        try:
            returned = frappe.handler.execute_cmd(cmd)
            message = frappe.local.response.get("message", returned)
            return None, (message if message is not None else frappe.local.response.get("docs"))
        except Exception as exc:
            return type(exc).__name__, str(exc)
        finally:
            frappe.flags.in_test = in_test  # Mock justified: Infrastructure - restore test-mode flag
            frappe.local.message_log = []  # Mock justified: Infrastructure - a refusal's message stays here
            frappe.set_user(original)
            if dev_mode is _NO_DEV_MODE_MRS:
                frappe.conf.pop("developer_mode", None)
            else:
                frappe.conf["developer_mode"] = dev_mode

    def _ok_mrs(self, outcome):
        self.assertIsNone(outcome[0], outcome)
        return outcome[1]

    def _assert_every_persona_mrs(self, shown):
        """`shown(user)` is the set of this test's movements a route gives the user."""
        for label, user, expected in self.expected_mrs:
            with self.subTest(persona=label):
                self.assertEqual(shown(user) & self.all_mrs, expected)

    def _row_mrs(self, doctype, movement):
        return frappe.db.get_value(doctype, {"parent": movement, "parenttype": "Movement"}, "name")

    # ------------------------------------------------------------------ the movement itself

    def test_the_list_holds_only_the_movements_the_user_may_read(self):
        def shown(user):
            with self.set_user(user):
                return set(frappe.get_list("Movement", pluck="name", limit_page_length=0))

        self._assert_every_persona_mrs(shown)

    def test_the_desk_list_call_holds_only_those_movements(self):
        def shown(user):
            rows = self._ok_mrs(
                self._call_mrs(user, "frappe.client.get_list", doctype="Movement", limit_page_length=0)
            )
            return {row["name"] for row in rows}

        self._assert_every_persona_mrs(shown)

    def test_link_search_finds_only_those_movements(self):
        def shown(user):
            rows = self._ok_mrs(
                self._call_mrs(
                    user, "frappe.desk.search.search_link", doctype="Movement", txt=self.suffix_mrs, page_length=50
                )
            )
            return {row["value"] for row in rows}

        self._assert_every_persona_mrs(shown)

    def test_the_report_view_and_its_count_hold_only_those_movements(self):
        def shown(user):
            data = self._ok_mrs(
                self._call_mrs(
                    user,
                    "frappe.desk.reportview.get",
                    doctype="Movement",
                    fields=["`tabMovement`.`name`", "`tabMovement Member`.`volunteer`"],
                    filters=[["Movement", "name", "like", f"%{self.suffix_mrs}"]],
                    page_length=100,
                )
            )
            return {row[0] for row in (data or {}).get("values", [])}

        def counted(user):
            count = self._ok_mrs(
                self._call_mrs(
                    user,
                    "frappe.desk.reportview.get_count",
                    doctype="Movement",
                    filters=[["Movement", "name", "like", f"%{self.suffix_mrs}"]],
                )
            )
            return int(count)

        self._assert_every_persona_mrs(shown)
        for label, user, expected in self.expected_mrs:
            with self.subTest(count_for=label):
                self.assertEqual(counted(user), len(expected))

    def test_a_single_value_read_answers_only_for_those_movements(self):
        def shown(user):
            found = set()
            for movement in self.all_mrs:
                error, value = self._call_mrs(
                    user,
                    "frappe.client.get_value",
                    doctype="Movement",
                    filters={"name": movement},
                    fieldname="description",
                )
                if not error and value:
                    found.add(movement)
            return found

        self._assert_every_persona_mrs(shown)

    def test_the_form_opens_only_for_those_movements(self):
        for cmd, args in (
            ("frappe.client.get", lambda movement: {"doctype": "Movement", "name": movement}),
            ("frappe.desk.form.load.getdoc", lambda movement: {"doctype": "Movement", "name": movement}),
        ):

            def shown(user, cmd=cmd, args=args):
                return {m for m in self.all_mrs if self._call_mrs(user, cmd, **args(m))[0] is None}

            with self.subTest(cmd=cmd):
                self._assert_every_persona_mrs(shown)
                error, text = self._call_mrs(self.outsider.user, cmd, **args(self.mv_a))
                self.assertEqual(error, "PermissionError", text)

    def test_every_read_type_permission_follows_the_rule(self):
        for ptype in READ_PTYPES_MRS:

            def shown(user, ptype=ptype):
                with self.set_user(user):
                    return {m for m in self.all_mrs if frappe.has_permission("Movement", ptype, doc=m)}

            for label, user, expected in self.expected_mrs:
                with self.set_user(user):
                    by_role = frappe.has_permission("Movement", ptype)
                with self.subTest(ptype=ptype, persona=label):
                    # A role without this right on the DocType (a member cannot print) stays without it.
                    self.assertEqual(shown(user) & self.all_mrs, expected if by_role else set())
        with self.set_user(self.joined.user):
            self.assertTrue(frappe.has_permission("Movement", "read"), "fixture: members hold the read right")

    def test_a_movement_that_is_not_stored_yet_is_read_by_whoever_may_create_it(self):
        draft = frappe.get_doc(
            {
                "doctype": "Movement",
                "movement_name": f"Mrs draft {self.suffix_mrs}",
                "status": "Active",
                "chapter": self.chapter_a_mrs.name,
            }
        )
        self.assertFalse(frappe.db.exists("Movement", draft.movement_name), "fixture: not stored")
        for user, reads in (
            (self.seat_a.user, True),
            (self.staff, True),
            (self.seat_b.user, False),
            (self.joined.user, False),
            (self.outsider.user, False),
        ):
            with self.set_user(user):
                self.assertEqual(bool(frappe.has_permission("Movement", "read", doc=draft)), reads, user)
                # A name that is stored nowhere is no way around it either.
                draft.name = draft.movement_name
                self.assertEqual(bool(frappe.has_permission("Movement", "read", doc=draft)), reads, user)
                draft.name = None

    def test_a_document_method_runs_only_for_a_movement_the_user_may_read(self):
        def run(user, movement):
            return self._call_mrs(
                user, "frappe.handler.run_doc_method", method="suggest_potential_members", dt="Movement", dn=movement
            )

        # A seat holder clears the method's own tier; an ordinary member is stopped there on any movement.
        self.assertIsNone(run(self.seat_a.user, self.mv_a)[0], "the board it falls under")
        self.assertIsNone(run(self.seat_b.user, self.mv_b)[0], "fixture: this seat does run it on its own movement")
        self.assertEqual(run(self.seat_b.user, self.mv_a)[0], "PermissionError", "another chapter's movement")

    # ------------------------------------------------------------------ member and tag rows on their own

    def test_member_and_tag_rows_are_listed_only_for_those_movements(self):
        for doctype in ("Movement Member", "Movement Tag"):

            def shown(user, doctype=doctype):
                rows = self._ok_mrs(
                    self._call_mrs(
                        user,
                        "frappe.client.get_list",
                        doctype=doctype,
                        parent="Movement",
                        fields=["parent", "name"],
                        limit_page_length=0,
                    )
                )
                return {row["parent"] for row in rows}

            with self.subTest(doctype=doctype):
                self._assert_every_persona_mrs(shown)

    def test_member_rows_in_the_report_view_follow_the_rule(self):
        def shown(user):
            data = self._ok_mrs(
                self._call_mrs(
                    user,
                    "frappe.desk.reportview.get",
                    doctype="Movement Member",
                    parent_doctype="Movement",
                    fields=["`tabMovement Member`.`parent`", "`tabMovement Member`.`volunteer`"],
                    page_length=5000,
                )
            )
            return {row[0] for row in (data or {}).get("values", [])}

        self._assert_every_persona_mrs(shown)

    def test_a_single_value_of_a_member_row_follows_the_rule(self):
        def shown(user):
            found = set()
            for movement in self.all_mrs:
                error, value = self._call_mrs(
                    user,
                    "frappe.client.get_value",
                    doctype="Movement Member",
                    parent="Movement",
                    filters={"parent": movement},
                    fieldname="volunteer",
                )
                if not error and value:
                    found.add(movement)
            return found

        self._assert_every_persona_mrs(shown)

    def test_a_member_or_tag_row_opens_only_with_its_movement(self):
        for doctype in ("Movement Member", "Movement Tag"):

            def shown(user, doctype=doctype):
                return {
                    movement
                    for movement in self.all_mrs
                    if self._call_mrs(
                        user,
                        "frappe.client.get",
                        doctype=doctype,
                        name=self._row_mrs(doctype, movement),
                        parent="Movement",
                    )[0]
                    is None
                }

            with self.subTest(doctype=doctype):
                self._assert_every_persona_mrs(shown)

    # ------------------------------------------------------------------ only a live, own, active row counts

    def test_leaving_a_movement_ends_the_reading_and_joining_starts_it(self):
        def reads(user, movement):
            with self.set_user(user):
                listed = movement in frappe.get_list("Movement", pluck="name", limit_page_length=0)
                opened = bool(frappe.has_permission("Movement", "read", doc=movement))
            self.assertEqual(listed, opened, "the list and the form agree")
            return opened

        self.assertTrue(reads(self.joined.user, self.mv_a))
        self.assertFalse(reads(self.outsider.user, self.mv_a))
        doc = frappe.get_doc("Movement", self.mv_a)
        for row in doc.members:
            if row.volunteer == self.joined.volunteer:
                row.status = "Inactive"
        doc.append("members", {"volunteer": self.outsider.volunteer, "status": "Active", "join_date": today()})
        doc.save()
        self.assertFalse(reads(self.joined.user, self.mv_a), "an Inactive row gives nothing")
        self.assertTrue(reads(self.outsider.user, self.mv_a), "an Active row gives the reading")

    def test_an_ended_seat_no_longer_reads_the_movement(self):
        """Probe shortcut: the seat is ended with a direct write on its Chapter Board Member row."""
        with self.set_user(self.seat_b.user):
            self.assertTrue(frappe.has_permission("Movement", "read", doc=self.mv_b))
        row = frappe.db.get_value(
            "Chapter Board Member", {"parent": self.chapter_b_mrs.name, "volunteer": self.seat_b.volunteer}, "name"
        )
        frappe.db.set_value("Chapter Board Member", row, "to_date", frappe.utils.add_days(today(), -1))
        with self.set_user(self.seat_b.user):
            self.assertFalse(frappe.has_permission("Movement", "read", doc=self.mv_b))
            self.assertNotIn(self.mv_b, frappe.get_list("Movement", pluck="name", limit_page_length=0))

    def test_a_movement_without_a_scope_is_read_by_its_members_and_staff_only(self):
        """Probe shortcut: a movement from before the chapter link is made with a direct write."""
        legacy = self._movement_mrs("legacy", national=True, rows=[(self.outsider.volunteer, "Active")])
        frappe.db.set_value("Movement", legacy, "is_national", 0)

        def reads(user):
            with self.set_user(user):
                listed = legacy in frappe.get_list("Movement", pluck="name", limit_page_length=0)
                self.assertEqual(listed, bool(frappe.has_permission("Movement", "read", doc=legacy)), user)
            return listed

        self.assertTrue(reads(self.outsider.user))
        self.assertTrue(reads(self.staff))
        for user in (self.seat_nat.user, self.seat_a.user, self.joined.user):
            self.assertFalse(reads(user), user)

    # ------------------------------------------------------------------ what leans on reading keeps working

    def test_portal_documents_still_follow_the_active_member_row(self):
        from verenigingen.services.document.document_portal_service import get_document_portal_service

        service = get_document_portal_service()
        for person, expected in ((self.joined, {self.mv_a}), (self.lapsed, set()), (self.outsider, set())):
            with self.subTest(user=person.user):
                scope = service.viewing_scope(person.user)["Movement"] & self.all_mrs
                self.assertEqual(scope, expected)
                self.assertEqual(service.can_upload_to(person.user, "Movement", self.mv_a), self.mv_a in expected)
                # The portal rule and the reading rule name the same movements for an ordinary member.
                with self.set_user(person.user):
                    listed = set(frappe.get_list("Movement", pluck="name", limit_page_length=0)) & self.all_mrs
                self.assertEqual(listed, expected)

    def test_an_activity_of_a_non_reader_keeps_its_movement_link_and_the_board_still_saves_the_movement(self):
        """Only administrators hold a save right on Volunteer Activity, so the activity is saved as one."""
        activity = frappe.get_doc(
            {
                "doctype": "Volunteer Activity",
                "volunteer": self.outsider.volunteer,
                "activity_type": "Project",
                "role": "Helper",
                "status": "Active",
                "start_date": today(),
                "movement": self.mv_a,
            }
        )
        activity.insert()
        self.track_doc("Volunteer Activity", activity.name)
        with self.set_user(self.outsider.user):
            self.assertFalse(frappe.has_permission("Movement", "read", doc=self.mv_a), "fixture: not a reader")
        doc = frappe.get_doc("Volunteer Activity", activity.name)
        doc.role = "Helper again"
        doc.save()
        self.assertEqual(frappe.db.get_value("Volunteer Activity", activity.name, "movement"), self.mv_a)
        # Saving the movement itself (its summaries read activities) still works for whoever may change it.
        with self.set_user(self.seat_a.user):
            movement = frappe.get_doc("Movement", self.mv_a)
            movement.goals = "more"
            movement.save()
