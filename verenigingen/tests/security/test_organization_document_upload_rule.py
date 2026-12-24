# -*- coding: utf-8 -*-
"""Organization Document upload: ONE rule, used by the portal and by a direct insert.

``DocumentPortalService.can_upload_to`` is the single authorisation function; the Organization
Document controller calls it. Movement membership counts only for a Movement Member row whose
status is Active (an Inactive row does not).

Personas come from the app's own factory (User + Member + Volunteer; a movement seat is a real
``Movement Member`` row written through the Movement form's child table). Uploads go through the
whitelisted ``document_portal.upload_document`` endpoint, and the same personas then insert an
Organization Document directly. Files the endpoint writes are removed in tearDown.

PROBE SHORTCUTS: ``Member.user`` is set with ``frappe.db.set_value`` (what staff do through the
form field). The Movement Member status flip for the Inactive persona is written on the Movement
doc through its child table, then saved.
"""

import base64

import frappe

from verenigingen.api import document_portal
from verenigingen.services.document import document_portal_service
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

# Roles that carry create permission on the Organization Document doctype itself; the rule under
# test is the membership check, so every persona clears the doctype-level gate first.
UPLOADER_ROLES = ["Verenigingen Member", "Verenigingen Chapter Board Member", "Team Lead"]


def _text_b64():
    return base64.b64encode(b"upload rule probe\n").decode()


