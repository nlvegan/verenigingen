"""The Contribution Amendment Request's whitelisted form actions act on the STORED request.

The desk form calls ``apply_amendment`` / ``approve_amendment`` / ``reject_amendment`` through
``frappe.handler.run_doc_method(docs=<the form's document>)``: Frappe builds the document from the
posted JSON and runs the method on it. These tests drive exactly that entry point (a real POST-shaped
``execute_cmd``) and assert that the status, amount, effective date, member and every other field
come from the stored row.

PROBE SHORTCUTS: none for the states under test. Pending Approval comes from inserting a below-minimum
fee change, Approved from an auto-approved insert or ``approve_amendment``, Rejected from
``reject_amendment``, Applied from ``apply_amendment`` and Cancelled from approving a newer request of
the same member (the real conflict-cancellation flow). The one fixture write that is not a flow is the
read ``DocShare`` that gives a second member read access to someone else's request.
"""

import json

import frappe
from frappe.utils import add_days, today
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin
from verenigingen.tests.support.sepa_test_company import ensure_sepa_payment_terms_template
from verenigingen.utils.status_transition_guard import AMENDMENT_FORCE_APPLY, server_context

DT = "Contribution Amendment Request"
BASE_RATE = 100.0
OK_AMOUNT = 150.0
POSTED_AMOUNT = 777.0
POSTED_USER = "posted.user@example.test"


