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

from verenigingen.services.document import document_portal_service
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestOrganizationDocumentViewRule(EnhancedTestCase):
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

    def tearDown(self):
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
