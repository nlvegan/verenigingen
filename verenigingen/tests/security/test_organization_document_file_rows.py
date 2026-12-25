# -*- coding: utf-8 -*-
"""A portal upload leaves two File rows for one url: one attached to the Organization Document and one
attached to the organization itself (Chapter, Team or Movement). Both follow the document's viewing rule in
the File list, for rows written before and after the upload code changed alike.

PROBE SHORTCUTS: personas and seats are the ones of ``ViewRuleFixture`` (``Member.user`` through
``frappe.db.set_value``); the uploads go through the real whitelisted endpoint.
"""

import base64

import frappe

from verenigingen.api import document_portal
from verenigingen.tests.security.test_organization_document_view_rule import ViewRuleFixture


class TestOrganizationDocumentFileRows(ViewRuleFixture):
    def setUp(self):
        super().setUp()
        run = frappe.generate_hash(length=6)
        self.other_lead = self._persona_vw(f"fr-lead-{run}", ["Verenigingen Member", "Team Lead"])
        self.create_test_team_member(self.team_b.name, self.other_lead["volunteer"])
        self.ended = self._persona_vw(
            f"fr-ended-{run}", ["Verenigingen Member", "Verenigingen Chapter Board Member"]
        )
        self._ended_seat_fr(run)
        self.upload_urls = []

    def tearDown(self):
        for url in self.upload_urls:
            for name in frappe.get_all("File", filters={"file_url": url}, pluck="name"):
                frappe.delete_doc("File", name, force=True, ignore_permissions=True)
            for name in frappe.get_all("Organization Document", filters={"document_file": url}, pluck="name"):
                frappe.delete_doc("Organization Document", name, force=True, ignore_permissions=True)
        super().tearDown()

    def _ended_seat_fr(self, run):
        role = f"FR seat {run}"
        self._get_or_create_board_role(role, "Basic")
        chapter = frappe.get_doc("Chapter", self.chapter_a.name)
        chapter.append(
            "board_members",
            {
                "volunteer": self.ended["volunteer"],
                "chapter_role": role,
                "from_date": frappe.utils.today(),
                "is_active": 0,
            },
        )
        chapter.save()

    def _portal_upload_fr(self, uploader_email, org_type, org_name):
        title = f"FR {frappe.generate_hash(length=6)}"
        with self.as_user(uploader_email):
            result = document_portal.upload_document(
                organization_type=org_type,
                organization_name=org_name,
                document_name=title,
                document_type="Policy",
                file_name=f"{frappe.generate_hash(length=8)}.txt",
                file_content=base64.b64encode(f"file rows {title}".encode()).decode(),
                content_type="text/plain",
            )
        payload = result.get("data") if isinstance(result.get("data"), dict) else result
        self.assertTrue(payload.get("success"), msg=payload)
        self.upload_urls.append(payload["file_url"])
        return payload["file_url"]

    def _file_list_fr(self, email, url):
        """(attached_to_doctype of every File row with this url the user finds in the File list)."""
        with self.as_user(email):
            rows = frappe.get_list(
                "File", filters={"file_url": url}, fields=["attached_to_doctype"], limit_page_length=0
            )
        return sorted(r.attached_to_doctype or "" for r in rows)

    def test_the_upload_leaves_a_row_on_the_organization_as_well_as_on_the_document(self):
        """Premise, so the tests below have a second row to hide."""
        url = self._portal_upload_fr(self.lead["email"], "Team", self.team_a.name)
        kinds = sorted(frappe.get_all("File", filters={"file_url": url}, pluck="attached_to_doctype"))
        self.assertEqual(kinds, ["Organization Document", "Team"])

    def test_a_team_lead_of_another_team_does_not_find_the_organization_row(self):
        url = self._portal_upload_fr(self.lead["email"], "Team", self.team_a.name)
        self.assertEqual(self._file_list_fr(self.other_lead["email"], url), [])

    def test_somebody_whose_seat_ended_does_not_find_the_organization_row(self):
        url = self._portal_upload_fr(self.board["email"], "Chapter", self.chapter_a.name)
        self.assertEqual(self._file_list_fr(self.ended["email"], url), [])

    def test_the_uploader_and_the_team_still_find_both_rows(self):
        url = self._portal_upload_fr(self.lead["email"], "Team", self.team_a.name)
        self.assertEqual(self._file_list_fr(self.lead["email"], url), ["Organization Document", "Team"])
        mate = self._persona_vw(f"fr-mate-{frappe.generate_hash(length=5)}", ["Verenigingen Member"])
        self.create_test_team_member(self.team_a.name, mate["volunteer"])
        self.assertIn("Team", self._file_list_fr(mate["email"], url))

    def test_an_ordinary_attachment_of_the_team_stays_visible(self):
        """Control: a File attached to the team whose url belongs to no Organization Document."""
        file_doc = frappe.get_doc(
            {
                "doctype": "File",
                "file_name": f"fr-plain-{frappe.generate_hash(length=8)}.txt",
                "content": f"plain attachment {frappe.generate_hash(length=10)}".encode(),
                "is_private": 1,
                "attached_to_doctype": "Team",
                "attached_to_name": self.team_a.name,
            }
        )
        file_doc.insert()
        self.upload_urls.append(file_doc.file_url)
        self.assertEqual(self._file_list_fr(self.other_lead["email"], file_doc.file_url), ["Team"])
        self.assertEqual(self._file_list_fr(self.ended["email"], file_doc.file_url), ["Team"])

    def test_a_row_that_is_the_only_one_for_its_url_is_hidden_the_same_way(self):
        """Rows written before the upload stopped doubling (or left alone by a cleanup): only the
        organization row remains, and an Organization Document of another team points at it."""
        url = self._portal_upload_fr(self.lead["email"], "Team", self.team_a.name)
        for name in frappe.get_all(
            "File", filters={"file_url": url, "attached_to_doctype": "Organization Document"}, pluck="name"
        ):
            frappe.db.delete("File", {"name": name})
        self.assertEqual(frappe.get_all("File", filters={"file_url": url}, pluck="attached_to_doctype"), ["Team"])
        self.assertEqual(self._file_list_fr(self.other_lead["email"], url), [])
        self.assertEqual(self._file_list_fr(self.lead["email"], url), ["Team"])
