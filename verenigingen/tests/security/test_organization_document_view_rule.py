# -*- coding: utf-8 -*-
"""Who may READ an Organization Document: one viewing rule on the portal, in lists, on a single read and on
the file download.

``DocumentPortalService.can_view_organization_documents`` is the rule (a member of the organization, a
published or national chapter for members, a team or movement seat; administrators and staff see all). The
Organization Document ``has_permission`` hook and ``permission_query_conditions`` apply it, so the desk, the
REST API and the file download (which follows the attached document) agree with the portal page.

PROBE SHORTCUTS: ``Member.user`` is set with ``frappe.db.set_value``; seats are real child rows; the documents
are inserted as Administrator with a private File row, which Frappe attaches to the new document.
"""

import frappe
from frappe.core.doctype.file.utils import find_file_by_url
from frappe.desk.form.load import getdoc
from frappe.desk.reportview import get as reportview_get

from verenigingen.services.document import document_portal_service
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


def _own_file_vw(test, email):
    """A private File row uploaded by ``email`` and attached to nothing; returns its url."""
    with test.as_user(email):
        file_doc = frappe.get_doc(
            {
                "doctype": "File",
                "file_name": f"vw-own-{frappe.generate_hash(length=8)}.txt",
                "content": f"own upload {frappe.generate_hash(length=12)}".encode(),
                "is_private": 1,
            }
        )
        file_doc.insert()
    test.extra_urls.append(file_doc.file_url)
    return file_doc.file_url


