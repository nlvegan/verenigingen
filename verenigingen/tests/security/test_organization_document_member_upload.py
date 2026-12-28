# -*- coding: utf-8 -*-
"""An ordinary ACTIVE movement member may upload documents to their own movement, and nothing more.

The persona holds ONLY the ``Verenigingen Member`` role. That role has ``create`` on Organization
Document (and no write or delete); the whitelisted ``upload_document`` endpoint, ``get_upload_context``
and ``get_organization_documents`` admit the caller through ``alternative_admission`` only when the
one upload rule (``DocumentPortalService.can_upload_to``) passes for the organization in that call.

PROBE SHORTCUTS: ``Member.user`` is set with ``frappe.db.set_value`` (what staff do through the form
field); a movement seat is a real Movement Member row written through the Movement form's child table.
"""

import base64

import frappe

from verenigingen.api import document_portal
from verenigingen.services.document import document_portal_service
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


BOARD_ROLES_MU = ("Verenigingen Chapter Board Member", "Team Lead")


def _file_content_mu():
    return base64.b64encode(f"member upload {frappe.generate_hash(length=10)}\n".encode()).decode()


class TestOrdinaryMovementMemberUpload(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        document_portal_service._document_portal_service = None
        self._file_urls = []
        run = frappe.generate_hash(length=6)
        self.member = self._persona_mu(f"mu-active-{run}")
        self.inactive = self._persona_mu(f"mu-inactive-{run}")
        self.elsewhere = self._persona_mu(f"mu-elsewhere-{run}")
        self.movement = self._movement_mu(f"TEST-MU-{run}", [(self.member, "Active"), (self.inactive, "Inactive")])
        self.other_movement = self._movement_mu(f"TEST-MU-OTHER-{run}", [(self.elsewhere, "Active")])
        self.chapter = self.create_test_chapter(chapter_name=f"TEST MU-CH {run}")
        self.team = self.create_test_team(team_name=f"MUTeam{run}")
        self.other_team = self.create_test_team(team_name=f"MUTeamB{run}")
        self.other_chapter = self.create_test_chapter(chapter_name=f"TEST MU-CHB {run}")
        self.team_mate = self._persona_mu(f"mu-team-{run}")
        self.create_test_team_member(self.team.name, self.team_mate["volunteer"])
        self.seat_holder = self._persona_mu(f"mu-seat-{run}")
        self._board_seat_mu(self.chapter, self.seat_holder, run)

    def tearDown(self):
        for url in self._file_urls:
            for name in frappe.get_all("Organization Document", filters={"document_file": url}, pluck="name"):
                frappe.delete_doc("Organization Document", name, force=True, ignore_permissions=True)
            for name in frappe.get_all("File", filters={"file_url": url}, pluck="name"):
                frappe.delete_doc("File", name, force=True, ignore_permissions=True)
        for name in frappe.get_all(
            "Organization Document",
            filters={"movement": ["in", [self.movement.name, self.other_movement.name]]},
            pluck="name",
        ):
            frappe.delete_doc("Organization Document", name, force=True, ignore_permissions=True)
        super().tearDown()

    def _persona_mu(self, prefix):
        email = f"{prefix}@example.com"
        self.create_test_user(email, roles=["Verenigingen Member"])
        member = self.create_test_member(chapter=False, email=email, first_name="Mu", last_name="Persona")
        frappe.db.set_value("Member", member.name, "user", email)
        volunteer = self.create_test_volunteer(member=member.name)
        return {"email": email, "member": member.name, "volunteer": volunteer.name}

    def _board_seat_mu(self, chapter, persona, run):
        """An ACTIVE board seat on a real role; the persona keeps only the Member role."""
        role = f"MU seat {run}"
        self._get_or_create_board_role(role, "Basic")
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        chapter_doc.append(
            "board_members",
            {
                "volunteer": persona["volunteer"],
                "chapter_role": role,
                "from_date": frappe.utils.today(),
                "is_active": 1,
            },
        )
        chapter_doc.save()

    def _movement_mu(self, name, seats):
        movement = frappe.get_doc(
            {
                "doctype": "Movement",
                "movement_name": name,
                "status": "Active",
                "members": [{"volunteer": p["volunteer"], "status": status} for p, status in seats],
            }
        )
        movement.insert()
        self.track_doc("Movement", movement.name)
        return movement

    def _upload_mu(self, persona, org_type, org_name, title="Member doc"):
        with self.as_user(persona["email"]):
            result = document_portal.upload_document(
                organization_type=org_type,
                organization_name=org_name,
                document_name=title,
                document_type="Policy",
                file_name=f"{frappe.generate_hash(length=8)}.txt",
                file_content=_file_content_mu(),
                content_type="text/plain",
            )
        payload = result.get("data") if isinstance(result.get("data"), dict) else result
        if payload.get("file_url"):
            self._file_urls.append(payload["file_url"])
        return payload

    def _outcome_mu(self, persona, org_type, org_name):
        """Everything a caller can observe of one refused upload: exception, message log, Error Log, shape."""
        log_before = len(frappe.local.message_log)
        errors_before = frappe.db.count("Error Log")
        seen = {"exception": None, "message": None, "keys": None}
        try:
            payload = self._upload_mu(persona, org_type, org_name, title="Refused")
            seen["keys"] = sorted(payload)
            seen["message"] = (payload.get("error"), payload.get("message"))
        except Exception as e:
            seen["exception"] = type(e).__name__
            seen["message"] = str(e)
        seen["message_log"] = [str(m) for m in frappe.local.message_log[log_before:]]
        seen["error_log_rows"] = frappe.db.count("Error Log") - errors_before
        return seen

    def _insert_mu(self, persona, org_type, org_name, route):
        """Insert an Organization Document as ``persona`` through a direct insert or frappe.client.insert."""
        with self.as_user(persona["email"]):
            file_doc = frappe.get_doc(
                {
                    "doctype": "File",
                    "file_name": f"mu-{frappe.generate_hash(length=8)}.txt",
                    "content": f"mu {frappe.generate_hash(length=12)}".encode(),
                    "is_private": 1,
                }
            )
            file_doc.insert()
            self._file_urls.append(file_doc.file_url)
            values = {
                "doctype": "Organization Document",
                "organization_type": org_type,
                org_type.lower(): org_name,
                "document_name": f"Direct {frappe.generate_hash(length=5)}",
                "document_type": "Policy",
                "document_file": file_doc.file_url,
            }
            if route == "client":
                return frappe.client.insert(values)
            return frappe.get_doc(values).insert()

    def test_the_persona_holds_only_the_member_role(self):
        roles = set(frappe.get_roles(self.member["email"])) - {"All", "Guest", "Desk User"}
        self.assertEqual(roles, {"Verenigingen Member"})

    # -- the endpoint -------------------------------------------------------------------------------

    def test_active_movement_member_uploads_to_their_own_movement(self):
        payload = self._upload_mu(self.member, "Movement", self.movement.name)
        self.assertTrue(payload["success"], msg=payload)
        stored = frappe.db.get_value(
            "Organization Document", payload["document_name"], ["movement", "uploaded_by", "file_hash"], as_dict=True
        )
        self.assertEqual(stored.movement, self.movement.name)
        self.assertEqual(stored.uploaded_by, self.member["email"])
        self.assertTrue(stored.file_hash)

    def test_an_active_team_member_and_a_board_seat_holder_upload_to_their_own_organization_only(self):
        for persona, org_type, own, other in (
            (self.team_mate, "Team", self.team.name, self.other_team.name),
            (self.seat_holder, "Chapter", self.chapter.name, self.other_chapter.name),
        ):
            with self.subTest(persona=org_type):
                # Saving a seat or a team row grants role profiles; this persona is the one WITHOUT the board roles.
                # (PROBE SHORTCUT: the rows are deleted, a user save would apply the role profile again.)
                frappe.db.delete("Has Role", {"parent": persona["email"], "role": ["in", list(BOARD_ROLES_MU)]})
                frappe.clear_cache(user=persona["email"])
                with self.as_user(persona["email"]):
                    roles = set(frappe.get_roles())
                self.assertIn("Verenigingen Member", roles)
                self.assertFalse(roles & set(BOARD_ROLES_MU), msg=roles)
                payload = self._upload_mu(persona, org_type, own)
                self.assertTrue(payload["success"], msg=payload)
                self.assertEqual(
                    frappe.db.get_value("Organization Document", payload["document_name"], org_type.lower()), own
                )
                for refused_type, refused_name in ((org_type, other), ("Movement", self.movement.name)):
                    outcome = self._outcome_mu(persona, refused_type, refused_name)
                    # Refused either at the endpoint's tier (PermissionError) or by the upload rule itself.
                    self.assertTrue(
                        outcome["exception"] == "PermissionError"
                        or (outcome["message"] and outcome["message"][0] == "permission_denied"),
                        msg=outcome,
                    )
                    self.assertFalse(
                        frappe.db.exists(
                            "Organization Document",
                            {"organization_type": refused_type, refused_type.lower(): refused_name},
                        )
                    )
                name = payload["document_name"]
                with self.as_user(persona["email"]):
                    self.assertFalse(frappe.has_permission("Organization Document", "write", doc=name))
                    self.assertFalse(frappe.has_permission("Organization Document", "delete", doc=name))
                    with self.assertRaises(frappe.PermissionError):
                        frappe.delete_doc("Organization Document", name)

    def test_the_endpoint_refuses_everything_else_and_refuses_it_alike(self):
        refusals = {
            "inactive row": (self.inactive, "Movement", self.movement.name),
            "other movement": (self.member, "Movement", self.other_movement.name),
            "unknown movement": (self.member, "Movement", "No such movement"),
            "chapter": (self.member, "Chapter", self.chapter.name),
            "unknown chapter": (self.member, "Chapter", "No such chapter"),
            "team": (self.member, "Team", self.team.name),
            "unknown team": (self.member, "Team", "No such team"),
        }
        outcomes = {label: self._outcome_mu(*args) for label, args in refusals.items()}
        for label, outcome in outcomes.items():
            self.assertEqual(outcome["exception"], "PermissionError", msg=f"{label}: {outcome}")
        self.assertFalse(frappe.db.exists("Organization Document", {"movement": self.movement.name}))
        reference = outcomes["unknown movement"]
        for label, outcome in outcomes.items():
            with self.subTest(refusal=label):
                self.assertEqual(outcome, reference)

    def _questions_mu(self):
        return int(frappe.db.sql("show session status like 'Questions'")[0][1])

    def _cost_mu(self, call):
        """Statements the database ran for one call, whatever it returned or raised."""
        before = self._questions_mu()
        try:
            call()
        except Exception:  # swallow-ok: only the statement count is measured
            pass
        return self._questions_mu() - before

    def test_unknown_and_forbidden_organizations_cost_the_same_number_of_queries(self):
        organizations = {
            "Movement": (self.other_movement.name, "No such movement"),
            "Chapter": (self.chapter.name, "No such chapter"),
            "Team": (self.team.name, "No such team"),
        }
        endpoints = {
            "upload_document": lambda t, n: self._upload_mu(self.member, t, n, title="Cost probe"),
            "get_organization_documents": lambda t, n: self._as_mu(
                self.member, lambda: document_portal.get_organization_documents(t, n)
            ),
        }
        for endpoint, run in endpoints.items():
            for org_type, (forbidden, unknown) in organizations.items():
                for name in (forbidden, unknown):  # warm caches before measuring
                    self._cost_mu(lambda: run(org_type, name))
                costs = {
                    "forbidden": self._cost_mu(lambda: run(org_type, forbidden)),
                    "unknown": self._cost_mu(lambda: run(org_type, unknown)),
                }
                with self.subTest(endpoint=endpoint, organization=org_type):
                    self.assertEqual(costs["forbidden"], costs["unknown"], msg=costs)

    def _as_mu(self, persona, call):
        with self.as_user(persona["email"]):
            return call()

    def test_the_tier_is_not_raised_for_other_endpoints(self):
        with self.as_user(self.member["email"]):
            for call in (
                lambda: document_portal.delete_document(document_name="DOC-Movement-0001"),
                lambda: document_portal.can_upload_to_organization("Movement", self.movement.name),
                lambda: document_portal.get_browsable_documents(),
            ):
                with self.assertRaises(frappe.PermissionError):
                    call()

    def test_upload_context_and_document_list_admit_a_caller_with_an_organization(self):
        with self.as_user(self.member["email"]):
            context = document_portal.get_upload_context()
            listed = document_portal.get_organization_documents("Movement", self.movement.name)
        context = context.get("data") if isinstance(context.get("data"), dict) else context
        self.assertTrue(context["success"], msg=context)
        self.assertEqual([m["name"] for m in context["organizations"]["movements"]], [self.movement.name])
        listed = listed.get("data") if isinstance(listed.get("data"), dict) else listed
        self.assertTrue(listed["success"], msg=listed)

    def test_upload_context_and_document_list_stay_refused_without_an_organization(self):
        for persona in (self.inactive,):
            with self.as_user(persona["email"]):
                with self.assertRaises(frappe.PermissionError):
                    document_portal.get_upload_context()
                with self.assertRaises(frappe.PermissionError):
                    document_portal.get_organization_documents("Movement", self.movement.name)
        with self.as_user(self.member["email"]):
            with self.assertRaises(frappe.PermissionError):
                document_portal.get_organization_documents("Movement", self.other_movement.name)

    def test_the_portal_offers_the_upload_only_to_a_caller_with_an_organization(self):
        service = document_portal_service.DocumentPortalService()
        self.assertTrue(service.has_upload_organization(self.member["email"]))
        self.assertFalse(service.has_upload_organization(self.inactive["email"]))

    # -- direct insert and frappe.client.insert ------------------------------------------------------

    def test_direct_and_client_inserts_follow_the_same_rule(self):
        for route in ("doc", "client"):
            with self.subTest(route=route, case="own movement"):
                doc = self._insert_mu(self.member, "Movement", self.movement.name, route)
                name = doc.name if hasattr(doc, "name") else doc["name"]
                self.assertEqual(frappe.db.get_value("Organization Document", name, "movement"), self.movement.name)
            for label, persona, org_type, org_name in (
                ("inactive row", self.inactive, "Movement", self.movement.name),
                ("other movement", self.member, "Movement", self.other_movement.name),
                ("chapter", self.member, "Chapter", self.chapter.name),
                ("team", self.member, "Team", self.team.name),
            ):
                with self.subTest(route=route, case=label):
                    with self.assertRaises(frappe.ValidationError):
                        self._insert_mu(persona, org_type, org_name, route)

    # -- afterwards: no edit, move or delete -------------------------------------------------------------

    def test_the_uploader_cannot_edit_move_or_delete_their_document(self):
        payload = self._upload_mu(self.member, "Movement", self.movement.name)
        name = payload["document_name"]
        with self.as_user(self.member["email"]):
            self.assertTrue(frappe.has_permission("Organization Document", "create"))
            self.assertFalse(frappe.has_permission("Organization Document", "write", doc=name))
            self.assertFalse(frappe.has_permission("Organization Document", "delete", doc=name))
            doc = frappe.get_doc("Organization Document", name)
            doc.description = "edited"
            with self.assertRaises(frappe.PermissionError):
                doc.save()
            with self.assertRaises(frappe.PermissionError):
                frappe.client.set_value("Organization Document", name, "movement", self.other_movement.name)
            with self.assertRaises(frappe.PermissionError):
                frappe.delete_doc("Organization Document", name)
            with self.assertRaises(frappe.PermissionError):
                document_portal.delete_document(document_name=name)
        stored = frappe.db.get_value("Organization Document", name, ["movement", "description"], as_dict=True)
        self.assertEqual(stored.movement, self.movement.name)
        self.assertFalse(stored.description)
