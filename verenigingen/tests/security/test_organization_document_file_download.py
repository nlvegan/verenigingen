# -*- coding: utf-8 -*-
"""Who may download, read and list the File rows of an uploaded Organization Document.

A portal upload leaves two File rows for one url: one attached to the Organization Document and one attached
to the organization itself (Chapter, Team or Movement). Frappe serves a private file when ANY row with that url
is readable, and a single read of a File follows what the row is attached to. The viewing rule of the document
therefore has to decide for both rows, on every path: the download, ``frappe.client.get`` of the row, and the
File list.

PROBE SHORTCUTS: personas and seats are the ones of ``ViewRuleFixture`` (``Member.user`` through
``frappe.db.set_value``; chapter ``published`` set the same way); an ended Team Member seat is written through
the Team form's child table; the uploads go through the real whitelisted endpoint.
"""

import base64
from unittest.mock import patch

import frappe
from frappe.core.doctype.file.utils import find_file_by_url
from frappe.utils.response import download_private_file
from werkzeug.exceptions import Forbidden
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.api import document_portal
from verenigingen.tests.security.test_organization_document_view_rule import ViewRuleFixture
from verenigingen.verenigingen.doctype.organization_document.organization_document import (
    has_file_permission,
)


class TestOrganizationDocumentFileDownload(ViewRuleFixture):
    def setUp(self):
        super().setUp()
        run = frappe.generate_hash(length=6)
        self.upload_urls = []
        frappe.db.set_value("Chapter", self.chapter_a.name, "published", 0)
        frappe.db.set_value("Chapter", self.chapter_b.name, "published", 0)
        self.other_lead = self._persona_vw(f"fd-lead-{run}", ["Verenigingen Member", "Team Lead"])
        self.create_test_team_member(self.team_b.name, self.other_lead["volunteer"])
        self.mate = self._persona_vw(f"fd-mate-{run}", ["Verenigingen Member"])
        self.create_test_team_member(self.team_a.name, self.mate["volunteer"])
        self.former = self._persona_vw(f"fd-former-{run}", ["Verenigingen Member"])
        self.create_test_team_member(self.team_a.name, self.former["volunteer"])
        self._end_team_seat_fd(self.team_a.name, self.former["volunteer"])
        self.movement_mate = self._persona_vw(f"fd-mov-{run}", ["Verenigingen Member"])
        self._seat_vw(self.movement_out, self.movement_mate)
        board_b = self.create_test_board_member(self.chapter_b.name, role_name=f"FD seat {run}")
        frappe.get_doc("User", board_b.user).add_roles("Verenigingen Member", "Verenigingen Chapter Board Member")
        self.board_other_chapter = {"email": board_b.user}
        self.personas = {
            "plain member": self.outside["email"],
            "former team member": self.former["email"],
            "team lead of another team": self.other_lead["email"],
            "board member of another chapter": self.board_other_chapter["email"],
            "movement member of another movement": self.movement_mate["email"],
            "guest": "Guest",
            "team lead": self.lead["email"],
            "team member": self.mate["email"],
            "board member": self.board["email"],
            "movement member": self.inside["email"],
            "staff": self.staff["email"],
            "administrator": self.admin_user["email"],
        }

    def tearDown(self):
        for url in self.upload_urls:
            for name in frappe.get_all("File", filters={"file_url": url}, pluck="name"):
                frappe.delete_doc("File", name, force=True, ignore_permissions=True)
            for name in frappe.get_all("Organization Document", filters={"document_file": url}, pluck="name"):
                frappe.delete_doc("Organization Document", name, force=True, ignore_permissions=True)
        super().tearDown()

    def _end_team_seat_fd(self, team_name, volunteer):
        team = frappe.get_doc("Team", team_name)
        for row in team.team_members:
            if row.volunteer == volunteer:
                row.status = "Inactive"
        team.save()

    def _portal_upload_fd(self, uploader_email, org_type, org_name):
        title = f"FD {frappe.generate_hash(length=6)}"
        with self.as_user(uploader_email):
            result = document_portal.upload_document(
                organization_type=org_type,
                organization_name=org_name,
                document_name=title,
                document_type="Policy",
                file_name=f"{frappe.generate_hash(length=8)}.txt",
                file_content=base64.b64encode(f"file download {title}".encode()).decode(),
                content_type="text/plain",
            )
        payload = result.get("data") if isinstance(result.get("data"), dict) else result
        self.assertTrue(payload.get("success"), msg=payload)
        self.upload_urls.append(payload["file_url"])
        return payload["file_url"]

    def _downloads_fd(self, email, url):
        """The framework's real download path (a Guest is refused before the lookup)."""
        request = Request(EnvironBuilder(path=url).get_environ())
        with self.as_user(email):
            frappe.local.request = request  # Mock justified: Infrastructure - send_private_file reads the HTTP request
            try:
                download_private_file(url)
            except Forbidden:
                return False
            finally:
                frappe.local.request = None  # Mock justified: Infrastructure - restore the request
            return True

    def _finds_fd(self, email, url):
        with self.as_user(email):
            return bool(find_file_by_url(url))

    def _reads_every_row_fd(self, email, url):
        """frappe.client.get of every File row with this url: {attached_to_doctype: allowed}."""
        outcome = {}
        for row in frappe.get_all("File", filters={"file_url": url}, fields=["name", "attached_to_doctype"]):
            with self.as_user(email):
                try:
                    frappe.client.get("File", row.name)
                    outcome[row.attached_to_doctype] = True
                except frappe.PermissionError:
                    outcome[row.attached_to_doctype] = False
        return outcome

    def _lists_fd(self, email, url):
        with self.as_user(email):
            try:
                rows = frappe.get_list(
                    "File", filters={"file_url": url}, fields=["attached_to_doctype"], limit_page_length=0
                )
            except frappe.PermissionError:  # a Guest has no File list at all
                rows = []
        return sorted(r.attached_to_doctype or "" for r in rows)

    def _may_read_fd(self, email, url, uploader):
        """The rule, derived from the document rather than hard-coded: the uploader, or whoever the viewing
        rule admits for the document that uses the url."""
        if email == uploader:
            return True
        if email == "Guest":
            return False
        doc = frappe.get_all(
            "Organization Document",
            filters={"document_file": url},
            fields=["organization_type", "chapter", "team", "movement"],
        )[0]
        name = doc[doc.organization_type.lower()]
        return self.service.can_view_organization_documents(email, doc.organization_type, name)

    def _assert_everyone_agrees_fd(self, url, uploader, denied, allowed):
        for persona, email in self.personas.items():
            with self.subTest(persona=persona):
                expected = self._may_read_fd(email, url, uploader)
                if persona in denied:
                    self.assertFalse(expected, msg=f"fixture: {persona} should be outside the rule")
                if persona in allowed:
                    self.assertTrue(expected, msg=f"fixture: {persona} should be inside the rule")
                self.assertEqual(self._downloads_fd(email, url), expected, msg="download_private_file")
                self.assertEqual(self._finds_fd(email, url), expected, msg="find_file_by_url")
                rows = self._reads_every_row_fd(email, url)
                if expected:
                    # The organization's own check may still refuse the organization row (a staff member who is
                    # not on the team); the document's row is the one the viewing rule has to open.
                    self.assertTrue(rows["Organization Document"], msg=f"frappe.client.get {rows}")
                else:
                    self.assertEqual(set(rows.values()), {False}, msg=f"frappe.client.get {rows}")
                listed = self._lists_fd(email, url)
                if expected:
                    # Frappe's own list condition may narrow the organization row further; the document's
                    # own row is the one the rule has to keep.
                    self.assertIn("Organization Document", listed, msg="File list")
                else:
                    self.assertEqual(listed, [], msg="File list")

    # -- the uploads ---------------------------------------------------------------------------------
    # One test for the three organization kinds: the fixture is the expensive part of a run.

    def test_an_upload_is_downloaded_read_and_listed_by_its_organization_only(self):
        outsiders = {
            "plain member",
            "former team member",
            "team lead of another team",
            "board member of another chapter",
            "movement member of another movement",
            "guest",
        }
        cases = (
            ("Team", self.team_a.name, self.lead["email"], {"team lead", "team member", "staff", "administrator"}),
            ("Chapter", self.chapter_a.name, self.board["email"], {"board member", "staff", "administrator"}),
            ("Movement", self.movement_in.name, self.inside["email"], {"movement member", "staff", "administrator"}),
        )
        table = {persona: {} for persona in self.personas}
        for org_type, org_name, uploader, allowed in cases:
            with self.subTest(organization=org_type):
                url = self._portal_upload_fd(uploader, org_type, org_name)
                self._organization_row_type = org_type
                self._assert_everyone_agrees_fd(url, uploader, denied=outsiders, allowed=allowed)
                for persona, email in self.personas.items():
                    sees = self._may_read_fd(email, url, uploader=None)
                    uploads = email != "Guest" and self.service.can_upload_to(email, org_type, org_name)
                    table[persona][org_type] = ("sees+downloads" if sees else "-") + (", uploads" if uploads else "")
        print("PERSONA TABLE (organization: team / chapter / movement of the fixture)")
        for persona, cells in table.items():
            print(f"| {persona} | " + " | ".join(cells.get(t, "?") for t in ("Team", "Chapter", "Movement")) + " |")

    # -- controls ------------------------------------------------------------------------------------

    def _control_published_chapter_fd(self):
        frappe.db.set_value("Chapter", self.chapter_a.name, "published", 1)
        url = self._portal_upload_fd(self.board["email"], "Chapter", self.chapter_a.name)
        for email in (self.outside["email"], self.former["email"]):
            self.assertTrue(self._downloads_fd(email, url))
            self.assertEqual(set(self._reads_every_row_fd(email, url).values()), {True})
        self.assertFalse(self._downloads_fd("Guest", url))
        frappe.db.set_value("Chapter", self.chapter_a.name, "published", 0)

    def _control_ordinary_attachment_fd(self):
        """A File attached to the team whose url belongs to no Organization Document: the team reads it,
        outsiders do not (it follows the Team), and nothing here changes that."""
        file_doc = frappe.get_doc(
            {
                "doctype": "File",
                "file_name": f"fd-plain-{frappe.generate_hash(length=8)}.txt",
                "content": f"plain attachment {frappe.generate_hash(length=10)}".encode(),
                "is_private": 1,
                "attached_to_doctype": "Team",
                "attached_to_name": self.team_a.name,
            }
        )
        file_doc.insert()
        self.upload_urls.append(file_doc.file_url)
        team_may = frappe.has_permission("Team", "read", doc=self.team_a.name, user=self.mate["email"])
        for persona in ("team member", "team lead", "former team member", "plain member"):
            email = self.personas[persona]
            team_reads = frappe.has_permission("Team", "read", doc=self.team_a.name, user=email)
            with self.subTest(persona=persona):
                self.assertEqual(self._finds_fd(email, file_doc.file_url), team_reads)
                if team_reads:
                    self.assertEqual(self._lists_fd(email, file_doc.file_url), ["Team"])
        self.assertTrue(team_may, "fixture: a team member reads their team")

    def _control_unattached_and_public_fd(self):
        own_url = frappe.get_doc(
            {
                "doctype": "File",
                "file_name": f"fd-own-{frappe.generate_hash(length=8)}.txt",
                "content": f"own {frappe.generate_hash(length=10)}".encode(),
                "is_private": 1,
            }
        )
        with self.as_user(self.outside["email"]):
            own_url.insert()
        public = frappe.get_doc(
            {
                "doctype": "File",
                "file_name": f"fd-public-{frappe.generate_hash(length=8)}.txt",
                "content": f"public {frappe.generate_hash(length=10)}".encode(),
                "is_private": 0,
            }
        )
        public.insert()
        self.upload_urls.extend([own_url.file_url, public.file_url])
        self.assertTrue(self._finds_fd(self.outside["email"], own_url.file_url))
        self.assertFalse(self._finds_fd(self.former["email"], own_url.file_url))
        self.assertTrue(self._finds_fd(self.former["email"], public.file_url))

    def _control_two_documents_fd(self):
        url = self._portal_upload_fd(self.lead["email"], "Team", self.team_a.name)
        twin = frappe.get_doc(
            {
                "doctype": "Organization Document",
                "organization_type": "Team",
                "team": self.team_b.name,
                "document_name": f"Twin {frappe.generate_hash(length=5)}",
                "document_type": "Policy",
                "document_file": url,
            }
        )
        twin.insert()
        self.assertTrue(self._finds_fd(self.other_lead["email"], url))
        self.assertTrue(self._finds_fd(self.mate["email"], url))
        self.assertFalse(self._finds_fd(self.outside["email"], url))

    def _control_failing_lookup_fd(self):
        """FAULT INJECTION at frappe.get_all, only for the lookup of the document that uses the url: the row of
        an organization document is refused, a file no document uses (and the uploader's own) is not."""
        url = self._portal_upload_fd(self.lead["email"], "Team", self.team_a.name)
        row = frappe.get_doc("File", {"file_url": url, "attached_to_doctype": "Team"})
        real_get_all = frappe.get_all

        def failing_lookup(doctype, *args, **kwargs):
            if doctype == "Organization Document":
                raise RuntimeError("lookup failed")
            return real_get_all(doctype, *args, **kwargs)

        with patch.object(frappe, "get_all", side_effect=failing_lookup):
            self.assertFalse(has_file_permission(row, "read", self.mate["email"]))
            self.assertTrue(has_file_permission(row, "read", self.lead["email"]), "the uploader's own row")
            self.assertTrue(has_file_permission(row, "write", self.mate["email"]), "only reading is judged")

    def test_a_lock_error_in_the_lookup_is_passed_on(self):
        """FAULT INJECTION at frappe.get_all: a lock error ends the transaction, so it is not a "no"."""
        url = self._portal_upload_fd(self.lead["email"], "Team", self.team_a.name)
        row = frappe.get_doc("File", {"file_url": url, "attached_to_doctype": "Team"})
        real_get_all = frappe.get_all
        for error in (frappe.QueryTimeoutError, frappe.QueryDeadlockError):

            def locked_lookup(doctype, *args, _error=error, **kwargs):
                if doctype == "Organization Document":
                    raise _error("lock")
                return real_get_all(doctype, *args, **kwargs)

            with self.subTest(error.__name__), patch.object(frappe, "get_all", side_effect=locked_lookup):
                with self.assertRaises(error):
                    has_file_permission(row, "read", self.mate["email"])

    def test_the_controls_keep_their_rules(self):
        """Published chapter, ordinary attachment, own and public files, one url used by two documents."""
        for control in (
            self._control_published_chapter_fd,
            self._control_ordinary_attachment_fd,
            self._control_unattached_and_public_fd,
            self._control_two_documents_fd,
            self._control_failing_lookup_fd,
        ):
            with self.subTest(control=control.__name__):
                control()

    # -- the seat statuses behind the rule -------------------------------------------------------------

    def test_an_inactive_team_member_row_is_a_former_member_for_viewing_and_uploading(self):
        run = frappe.generate_hash(length=5)
        persona = self._persona_vw(f"fd-inactive-{run}", ["Verenigingen Member"])
        self.create_test_team_member(self.team_b.name, persona["volunteer"])
        service = self.service
        self.assertTrue(service._is_team_member(persona["volunteer"], self.team_b.name))
        self.assertIn(self.team_b.name, service._get_user_teams(persona["volunteer"]))
        self._end_team_seat_fd(self.team_b.name, persona["volunteer"])
        self.assertFalse(service._is_team_member(persona["volunteer"], self.team_b.name))
        self.assertNotIn(self.team_b.name, service._get_user_teams(persona["volunteer"]))
        self.assertFalse(service.can_upload_to(persona["email"], "Team", self.team_b.name))
        self.assertNotIn(self.team_b.name, service.viewing_scope(persona["email"])["Team"])