class ViewRuleFixture(EnhancedTestCase):
    """Personas, organizations and documents shared by the viewing-rule tests (collects no tests)."""

    def setUp(self):
        super().setUp()
        document_portal_service._document_portal_service = None
        self.service = document_portal_service.DocumentPortalService()
        run = frappe.generate_hash(length=6)
        self.movement_in = self._movement_vw(f"TEST-VW-IN-{run}")
        self.movement_out = self._movement_vw(f"TEST-VW-OUT-{run}")
        self.chapter_a = self.create_test_chapter(chapter_name=f"TEST VW-A {run}")
        self.chapter_b = self.create_test_chapter(chapter_name=f"TEST VW-B {run}")
        self.team_a = self.create_test_team(team_name=f"VWTeamA{run}")
        self.team_b = self.create_test_team(team_name=f"VWTeamB{run}")

        self.inside = self._persona_vw(f"vw-in-{run}", ["Verenigingen Member"])
        self._seat_vw(self.movement_in, self.inside)
        self.outside = self._persona_vw(f"vw-out-{run}", ["Verenigingen Member"])
        self.lead = self._persona_vw(f"vw-lead-{run}", ["Verenigingen Member", "Team Lead"])
        self.create_test_team_member(self.team_a.name, self.lead["volunteer"])
        self.staff = self._persona_vw(f"vw-staff-{run}", ["Verenigingen Member", "Verenigingen Staff"])
        board = self.create_test_board_member(self.chapter_a.name, role_name=f"VW seat {run}")
        frappe.get_doc("User", board.user).add_roles("Verenigingen Member", "Verenigingen Chapter Board Member")
        self.board = {"email": board.user}
        self.admin_user = self._persona_vw(f"vw-adm-{run}", ["System Manager"])

        self.docs = {
            "movement_in": self._document_vw("Movement", self.movement_in.name),
            "movement_out": self._document_vw("Movement", self.movement_out.name),
            "chapter_a": self._document_vw("Chapter", self.chapter_a.name),
            "chapter_b": self._document_vw("Chapter", self.chapter_b.name),
            "team_a": self._document_vw("Team", self.team_a.name),
            "team_b": self._document_vw("Team", self.team_b.name),
        }
        self.extra_urls = []
        # A document whose organization field is empty (a legacy or hand-edited row).
        orphan = self._document_vw("Chapter", self.chapter_a.name)
        frappe.db.set_value("Organization Document", orphan["name"], "chapter", None)
        orphan["org_name"] = None
        self.docs["no_org"] = orphan

    def tearDown(self):
        for url in self.extra_urls:
            for name in frappe.get_all("File", filters={"file_url": url}, pluck="name"):
                frappe.delete_doc("File", name, force=True, ignore_permissions=True)
        for doc in self.docs.values():
            for name in frappe.get_all("File", filters={"file_url": doc["url"]}, pluck="name"):
                frappe.delete_doc("File", name, force=True, ignore_permissions=True)
            frappe.delete_doc("Organization Document", doc["name"], force=True, ignore_permissions=True)
        super().tearDown()

    def _persona_vw(self, prefix, roles):
        email = f"{prefix}@example.com"
        self.create_test_user(email, roles=roles)
        member = self.create_test_member(chapter=False, email=email, first_name="Vw", last_name="Persona")
        frappe.db.set_value("Member", member.name, "user", email)
        volunteer = self.create_test_volunteer(member=member.name)
        return {"email": email, "volunteer": volunteer.name}

    def _movement_vw(self, name):
        movement = frappe.get_doc({"doctype": "Movement", "movement_name": name, "status": "Active"})
        movement.insert()
        self.track_doc("Movement", movement.name)
        return movement

    def _seat_vw(self, movement, persona):
        movement.append("members", {"volunteer": persona["volunteer"], "status": "Active"})
        movement.save()

    def _document_vw(self, org_type, org_name):
        file_doc = frappe.get_doc(
            {
                "doctype": "File",
                "file_name": f"vw-{frappe.generate_hash(length=8)}.txt",
                "content": f"view rule {frappe.generate_hash(length=12)}".encode(),
                "is_private": 1,
            }
        )
        file_doc.insert()
        doc = frappe.get_doc(
            {
                "doctype": "Organization Document",
                "organization_type": org_type,
                org_type.lower(): org_name,
                "document_name": f"View {org_type} {frappe.generate_hash(length=5)}",
                "document_type": "Policy",
                "document_file": file_doc.file_url,
            }
        )
        doc.insert()
        return {"name": doc.name, "url": file_doc.file_url, "org_type": org_type, "org_name": org_name}

    def _listed(self, email):
        with self.as_user(email):
            rows = frappe.get_list("Organization Document", fields=["name"], limit_page_length=0)
        mine = {d["name"]: key for key, d in self.docs.items()}
        return {mine[r.name] for r in rows if r.name in mine}

    def _readable(self, email):
        return {
            key
            for key, d in self.docs.items()
            if frappe.has_permission("Organization Document", "read", doc=d["name"], user=email)
        }

    def _portal_view(self, email):
        return {
            key
            for key, d in self.docs.items()
            if self.service.can_view_organization_documents(email, d["org_type"], d["org_name"])
        }

    def _downloadable(self, email):
        with self.as_user(email):
            return {key for key, d in self.docs.items() if find_file_by_url(d["url"])}


