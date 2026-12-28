"""The member and membership validation contexts name the member the server code is saving.

``status_transition_guard.server_context(name, subject=...)`` limits a context to one document. The
member contexts (fee permission/reason checks, import status default) and the membership import context
are entered by server code around the save of ONE member; naming that member means a nested save of a
different member inside the block gets no shortcut. Each flow runs for real; the recorder only reads the
context store when ``validate`` runs.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin
from verenigingen.utils import status_transition_guard as guard
from verenigingen.utils.status_transition_guard import (
    MEMBER_CSV_IMPORT,
    MEMBER_SYSTEM_UPDATE,
    MEMBERSHIP_CSV_IMPORT,
    server_context,
)


def _member_contexts_active_while_validating(controller, context_names, flow):
    """Run ``flow()``; return {doc name: [(context, subject), ...]} as active whenever ``controller.validate``
    ran (the real validate still runs). Reads the context store itself, the way a validation would."""
    seen = {}
    real_validate = controller.validate

    def _recording_validate(doc, *args, **kwargs):
        active = [
            (name, subject)
            for name, subject, _value in (frappe.flags.get(guard._CONTEXT_KEY) or ())
            if name in context_names
        ]
        seen.setdefault(doc.name, []).extend(active)
        return real_validate(doc, *args, **kwargs)

    with patch.object(controller, "validate", _recording_validate):
        flow()
    return seen


class TestMemberContextsNameTheirMember(MemberOwnershipProbeMixin, EnhancedTestCase):
    """The member and membership contexts hold for the one member the server code is saving, not for every
    member saved while the block is open (a hook or a nested save of another member gets no shortcut)."""

    def test_a_member_context_does_not_cover_another_members_fee_change(self):
        user, member = self._board_member_linked_user("CtxSubjOwn")
        other = self.create_test_member(first_name="CtxSubjOther")
        doc = frappe.get_doc("Member", member.name)
        doc.dues_rate = 3.5
        with self.set_user(user), server_context(MEMBER_SYSTEM_UPDATE, subject=other.name):
            with self.assertRaises(frappe.PermissionError):
                doc.save()

    def test_control_a_member_context_covers_the_member_it_names(self):
        """CONTROL: the identical save, same user, goes through when the context names that member."""
        user, member = self._board_member_linked_user("CtxSubjNamed")
        doc = frappe.get_doc("Member", member.name)
        doc.dues_rate = 3.5
        with self.set_user(user), server_context(MEMBER_SYSTEM_UPDATE, subject=member.name):
            doc.save()
        self.assertEqual(frappe.db.get_value("Member", member.name, "dues_rate"), 3.5)

    def test_the_amendment_flow_enters_its_member_context_for_that_member_only(self):
        from verenigingen.services.approval import ContributionAmendmentApprovalService

        member = self.create_test_member(first_name="CtxSubjAmend")
        self.link_member_to_customer(member)
        self.create_test_membership(member_name=member.name)
        membership = frappe.db.get_value("Membership", {"member": member.name, "docstatus": 1}, "name")
        amendment = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "membership": membership,
                "member": member.name,
                "amendment_type": "Fee Change",
                "requested_amount": 141.0,
                "reason": "ctx subject",
                "effective_date": today(),
                "status": "Draft",
            }
        ).insert()
        self.track_doc("Contribution Amendment Request", amendment.name)
        amendment.db_set("status", "Approved")  # stand-in for the approval flow
        service = ContributionAmendmentApprovalService(
            frappe.get_doc("Contribution Amendment Request", amendment.name)
        )
        from verenigingen.verenigingen.doctype.member.member import Member

        seen = _member_contexts_active_while_validating(
            Member, {MEMBER_SYSTEM_UPDATE}, lambda: service.apply_amendment()
        )
        self.assertEqual(frappe.db.get_value("Member", member.name, "dues_rate"), 141.0)
        self.assertIn((MEMBER_SYSTEM_UPDATE, member.name), seen.get(member.name, []))
        for name, active in seen.items():
            self.assertTrue(all(subject == member.name for _ctx, subject in active), (name, active))

    def test_a_membership_submit_saves_its_member_inside_a_context_naming_that_member(self):
        from verenigingen.verenigingen.doctype.member.member import Member

        member = self.create_test_member(first_name="CtxSubjSubmit")
        self.link_member_to_customer(member)
        seen = _member_contexts_active_while_validating(
            Member,
            {MEMBER_SYSTEM_UPDATE},
            lambda: self.create_test_membership(member_name=member.name),
        )
        active = seen.get(member.name, [])
        self.assertIn((MEMBER_SYSTEM_UPDATE, member.name), active)
        self.assertTrue(all(subject == member.name for _ctx, subject in active), active)

    def test_an_importer_update_names_its_member_and_a_new_member_insert_has_no_import_context(self):
        from verenigingen.services.csv_import.member_import_service import get_member_import_service
        from verenigingen.verenigingen.doctype.member.member import Member

        member = self.create_test_member(first_name="CtxSubjImport")
        row = {"member_id": member.name, "email": member.email, "membership_type": "lid", "row_number": 1}
        seen = _member_contexts_active_while_validating(
            Member,
            {MEMBER_CSV_IMPORT},
            lambda: get_member_import_service().create_or_update_member(row, "CTX-SUBJ-UPDATE", False),
        )
        self.assertEqual(seen.get(member.name), [(MEMBER_CSV_IMPORT, member.name)])
        self.assertEqual(set(seen), {member.name}, "no other member was saved inside the import block")

        email = f"ctx.subj.{frappe.generate_hash(length=8)}@example.com"
        new_row = {
            "first_name": "CtxSubjNew",
            "last_name": "Importer",
            "email": email,
            "membership_type": "lid",
            "row_number": 2,
        }
        outcome = {}

        def _create():
            outcome["result"] = get_member_import_service().create_or_update_member(
                new_row, "CTX-SUBJ-NEW", False
            )

        seen_new = _member_contexts_active_while_validating(Member, {MEMBER_CSV_IMPORT}, _create)
        status, new_name = outcome["result"]
        self.assertEqual(status, "created", outcome)
        self.track_doc("Member", new_name)
        self.assertEqual(set(seen_new), {new_name}, "the insert block saved no member but the new one")
        self.assertEqual(seen_new[new_name], [], "a new member is inserted outside any import context")

    def test_a_membership_import_context_names_the_member_it_is_for(self):
        from verenigingen.services.member.approval.membership_creation_service import (
            get_membership_creation_service,
        )
        from verenigingen.verenigingen.doctype.membership.membership import Membership

        member = self.create_test_member(first_name="CtxSubjMs")
        membership_type = self.create_test_membership_type("Ctx Subj Type", minimum_amount=24)
        seen = _member_contexts_active_while_validating(
            Membership,
            {MEMBERSHIP_CSV_IMPORT},
            lambda: get_membership_creation_service()._create_new_membership(
                frappe.get_doc("Member", member.name), membership_type, add_days(today(), -1100), True
            ),
        )
        active = [entry for entries in seen.values() for entry in entries]
        self.assertIn((MEMBERSHIP_CSV_IMPORT, member.name), active)
        self.assertTrue(all(subject == member.name for _ctx, subject in active), active)