class TestOrganizationDocumentUploadRule(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        document_portal_service._document_portal_service = None
        self._file_urls = []
        run = frappe.generate_hash(length=6)
        self.active = self._persona(f"upr-active-{run}")
        self.inactive = self._persona(f"upr-inactive-{run}")
        self.outsider = self._persona(f"upr-outsider-{run}")
        self.movement = frappe.get_doc(
            {
                "doctype": "Movement",
                "movement_name": f"TEST-UPR-{run}",
                "status": "Active",
                "members": [
                    {"volunteer": self.active["volunteer"], "status": "Active"},
                    {"volunteer": self.inactive["volunteer"], "status": "Inactive"},
                ],
            }
        )
        self.movement.insert(ignore_permissions=True)
        self.track_doc("Movement", self.movement.name)
        # An Active seat in a DIFFERENT movement must not open this one.
        self.elsewhere = self._persona(f"upr-elsewhere-{run}")
        self.other_movement = frappe.get_doc(
            {
                "doctype": "Movement",
                "movement_name": f"TEST-UPR-OTHER-{run}",
                "status": "Active",
                "members": [{"volunteer": self.elsewhere["volunteer"], "status": "Active"}],
            }
        )
        self.other_movement.insert(ignore_permissions=True)
        self.track_doc("Movement", self.other_movement.name)

    def tearDown(self):
        for url in self._file_urls:
            for name in frappe.get_all("File", filters={"file_url": url}, pluck="name"):
                frappe.delete_doc("File", name, force=True, ignore_permissions=True)
        for name in frappe.get_all(
            "Organization Document",
            filters={"movement": ["in", [self.movement.name, self.other_movement.name]]},
            pluck="name",
        ):
            frappe.delete_doc("Organization Document", name, force=True, ignore_permissions=True)
        super().tearDown()

    def _persona(self, prefix):
        email = f"{prefix}@example.com"
        self.create_test_user(email, roles=UPLOADER_ROLES)
        member = self.create_test_member(chapter=False, email=email, first_name="Upr", last_name="Persona")
        frappe.db.set_value("Member", member.name, "user", email)
        volunteer = self.create_test_volunteer(member=member.name)
        return {"email": email, "member": member.name, "volunteer": volunteer.name}

    def _upload(self, persona, org_type, org_name, title):
        with self.as_user(persona["email"]):
            result = document_portal.upload_document(
                organization_type=org_type,
                organization_name=org_name,
                document_name=title,
                document_type="Policy",
                file_name=f"{frappe.generate_hash(length=8)}.txt",
                file_content=_text_b64(),
                content_type="text/plain",
            )
        payload = result.get("data") if isinstance(result.get("data"), dict) else result
        if payload.get("file_url"):
            self._file_urls.append(payload["file_url"])
        return payload

    def _direct_insert(self, persona, org_type, org_name, title):
        fields = {org_type.lower(): org_name}
        with self.as_user(persona["email"]):
            doc = frappe.get_doc(
                {
                    "doctype": "Organization Document",
                    "organization_type": org_type,
                    "document_name": title,
                    "document_type": "Policy",
                    "document_file": f"/private/files/upr-{frappe.generate_hash(length=8)}.txt",
                    **fields,
                }
            )
            doc.insert()
        return doc

    # -- movement: portal and endpoint ---------------------------------------------------------

    def test_active_movement_member_uploads_through_the_endpoint(self):
        payload = self._upload(self.active, "Movement", self.movement.name, "Active member doc")
        self.assertTrue(payload["success"], msg=payload)
        stored = frappe.db.get_value(
            "Organization Document", payload["document_name"], ["movement", "uploaded_by"], as_dict=True
        )
        self.assertEqual(stored.movement, self.movement.name)
        self.assertEqual(stored.uploaded_by, self.active["email"])

    def test_inactive_movement_member_is_refused_at_the_portal(self):
        payload = self._upload(self.inactive, "Movement", self.movement.name, "Inactive member doc")
        self.assertFalse(payload["success"])
        self.assertEqual(payload["error"], "permission_denied")
        self.assertFalse(frappe.db.exists("Organization Document", {"movement": self.movement.name}))

    def test_outsider_is_refused_at_the_portal(self):
        payload = self._upload(self.outsider, "Movement", self.movement.name, "Outsider doc")
        self.assertFalse(payload["success"])
        self.assertEqual(payload["error"], "permission_denied")
        self.assertFalse(frappe.db.exists("Organization Document", {"movement": self.movement.name}))

    def test_inactive_and_outsider_refusals_look_alike_on_every_channel(self):
        """Same error code, message, response keys and Error Log row count for both."""
        deltas = []
        payloads = []
        for persona, title in ((self.inactive, "Refusal A"), (self.outsider, "Refusal B")):
            before = frappe.db.count("Error Log")
            payloads.append(self._upload(persona, "Movement", self.movement.name, title))
            deltas.append(frappe.db.count("Error Log") - before)
        inactive, outsider = payloads
        self.assertEqual(sorted(inactive), sorted(outsider))
        self.assertEqual(inactive["error"], outsider["error"])
        self.assertEqual(inactive["message"], outsider["message"])
        self.assertEqual(deltas[0], deltas[1])

    def test_active_seat_in_another_movement_is_refused_here_but_allowed_there(self):
        refused = self._upload(self.elsewhere, "Movement", self.movement.name, "Wrong movement")
        self.assertFalse(refused["success"], msg=refused)
        self.assertEqual(refused["error"], "permission_denied")
        with self.assertRaises(frappe.ValidationError):
            self._direct_insert(self.elsewhere, "Movement", self.movement.name, "Wrong movement direct")
        allowed = self._upload(self.elsewhere, "Movement", self.other_movement.name, "Own movement")
        self.assertTrue(allowed["success"], msg=allowed)
        frappe.delete_doc("Organization Document", allowed["document_name"], force=True, ignore_permissions=True)

    # -- movement: direct insert ---------------------------------------------------------------

    def test_active_movement_member_can_insert_directly(self):
        doc = self._direct_insert(self.active, "Movement", self.movement.name, "Direct active")
        self.assertTrue(frappe.db.exists("Organization Document", doc.name))

    def test_inactive_movement_member_is_refused_on_a_direct_insert(self):
        with self.assertRaises(frappe.ValidationError) as caught:
            self._direct_insert(self.inactive, "Movement", self.movement.name, "Direct inactive")
        self.assertIn(self.movement.name, str(caught.exception))
        self.assertFalse(frappe.db.exists("Organization Document", {"movement": self.movement.name}))

    def test_outsider_is_refused_on_a_direct_insert_with_the_same_message(self):
        messages = []
        for persona in (self.inactive, self.outsider):
            with self.assertRaises(frappe.ValidationError) as caught:
                self._direct_insert(persona, "Movement", self.movement.name, "Direct refused")
            messages.append(str(caught.exception))
        self.assertEqual(messages[0], messages[1])
        self.assertFalse(frappe.db.exists("Organization Document", {"movement": self.movement.name}))

    # -- the portal and the controller give the same answer -------------------------------------

    def test_controller_has_no_copy_of_the_rule(self):
        from verenigingen.verenigingen.doctype.organization_document.organization_document import (
            OrganizationDocument,
        )

        for name in (
            "_is_movement_member",
            "_is_team_member",
            "_is_chapter_board_member",
            "_get_member_for_user",
            "_get_volunteer_for_user",
        ):
            self.assertFalse(hasattr(OrganizationDocument, name), msg=name)

    def test_controller_follows_the_portal_answer_for_every_owner_type(self):
        """Flip the shared function's answer and the direct insert follows it, per owner type."""
        team = self.create_test_team()
        chapter = self.create_test_chapter()
        owners = {
            "Chapter": chapter.name,
            "Team": team.name,
            "Movement": self.movement.name,
        }
        service_class = document_portal_service.DocumentPortalService
        for org_type, org_name in owners.items():
            for answer in (True, False):
                with self.subTest(owner=org_type, portal_says=answer):
                    original = service_class.can_upload_to
                    service_class.can_upload_to = lambda *a, _v=answer, **k: _v
                    try:
                        if answer:
                            doc = self._direct_insert(self.outsider, org_type, org_name, f"Follow {answer}")
                            self.assertTrue(frappe.db.exists("Organization Document", doc.name))
                            frappe.delete_doc("Organization Document", doc.name, force=True, ignore_permissions=True)
                        else:
                            with self.assertRaises(frappe.ValidationError):
                                self._direct_insert(self.outsider, org_type, org_name, f"Follow {answer}")
                    finally:
                        service_class.can_upload_to = original

    # -- viewing: same active-only predicate ----------------------------------------------------

    def test_viewing_a_movement_needs_an_active_row(self):
        service = document_portal_service.DocumentPortalService()
        self.assertTrue(
            service.can_view_organization_documents(self.active["email"], "Movement", self.movement.name)
        )
        self.assertFalse(
            service.can_view_organization_documents(self.inactive["email"], "Movement", self.movement.name)
        )
        self.assertFalse(
            service.can_view_organization_documents(self.outsider["email"], "Movement", self.movement.name)
        )

    def test_movement_lists_leave_out_an_inactive_row(self):
        service = document_portal_service.DocumentPortalService()
        active = service.get_upload_context(self.active["email"])["organizations"]["movements"]
        inactive = service.get_upload_context(self.inactive["email"])["organizations"]["movements"]
        self.assertIn(self.movement.name, [m["name"] for m in active])
        self.assertNotIn(self.movement.name, [m["name"] for m in inactive])


class TestChapterBoardIdentityUploadRule(EnhancedTestCase):
    """Chapter board rights follow Member.user only; team and movement rights follow the canonical
    Volunteer resolver (Volunteer.user first).

    PROBE SHORTCUTS: ``Volunteer.user`` and ``Member.user`` are written with ``db.set_value``
    (what staff do through the form fields); the Volunteer.user of the seat holder is cleared the
    same way so a second Volunteer can carry the link.
    """

    def setUp(self):
        super().setUp()
        document_portal_service._document_portal_service = None
        self._file_urls = []
        run = frappe.generate_hash(length=6)
        self.chapter = self.create_test_chapter(chapter_name=f"TEST UPR-BOARD {run}")
        self.team = self.create_test_team(team_name=f"UPRBoardTeam{run}")
        self.movement = frappe.get_doc(
            {"doctype": "Movement", "movement_name": f"TEST-UPR-B-{run}", "status": "Active"}
        )
        self.movement.insert(ignore_permissions=True)
        self.track_doc("Movement", self.movement.name)
        # A normal board member: Member.user -> Volunteer with the seat.
        self.board = self.create_test_board_member(self.chapter.name, role_name=f"UPR seat {run}")
        frappe.get_doc("User", self.board.user).add_roles(*UPLOADER_ROLES)
        self.service = document_portal_service.DocumentPortalService()

    def tearDown(self):
        for url in self._file_urls:
            for name in frappe.get_all("File", filters={"file_url": url}, pluck="name"):
                frappe.delete_doc("File", name, force=True, ignore_permissions=True)
        for name in frappe.get_all(
            "Organization Document",
            filters={"movement": self.movement.name},
            pluck="name",
        ):
            frappe.delete_doc("Organization Document", name, force=True, ignore_permissions=True)
        super().tearDown()

    def _setup_seats_everywhere(self, volunteer_name):
        self.create_test_team_member(self.team.name, volunteer_name)
        self.movement.reload()
        self.movement.append("members", {"volunteer": volunteer_name, "status": "Active"})
        self.movement.save(ignore_permissions=True)

    def _user_linked_only_through_volunteer(self):
        """User U: Volunteer.user = U on the seat holder's Volunteer; U has NO Member."""
        email = f"upr-volonly-{frappe.generate_hash(length=6)}@example.com"
        self.create_test_user(email, roles=UPLOADER_ROLES)
        frappe.db.set_value("Volunteer", self.board.volunteer, "user", email)
        self._setup_seats_everywhere(self.board.volunteer)
        return email

    def _direct(self, email, org_type, org_name):
        with self.as_user(email):
            frappe.get_doc(
                {
                    "doctype": "Organization Document",
                    "organization_type": org_type,
                    "document_name": f"Doc {frappe.generate_hash(length=5)}",
                    "document_type": "Policy",
                    "document_file": f"/private/files/upr-{frappe.generate_hash(length=8)}.txt",
                    org_type.lower(): org_name,
                }
            ).insert()

    def _endpoint(self, email, org_type, org_name):
        with self.as_user(email):
            result = document_portal.upload_document(
                organization_type=org_type,
                organization_name=org_name,
                document_name=f"Doc {frappe.generate_hash(length=5)}",
                document_type="Policy",
                file_name=f"{frappe.generate_hash(length=8)}.txt",
                file_content=_text_b64(),
                content_type="text/plain",
            )
        payload = result.get("data") if isinstance(result.get("data"), dict) else result
        if payload.get("file_url"):
            self._file_urls.append(payload["file_url"])
        return payload

    def test_volunteer_user_link_alone_gives_no_chapter_board_right(self):
        email = self._user_linked_only_through_volunteer()
        self.assertFalse(self.service.can_upload_to(email, "Chapter", self.chapter.name))
        refused = self._endpoint(email, "Chapter", self.chapter.name)
        self.assertEqual(refused["error"], "permission_denied")
        with self.assertRaises(frappe.ValidationError):
            self._direct(email, "Chapter", self.chapter.name)
        chapters = self.service.get_upload_context(email)["organizations"]["chapters"]
        self.assertNotIn(self.chapter.name, [c["name"] for c in chapters])

    def test_volunteer_user_link_still_works_for_team_and_movement(self):
        email = self._user_linked_only_through_volunteer()
        self.assertTrue(self.service.can_upload_to(email, "Team", self.team.name))
        self.assertTrue(self.service.can_upload_to(email, "Movement", self.movement.name))
        ctx = self.service.get_upload_context(email)["organizations"]
        self.assertIn(self.team.name, [t["name"] for t in ctx["teams"]])
        self.assertIn(self.movement.name, [m["name"] for m in ctx["movements"]])
        self._direct(email, "Team", self.team.name)
        self._direct(email, "Movement", self.movement.name)

    def test_normal_board_member_still_uploads_to_the_chapter(self):
        self.assertTrue(self.service.can_upload_to(self.board.user, "Chapter", self.chapter.name))
        ctx = self.service.get_upload_context(self.board.user)["organizations"]["chapters"]
        self.assertIn(self.chapter.name, [c["name"] for c in ctx])
        self._direct(self.board.user, "Chapter", self.chapter.name)

    def test_conflicting_links_chapter_follows_member_team_follows_volunteer_user(self):
        """Volunteer.user -> A (no seat); Member -> B (the board seat)."""
        other = self.create_test_member(
            chapter=False, email=f"upr-a-{frappe.generate_hash(length=6)}@example.com", first_name="A", last_name="Vol"
        )
        volunteer_a = self.create_test_volunteer(member=other.name)
        frappe.db.set_value("Volunteer", self.board.volunteer, "user", None)
        frappe.db.set_value("Volunteer", volunteer_a.name, "user", self.board.user)
        self.create_test_team_member(self.team.name, volunteer_a.name)
        # The chapter seat is on B, reached through Member.user.
        self.assertTrue(self.service.can_upload_to(self.board.user, "Chapter", self.chapter.name))
        self._direct(self.board.user, "Chapter", self.chapter.name)
        # The team seat is on A, reached through Volunteer.user (canonical resolver).
        self.assertTrue(self.service.can_upload_to(self.board.user, "Team", self.team.name))