class TestOrganizationDocumentViewRule(ViewRuleFixture):
    # -- a member outside the organization ---------------------------------------------------------

    def test_a_member_outside_the_organization_cannot_list(self):
        listed = self._listed(self.outside["email"])
        for key in ("movement_in", "movement_out", "team_a", "team_b", "chapter_b"):
            self.assertNotIn(key, listed, msg=key)

    def test_a_member_outside_the_organization_cannot_read_one_document(self):
        with self.as_user(self.outside["email"]):
            doc = frappe.get_doc("Organization Document", self.docs["movement_in"]["name"])
            with self.assertRaises(frappe.PermissionError):
                doc.check_permission("read")
            with self.assertRaises(frappe.PermissionError):
                frappe.client.get("Organization Document", self.docs["movement_in"]["name"])

    def test_a_member_outside_the_organization_cannot_download_the_file(self):
        downloadable = self._downloadable(self.outside["email"])
        self.assertNotIn("movement_in", downloadable)
        self.assertNotIn("team_a", downloadable)

    # -- controls: the member inside, board, lead, staff, administrators --------------------------------

    def test_a_member_inside_reads_their_own_movement_only(self):
        email = self.inside["email"]
        self.assertIn("movement_in", self._listed(email))
        self.assertNotIn("movement_out", self._listed(email))
        self.assertIn("movement_in", self._readable(email))
        self.assertNotIn("movement_out", self._readable(email))
        self.assertIn("movement_in", self._downloadable(email))
        self.assertNotIn("movement_out", self._downloadable(email))
        with self.as_user(email):
            frappe.client.get("Organization Document", self.docs["movement_in"]["name"])

    def test_board_member_and_team_lead_read_their_own_organization(self):
        self.assertIn("chapter_a", self._listed(self.board["email"]))
        self.assertNotIn("chapter_b", self._listed(self.board["email"]))
        self.assertNotIn("team_b", self._listed(self.board["email"]))
        self.assertIn("team_a", self._listed(self.lead["email"]))
        self.assertNotIn("team_b", self._listed(self.lead["email"]))
        self.assertIn("team_a", self._downloadable(self.lead["email"]))
        self.assertNotIn("team_b", self._downloadable(self.lead["email"]))

    def test_staff_and_administrators_read_everything(self):
        everything = set(self.docs)
        for email in (self.staff["email"], self.admin_user["email"]):
            with self.subTest(user=email):
                self.assertEqual(self._listed(email), everything)
                self.assertEqual(self._readable(email), everything)
        self.assertEqual(self._listed("Administrator"), everything)

    # -- one rule -----------------------------------------------------------------------------------------

    def test_list_single_read_and_portal_give_the_same_answer_for_everyone(self):
        for label, email in (
            ("inside", self.inside["email"]),
            ("outside", self.outside["email"]),
            ("lead", self.lead["email"]),
            ("board", self.board["email"]),
            ("staff", self.staff["email"]),
            ("admin", self.admin_user["email"]),
        ):
            with self.subTest(persona=label):
                portal = self._portal_view(email)
                self.assertEqual(self._readable(email), portal)
                self.assertEqual(self._listed(email), portal)

    def test_the_hook_only_narrows_read_and_leaves_write_to_the_doctype_rules(self):
        with self.as_user(self.board["email"]):
            self.assertTrue(
                frappe.has_permission("Organization Document", "write", doc=self.docs["chapter_a"]["name"])
            )
        with self.as_user(self.inside["email"]):
            self.assertFalse(
                frappe.has_permission("Organization Document", "write", doc=self.docs["movement_in"]["name"])
            )