class TestAmendmentActsOnStoredRow(MemberOwnershipProbeMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        ensure_sepa_payment_terms_template()
        self.staff = self._staff_user("Wstaff")
        self.owner = self._new_actor("Wstore")
        self.other = self._new_actor("Wother")

    # ----- fixtures ------------------------------------------------------
    # One member with its own user, membership and dues schedule per actor: the app allows one pending
    # request per member and two fee changes a year, so a request needing a fresh state needs a fresh member.

    def _new_actor(self, label="Wactor"):
        user, member = self._plain_member_linked_user(label)
        membership = self.create_test_membership(member=member.name, status="Active")
        frappe.db.set_value("Membership Dues Schedule", self._schedule_name(member.name), "dues_rate", BASE_RATE)
        frappe.db.set_value("Member", member.name, "dues_rate", BASE_RATE)
        return frappe._dict(user=user, member=member, membership=membership)

    def _schedule_name(self, member_name):
        name = frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": member_name, "is_template": 0, "status": "Active"},
            "name",
        )
        self.assertTrue(name, "fixture: the membership created an active dues schedule")
        return name

    def _new_amendment(self, actor=None, amount=OK_AMOUNT, days=0):
        """Insert a Fee Change as the member's own user (the real self-service creation flow)."""
        actor = actor or self._new_actor()
        doc = frappe.get_doc(
            {
                "doctype": DT,
                "membership": actor.membership.name,
                "member": actor.member.name,
                "amendment_type": "Fee Change",
                "requested_amount": amount,
                "reason": "stored reason",
                "effective_date": add_days(today(), days),
            }
        )
        with self.set_user(actor.user):
            doc.insert()
        self.track_doc(DT, doc.name)
        return doc.name

    def _pending(self, actor=None, **kw):
        name = self._new_amendment(actor, **kw)
        self.assertEqual(self._row(name).status, "Pending Approval", "fixture: waits for approval")
        return name

    def _approved(self, actor=None, **kw):
        name = self._new_amendment(actor, **kw)
        if self._row(name).status == "Pending Approval":
            frappe.get_doc(DT, name).approve_amendment("fixture approval")
        self.assertEqual(self._row(name).status, "Approved", "fixture: approved")
        return name

    def _rejected(self):
        name = self._pending()
        frappe.get_doc(DT, name).reject_amendment("stored rejection")
        self.assertEqual(self._row(name).status, "Rejected")
        return name

    def _applied(self):
        name = self._approved()
        frappe.get_doc(DT, name).apply_amendment()
        self.assertEqual(self._row(name).status, "Applied")
        return name

    def _cancelled(self):
        """Cancelled by the real conflict flow: approving a newer request cancels an older future-dated
        approved one of the same member."""
        actor = self._new_actor()
        old = self._approved(actor, days=20)
        newer = self._pending(actor)
        frappe.get_doc(DT, newer).approve_amendment("newer wins")
        self.assertEqual(self._row(old).status, "Cancelled")
        return old

    def _row(self, name):
        frappe.clear_document_cache(DT, name)
        return frappe.get_doc(DT, name)

    def _state(self, name):
        """The stored request plus the rates of ITS member (read from the row, not from a fixture)."""
        frappe.clear_document_cache(DT, name)
        row = frappe.db.get_value(DT, name, "*", as_dict=True)
        return {
            "row": {k: v for k, v in row.items() if k not in ("modified", "modified_by")},
            "rates": self._rates(row.member),
        }

    def _rates(self, member_name):
        return (
            float(frappe.db.get_value("Membership Dues Schedule", self._schedule_name(member_name), "dues_rate")),
            float(frappe.db.get_value("Member", member_name, "dues_rate")),
        )

    # ----- the real entry point ------------------------------------------

    def _payload(self, docname, **posted):
        frappe.clear_document_cache(DT, docname)
        with self.set_user("Administrator"):
            payload = json.loads(frappe.as_json(frappe.get_doc(DT, docname).as_dict()))
        payload.update(posted)
        return payload

    def _post(self, user, method, docs, args=None):
        """frappe.handler.run_doc_method as a POSTed form; returns (result, exception)."""
        form = frappe._dict(method=method, docs=json.dumps(docs))
        if args is not None:
            form["args"] = json.dumps(args)
        previous = (
            frappe.session.user,
            getattr(frappe.local, "form_dict", None),
            getattr(frappe.local, "request", None),
        )
        try:
            frappe.set_user(user)
            frappe.local.request = Request(EnvironBuilder(method="POST", path="/").get_environ())  # Mock justified: request plumbing, not the permission boundary
            frappe.local.form_dict = form  # Mock justified: request plumbing, not the permission boundary
            frappe.local.response = frappe._dict(docs=[])  # Mock justified: request plumbing, not the permission boundary
            frappe.handler.execute_cmd("frappe.handler.run_doc_method")
            return frappe.local.response.get("message"), None
        except Exception as exc:
            return None, exc
        finally:
            frappe.set_user(previous[0])
            frappe.local.form_dict = previous[1]  # Mock justified: request plumbing, not the permission boundary
            frappe.local.request = previous[2]  # Mock justified: request plumbing, not the permission boundary

    # ----- the stored status decides -------------------------------------

    def test_pending_request_posted_as_approved_is_not_applied(self):
        actor = self._new_actor()
        name = self._pending(actor)
        before = self._state(name)
        result, exc = self._post(
            actor.user, "apply_amendment", self._payload(name, status="Approved", effective_date=today())
        )
        self.assertIsNone(exc, f"answered, not raised: {exc!r}")
        self.assertEqual(self._state(name), before)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["message"], "Amendment not approved")

    def test_closed_requests_posted_as_approved_are_not_applied(self):
        for label, make in (
            ("Rejected", self._rejected),
            ("Cancelled", self._cancelled),
            ("Applied", self._applied),
        ):
            with self.subTest(stored=label):
                name = make()
                before = self._state(name)
                result, exc = self._post(
                    "Administrator",
                    "apply_amendment",
                    self._payload(name, status="Approved", requested_amount=POSTED_AMOUNT),
                )
                self.assertIsNone(exc, repr(exc))
                self.assertEqual(self._state(name), before)
                self.assertEqual(result["message"], "Amendment not approved")

    # ----- stored values are applied -------------------------------------

    def test_stored_amount_is_applied_not_the_posted_one(self):
        name = self._approved()
        result, exc = self._post(
            "Administrator", "apply_amendment", self._payload(name, requested_amount=POSTED_AMOUNT)
        )
        self.assertIsNone(exc, repr(exc))
        self.assertEqual(result["status"], "success", result)
        state = self._state(name)
        self.assertEqual(state["row"]["status"], "Applied")
        self.assertEqual(float(state["row"]["requested_amount"]), OK_AMOUNT)
        self.assertEqual(state["rates"], (OK_AMOUNT, OK_AMOUNT))

    def test_posted_free_text_and_approver_fields_are_not_stored(self):
        name = self._approved()
        before = self._state(name)["row"]
        posted_values = {
            "reason": "posted reason",
            "internal_notes": "posted notes",
            "rejection_reason": "posted rejection",
            "approved_by": POSTED_USER,
            "approved_date": "2001-01-01 00:00:00",
            "requested_by": POSTED_USER,
        }
        result, exc = self._post("Administrator", "apply_amendment", self._payload(name, **posted_values))
        self.assertIsNone(exc, repr(exc))
        self.assertEqual(result["status"], "success", result)
        after = self._state(name)["row"]
        for field in posted_values:
            self.assertEqual(after[field], before[field], field)

    def test_posted_membership_and_schedule_are_not_used(self):
        actor = self._new_actor()
        name = self._approved(actor)
        other_member = self._new_actor()
        result, exc = self._post(
            "Administrator",
            "apply_amendment",
            self._payload(
                name,
                membership=other_member.membership.name,
                current_dues_schedule=self._schedule_name(other_member.member.name),
            ),
        )
        self.assertIsNone(exc, repr(exc))
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(self._rates(other_member.member.name), (BASE_RATE, BASE_RATE))
        self.assertEqual(self._rates(actor.member.name), (OK_AMOUNT, OK_AMOUNT))

    # ----- the stored effective date decides -----------------------------

    def test_future_dated_request_is_scheduled_not_applied_whatever_is_posted(self):
        for label, posted in (
            ("force flag", {"_force_apply": 1}),
            ("earlier date", {"effective_date": add_days(today(), -1)}),
            ("today", {"effective_date": today()}),
        ):
            with self.subTest(posted=label):
                name = self._approved(days=20)
                before = self._state(name)
                result, exc = self._post("Administrator", "apply_amendment", self._payload(name, **posted))
                self.assertIsNone(exc, repr(exc))
                self.assertEqual(self._state(name), before)
                self.assertEqual(result["status"], "warning", result)
                self.assertEqual(result["message"], "Amendment scheduled for future date")

    # ----- approve / reject decide on the stored status -------------------

    def test_rejected_request_posted_as_pending_cannot_be_approved(self):
        name = self._rejected()
        before = self._state(name)
        _, exc = self._post(
            self.staff, "approve_amendment", self._payload(name, status="Pending Approval"),
            args={"approval_notes": "n"},
        )
        self.assertIsInstance(exc, frappe.ValidationError, repr(exc))
        self.assertIn("Only pending amendments can be approved", str(exc))
        self.assertEqual(self._state(name), before)

    def test_approved_request_is_not_approved_again(self):
        name = self._approved()
        before = self._state(name)
        _, exc = self._post(self.staff, "approve_amendment", self._payload(name, status="Pending Approval"))
        self.assertEqual(self._state(name), before, "approver and date unchanged")
        self.assertIsInstance(exc, frappe.ValidationError, repr(exc))

    def test_approved_request_posted_as_pending_cannot_be_rejected(self):
        name = self._approved()
        before = self._state(name)
        _, exc = self._post(
            self.staff, "reject_amendment", self._payload(name, status="Pending Approval"),
            args={"rejection_reason": "r"},
        )
        self.assertEqual(self._state(name), before)
        self.assertIsInstance(exc, frappe.ValidationError, repr(exc))
        self.assertIn("Only pending amendments can be rejected", str(exc))

    def test_approve_does_not_store_posted_fields(self):
        name = self._pending()
        _, exc = self._post(
            self.staff,
            "approve_amendment",
            self._payload(name, requested_amount=POSTED_AMOUNT, reason="posted reason", approved_by=POSTED_USER),
            args={"approval_notes": "ok"},
        )
        self.assertIsNone(exc, repr(exc))
        row = self._state(name)["row"]
        self.assertEqual(row["status"], "Approved")
        self.assertEqual(row["approved_by"], self.staff)
        self.assertEqual(float(row["requested_amount"]), OK_AMOUNT)
        self.assertEqual(row["reason"], "stored reason")

    def test_reject_does_not_store_posted_fields(self):
        name = self._pending()
        _, exc = self._post(
            self.staff,
            "reject_amendment",
            self._payload(name, requested_amount=POSTED_AMOUNT, reason="posted reason"),
            args={"rejection_reason": "no"},
        )
        self.assertIsNone(exc, repr(exc))
        row = self._state(name)["row"]
        self.assertEqual(row["status"], "Rejected")
        self.assertEqual(row["rejection_reason"], "no")
        self.assertEqual(float(row["requested_amount"]), OK_AMOUNT)
        self.assertEqual(row["reason"], "stored reason")

    # ----- ownership is the stored member's ------------------------------

    def test_ownership_is_tested_on_the_stored_member(self):
        """The ownership test uses the stored request's member, not the member in the posted form."""
        name = self._approved(self.other)
        frappe.share.add(DT, name, user=self.owner.user, read=1, flags={"ignore_share_permission": True})
        before = self._state(name)
        result, exc = self._post(
            self.owner.user, "apply_amendment", self._payload(name, member=self.owner.member.name)
        )
        self.assertEqual(self._state(name), before)
        self.assertIsNotNone(exc, f"a request of another member must be refused, got {result}")
        self.assertIn("only perform this operation on your own data", str(exc))

    def test_control_owner_passes_the_ownership_test_for_the_stored_member(self):
        name = self._approved(self.owner)
        _, exc = self._post(self.owner.user, "apply_amendment", self._payload(name))
        self.assertNotIn("own data", str(exc), "the ownership test admits the owner of the stored request")

    # ----- requests that do not exist ------------------------------------

    def test_a_request_that_is_not_stored_cannot_be_acted_on(self):
        for method, status, args in (
            ("apply_amendment", "Approved", ()),
            ("approve_amendment", "Pending Approval", ("n",)),
            ("reject_amendment", "Pending Approval", ("r",)),
        ):
            with self.subTest(method=method):
                actor = self._new_actor()
                unsaved = frappe.new_doc(DT)
                unsaved.update(
                    {
                        "member": actor.member.name,
                        "membership": actor.membership.name,
                        "amendment_type": "Fee Change",
                        "requested_amount": POSTED_AMOUNT,
                        "reason": "unsaved",
                        "status": status,
                        "effective_date": today(),
                    }
                )
                rows = frappe.db.count(DT)
                with self.assertRaises(frappe.DoesNotExistError):
                    getattr(unsaved, method)(*args)
                self.assertEqual(frappe.db.count(DT), rows)
                self.assertEqual(self._rates(actor.member.name), (BASE_RATE, BASE_RATE))

    def test_unknown_and_forbidden_names_are_refused_alike(self):
        """Frappe's own refusal for the posted name; this change must not open either door."""
        name = self._approved(self.other)
        errors_before = frappe.db.count("Error Log")
        for label, posted_name in (("forbidden", name), ("unknown", f"{name}-none")):
            with self.subTest(name=label):
                result, exc = self._post(
                    self.owner.user, "apply_amendment", self._payload(name, name=posted_name)
                )
                self.assertIsNone(result)
                self.assertIsInstance(exc, frappe.PermissionError | frappe.DoesNotExistError, repr(exc))
        self.assertEqual(frappe.db.count("Error Log"), errors_before)
        self.assertEqual(self._rates(self.other.member.name), (BASE_RATE, BASE_RATE))

    # ----- a stale form is refused ---------------------------------------

    def test_stale_form_is_refused(self):
        name = self._pending()
        stale = self._payload(name)
        frappe.db.set_value(DT, name, "internal_notes", "edited elsewhere", update_modified=False)
        frappe.db.set_value(DT, name, "modified", "2099-01-01 10:00:00", update_modified=False)
        before = self._state(name)
        _, exc = self._post(self.staff, "approve_amendment", stale, args={"approval_notes": "n"})
        self.assertEqual(self._state(name), before)
        self.assertIsInstance(exc, frappe.TimestampMismatchError, repr(exc))

    # ----- controls: legitimate use keeps working ------------------------

    def test_control_administrator_applies_an_approved_request_from_the_form(self):
        name = self._approved()
        result, exc = self._post("Administrator", "apply_amendment", self._payload(name))
        self.assertIsNone(exc, repr(exc))
        self.assertEqual(result["status"], "success", result)
        state = self._state(name)
        self.assertEqual(state["row"]["status"], "Applied")
        self.assertEqual(state["rates"], (OK_AMOUNT, OK_AMOUNT))
        self.assertEqual(frappe.local.response.docs[-1].status, "Applied", "the form gets the stored state back")

    def test_control_approve_then_reject_flows_from_the_form(self):
        first = self._pending()
        _, exc = self._post(self.staff, "approve_amendment", self._payload(first), args={"approval_notes": "ok"})
        self.assertIsNone(exc, repr(exc))
        self.assertEqual(self._state(first)["row"]["status"], "Approved")
        self.assertEqual(frappe.local.response.docs[-1].status, "Approved")
        second = self._pending()
        _, exc = self._post(self.staff, "reject_amendment", self._payload(second), args={"rejection_reason": "no"})
        self.assertIsNone(exc, repr(exc))
        self.assertEqual(self._state(second)["row"]["status"], "Rejected")

    def test_control_scheduled_job_applies_a_due_request(self):
        from verenigingen.verenigingen.doctype.contribution_amendment_request.contribution_amendment_request import (
            process_pending_amendments,
        )

        name = self._approved()
        process_pending_amendments()
        state = self._state(name)
        self.assertEqual(state["row"]["status"], "Applied")
        self.assertEqual(state["rates"], (OK_AMOUNT, OK_AMOUNT))

    def test_control_service_force_flag_still_applies_a_future_request(self):
        from verenigingen.services.approval import ContributionAmendmentApprovalService

        name = self._approved(days=20)
        doc = frappe.get_doc(DT, name)
        with server_context(AMENDMENT_FORCE_APPLY):
            result = ContributionAmendmentApprovalService(doc).apply_amendment()
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(self._state(name)["row"]["status"], "Applied")

    def test_control_server_side_caller_sees_the_result_on_its_own_object(self):
        name = self._approved()
        doc = frappe.get_doc(DT, name)
        result = doc.apply_amendment()
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(doc.status, "Applied")