class TestViewRuleAgreesEverywhere(ViewRuleFixture):
    """For every persona and every document: list = single read = portal; and whoever may upload to an
    organization may also view its documents. Personas cover the seat/membership edge cases."""

    def setUp(self):
        super().setUp()
        run = frappe.generate_hash(length=6)
        self.personas = {}

        def add(label, roles, expected):
            self.personas[label] = (self._persona_vw(f"vw-{label}-{run}", roles)["email"], expected)

        member = ["Verenigingen Member"]
        board_roles = member + ["Verenigingen Chapter Board Member"]

        seat = self._persona_vw(f"vw-seat-{run}", board_roles)
        self._seat_on_chapter_vw(self.chapter_a, seat, active=True, run=run)
        self.personas["seat holder, not a chapter member"] = (seat["email"], {"chapter_a"})

        ended = self._persona_vw(f"vw-ended-{run}", board_roles)
        self._seat_on_chapter_vw(self.chapter_a, ended, active=False, run=run)
        self.personas["ended seat"] = (ended["email"], set())

        leader = self._persona_vw(f"vw-leader-{run}", member + ["Team Lead"])
        frappe.db.set_value("Team", self.team_a.name, "team_lead", leader["email"])
        self.personas["leader named only on Team.team_lead"] = (leader["email"], set())

        teamer = self._persona_vw(f"vw-teamer-{run}", member)
        self.create_test_team_member(self.team_a.name, teamer["volunteer"])
        self.personas["active team member"] = (teamer["email"], {"team_a"})

        inactive = self._persona_vw(f"vw-inactive-{run}", member)
        self._seat_vw(self.movement_in, inactive)
        frappe.db.set_value(
            "Movement Member",
            {"parent": self.movement_in.name, "volunteer": inactive["volunteer"]},
            "status",
            "Inactive",
        )
        self.personas["inactive movement membership"] = (inactive["email"], set())

        in_chapter = self._persona_vw(f"vw-chm-{run}", member)
        self._chapter_member_vw(self.chapter_b, in_chapter, "Active")
        self.personas["active chapter member"] = (in_chapter["email"], {"chapter_b"})

        out_chapter = self._persona_vw(f"vw-chmi-{run}", member)
        self._chapter_member_vw(self.chapter_b, out_chapter, "Inactive")
        self.personas["inactive chapter membership"] = (out_chapter["email"], set())

        every = set(self.docs)
        staff_member = self._persona_vw(f"vw-sm-{run}", member + ["Verenigingen Staff"])
        self.personas["staff with the Member role"] = (staff_member["email"], every)
        staff_only = self._persona_vw(f"vw-so-{run}", ["Verenigingen Staff"])
        self.personas["staff without the Member role"] = (staff_only["email"], every)
        self.personas["System Manager"] = (self.admin_user["email"], every)

    def _seat_on_chapter_vw(self, chapter, persona, active, run):
        role = f"VW seat {run}"
        self._get_or_create_board_role(role, "Basic")
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        chapter_doc.append(
            "board_members",
            {
                "volunteer": persona["volunteer"],
                "chapter_role": role,
                "from_date": frappe.utils.today(),
                "is_active": 1 if active else 0,
            },
        )
        chapter_doc.save()
        member = frappe.db.get_value("Volunteer", persona["volunteer"], "member")
        frappe.db.delete("Chapter Member", {"parent": chapter.name, "member": member})

    def _chapter_member_vw(self, chapter, persona, status):
        member = frappe.db.get_value("Volunteer", persona["volunteer"], "member")
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        chapter_doc.append(
            "members",
            {"member": member, "status": status, "enabled": 1, "chapter_join_date": frappe.utils.today()},
        )
        chapter_doc.save()

    def _list_or_nothing(self, email):
        try:
            return self._listed(email)
        except frappe.PermissionError:
            return set()  # no read permission on the doctype at all

    def test_list_single_read_and_portal_agree_for_every_persona_and_document(self):
        for label, (email, expected) in self.personas.items():
            with self.subTest(persona=label):
                listed = self._list_or_nothing(email)
                readable = self._readable(email)
                portal = self._portal_view(email)
                self.assertEqual(listed, expected, msg="list")
                self.assertEqual(readable, expected, msg="single read")
                self.assertEqual(portal, expected, msg="portal")

    def test_whoever_may_upload_to_an_organization_may_view_its_documents(self):
        organizations = {
            "chapter_a": ("Chapter", self.chapter_a.name),
            "chapter_b": ("Chapter", self.chapter_b.name),
            "team_a": ("Team", self.team_a.name),
            "movement_in": ("Movement", self.movement_in.name),
        }
        for label, (email, _expected) in self.personas.items():
            readable = self._readable(email)
            for key, (org_type, org_name) in organizations.items():
                if self.service.can_upload_to(email, org_type, org_name):
                    self.assertIn(key, readable, msg=f"{label} may upload to {key} but cannot read it")

    def test_a_document_without_an_organization_is_read_only_by_administrators_and_staff(self):
        orphan = self.docs["no_org"]["name"]
        for label, (email, _expected) in self.personas.items():
            with self.subTest(persona=label):
                sees_all = label.startswith("staff") or label == "System Manager"
                self.assertEqual(
                    frappe.has_permission("Organization Document", "read", doc=orphan, user=email), sees_all
                )
                self.assertEqual("no_org" in self._list_or_nothing(email), sees_all)

    def test_a_staff_user_without_the_member_role_reads_everything_on_the_desk(self):
        """list = single read = File list = download = portal = every document."""
        email, expected = self.personas["staff without the Member role"]
        self.assertEqual(expected, set(self.docs))
        self.assertEqual(self._list_or_nothing(email), expected, msg="list")
        self.assertEqual(self._readable(email), expected, msg="single read")
        self.assertEqual(self._portal_view(email), expected, msg="portal")
        self.assertEqual(self._downloadable(email), expected, msg="download")
        with self.as_user(email):
            urls = set(frappe.get_list("File", fields=["file_url"], limit_page_length=0, pluck="file_url"))
        for key, doc in self.docs.items():
            self.assertIn(doc["url"], urls, msg=f"File list: {key}")

    def test_staff_may_read_but_not_write_create_or_delete(self):
        email = self.personas["staff without the Member role"][0]
        doc = self.docs["team_a"]["name"]
        for ptype in ("write", "create", "delete"):
            self.assertFalse(
                frappe.has_permission("Organization Document", ptype, doc=doc, user=email), msg=ptype
            )

    def test_staff_has_read_only_and_the_desk_list_and_form_open_with_it(self):
        """The Staff DocPerm is read alone: no report, print, export or email; list and form still open."""
        email = self.personas["staff without the Member role"][0]
        doc = self.docs["team_a"]["name"]
        for ptype in ("print", "email", "export", "report", "share"):
            self.assertFalse(
                frappe.has_permission("Organization Document", ptype, doc=doc, user=email), msg=ptype
            )
        with self.as_user(email):
            frappe.form_dict.update({"doctype": "Organization Document", "name": doc})
            getdoc("Organization Document", doc)
            self.assertEqual(frappe.response.docs[0].name, doc)
            frappe.form_dict.clear()
            frappe.form_dict.update(
                {
                    "doctype": "Organization Document",
                    "fields": '["`tabOrganization Document`.`name`"]',
                    "limit_page_length": 0,
                }
            )
            result = reportview_get()
            frappe.form_dict.clear()
        opened = {row[result["keys"].index("name")] for row in result["values"]}
        self.assertTrue({d["name"] for d in self.docs.values()} <= opened)

    def test_the_file_list_shows_only_files_of_documents_the_user_may_view(self):
        for label, (email, expected) in self.personas.items():
            with self.subTest(persona=label):
                with self.as_user(email):
                    try:
                        urls = set(frappe.get_list("File", fields=["file_url"], limit_page_length=0, pluck="file_url"))
                    except frappe.PermissionError:
                        urls = set()
                for key, doc in self.docs.items():
                    if key in expected:
                        # Frappe's own File condition scopes a chapter member's list by their chapter
                        # User Permission and hides these rows too; that is not ours to assert.
                        continue
                    self.assertNotIn(doc["url"], urls, msg=f"{label}: file of {key}")

    def test_the_file_list_still_shows_the_files_the_user_may_view(self):
        for label in ("active team member", "seat holder, not a chapter member", "System Manager"):
            email, expected = self.personas[label]
            with self.as_user(email):
                urls = set(frappe.get_list("File", fields=["file_url"], limit_page_length=0, pluck="file_url"))
            for key in expected:
                self.assertIn(self.docs[key]["url"], urls, msg=f"{label}: file of {key}")

    def test_files_attached_to_anything_else_and_own_uploads_stay_listed(self):
        email = self.personas["ended seat"][0]
        own_url = _own_file_vw(self, email)
        with self.as_user(email):
            urls = set(frappe.get_list("File", fields=["file_url"], limit_page_length=0, pluck="file_url"))
        self.assertIn(own_url, urls)
        self.assertNotIn(self.docs["chapter_a"]["url"], urls)
