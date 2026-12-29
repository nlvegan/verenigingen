"""Whitelisted form actions decide on, and write from, the STORED row.

The desk form calls these methods through ``frappe.handler.run_doc_method(docs=<the form's
document>)``: Frappe builds the document from the posted JSON and runs the method on it. These tests
drive exactly that entry point (``PostedFormMixin._post``, a POST-shaped ``execute_cmd``) and assert
that state gates and written values come from the stored row, while explicit method arguments stay
the client's input.

Covered: MijnRood Sync Event approve / reject / ignore_event / approve_and_apply, MijnRood Sync
Settings populate_default_status_mapping / populate_default_role_mapping / first_time_setup,
Expulsion Report Entry reverse_expulsion, Donation Campaign create_project and Ponto Settings
refresh_user_info, and Periodic Donation Agreement cancel_agreement.

PROBE SHORTCUTS: the closed event states come from the real actions (reject, ignore_event, approve,
approve_and_apply on a reference-only table). The Ponto reply and the governance mail service are
faked at the network / mail boundary (no outbound call). Donation Campaign needs the site's donation
company, as the controller's own tests do.
"""

import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import now_datetime, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin
from verenigingen.tests.fixtures.posted_form_mixin import PostedFormMixin
from verenigingen.tests.fixtures.singleton_backup import singleton_snapshot

EVENT = "MijnRood Sync Event"
MR_SETTINGS = "MijnRood Sync Settings"
EXPULSION = "Expulsion Report Entry"
CAMPAIGN = "Donation Campaign"
PONTO = "Ponto Settings"
AGREEMENT = "Periodic Donation Agreement"
PONTO_CLIENT = "verenigingen.verenigingen_payments.ponto.core.ponto_client.PontoClient"
EXPULSION_MAIL = (
    "verenigingen.verenigingen.doctype.expulsion_report_entry.expulsion_report_entry.get_email_service"
)
POSTED = "posted value"


class _StoredRowBase(PostedFormMixin, MemberOwnershipProbeMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.staff = self._staff_user("G10staff")

    def _stored(self, dt, name, fields):
        frappe.clear_document_cache(dt, name)
        return frappe.db.get_value(dt, name, list(fields), as_dict=True)

    def _unsaved_payload(self, doctype, **values):
        return {"doctype": doctype, "__islocal": 1, "__unsaved": 1, **values}


class TestSyncEventActionsUseStoredRow(_StoredRowBase):
    POSTED_DT = EVENT
    ACTIONS = {
        "approve": "Approved",
        "reject": "Rejected",
        "ignore_event": "Ignored",
        "approve_and_apply": "Applied",
    }
    WATCHED = (
        "status",
        "review_notes",
        "change_summary",
        "new_data",
        "linked_member",
        "reviewed_by",
        "reviewed_at",
        "applied_at",
        "error_message",
    )

    def _make_pending_reference_event(self):
        """A Pending event on a reference-only MijnRood table: applying it touches no member data."""
        event = frappe.get_doc(
            {
                "doctype": EVENT,
                "event_type": "Changed",
                "status": "Pending",
                "mijnrood_table": "admin_support_member",
                "mijnrood_row_id": 990000 + frappe.db.count(EVENT),
                "detected_at": now_datetime(),
                "sync_run_id": "stored-row-test",
                "new_data": json.dumps({"first_name": "Stored"}),
                "change_summary": "stored summary",
                "review_notes": "stored notes",
            }
        )
        event.insert(ignore_permissions=True)
        self.track_doc(EVENT, event.name)
        return event.name

    def _in_state(self, state):
        name = self._make_pending_reference_event()
        doc = frappe.get_doc(EVENT, name)
        if state == "Rejected":
            doc.reject()
        elif state == "Ignored":
            doc.ignore_event()
        elif state == "Approved":
            doc.approve()
        elif state == "Applied":
            self.assertTrue(doc.approve_and_apply()["success"], "fixture: applied through the real action")
        self.assertEqual(self._stored(EVENT, name, ["status"]).status, state if state != "Pending" else "Pending")
        return name

    def _tampered(self, name, **extra):
        member = self.create_test_member()
        return self._payload(
            name,
            review_notes=POSTED,
            change_summary=POSTED,
            new_data=json.dumps({"first_name": POSTED}),
            linked_member=member.name,
            **extra,
        )

    def test_a_closed_event_is_not_reopened_by_a_posted_pending_status(self):
        for method in self.ACTIONS:
            for state in ("Approved", "Rejected", "Ignored", "Applied"):
                with self.subTest(method=method, stored=state):
                    name = self._in_state(state)
                    before = self._stored(EVENT, name, self.WATCHED)
                    _result, exc = self._post(
                        self.staff, method, self._tampered(name, status="Pending", applied_at=None)
                    )
                    self.assertIsInstance(exc, frappe.ValidationError, repr(exc))
                    self.assertEqual(self._stored(EVENT, name, self.WATCHED), before)

    def test_a_pending_event_changes_state_and_keeps_its_stored_values(self):
        for method, new_status in self.ACTIONS.items():
            with self.subTest(method=method):
                name = self._make_pending_reference_event()
                before = self._stored(EVENT, name, self.WATCHED)
                _result, exc = self._post(self.staff, method, self._tampered(name))
                self.assertIsNone(exc, repr(exc))
                after = self._stored(EVENT, name, self.WATCHED)
                self.assertEqual(after.status, new_status)
                self.assertEqual(after.reviewed_by, self.staff)
                for field in ("review_notes", "change_summary", "new_data", "linked_member"):
                    self.assertEqual(after[field], before[field], field)

    def test_the_form_gets_the_stored_event_back_with_the_new_state(self):
        for method, new_status in self.ACTIONS.items():
            with self.subTest(method=method):
                name = self._make_pending_reference_event()
                _result, exc = self._post(self.staff, method, self._tampered(name))
                self.assertIsNone(exc, repr(exc))
                returned = self.posted_docs[0]
                stored = self._stored(EVENT, name, ["modified", "review_notes", "new_data", "linked_member"])
                self.assertEqual(returned.status, new_status)
                self.assertEqual(returned.reviewed_by, self.staff)
                self.assertEqual(str(returned.modified), str(stored.modified))
                for field in ("review_notes", "new_data", "linked_member"):
                    self.assertEqual(returned.get(field), stored[field], field)

    def test_an_unsaved_event_is_refused_and_nothing_is_created(self):
        for method in self.ACTIONS:
            with self.subTest(method=method):
                count = frappe.db.count(EVENT)
                payload = self._unsaved_payload(
                    EVENT,
                    status="Pending",
                    event_type="Changed",
                    mijnrood_table="admin_support_member",
                    mijnrood_row_id=1,
                    detected_at=str(now_datetime()),
                    sync_run_id="unsaved",
                )
                _result, exc = self._post(self.staff, method, payload)
                self.assertIsInstance(exc, frappe.DoesNotExistError, repr(exc))
                self.assertEqual(frappe.db.count(EVENT), count)

    def test_a_posted_new_flag_does_not_make_a_stored_event_actable(self):
        """The helper's own refusal: a document that claims to be new is refused even though a row of
        that name is stored (a load by name alone would have accepted it)."""
        for method in self.ACTIONS:
            with self.subTest(method=method):
                name = self._make_pending_reference_event()
                before = self._stored(EVENT, name, self.WATCHED)
                _result, exc = self._post(self.staff, method, self._payload(name, __islocal=1))
                self.assertIsInstance(exc, frappe.DoesNotExistError, repr(exc))
                self.assertEqual(self._stored(EVENT, name, self.WATCHED), before)

    def test_apply_event_still_refuses_what_is_not_stored_as_approved(self):
        """Control: apply_event already re-reads the stored status in its service."""
        name = self._make_pending_reference_event()
        before = self._stored(EVENT, name, self.WATCHED)
        result, exc = self._post(self.staff, "apply_event", self._payload(name, status="Approved"))
        self.assertTrue(exc is not None or not (result or {}).get("success"), (result, exc))
        self.assertEqual(self._stored(EVENT, name, self.WATCHED), before)


class TestSyncSettingsActionsUseStoredTables(_StoredRowBase):
    POSTED_DT = MR_SETTINGS
    STATUS_ROW = {"mijnrood_status_id": 1, "label": "Stored", "membership_type_string": "Stored"}
    ROLE_ROW = {"mijnrood_role": "ROLE_ADMIN", "label": "Stored"}

    def _make_stored_tables(self, status_rows=(), role_rows=()):
        settings = frappe.get_single(MR_SETTINGS)
        settings.set("status_mapping", [])
        settings.set("role_mapping", [])
        for row in status_rows:
            settings.append("status_mapping", row)
        for row in role_rows:
            settings.append("role_mapping", row)
        settings.save(ignore_permissions=True)

    def _stored_tables(self):
        frappe.clear_document_cache(MR_SETTINGS, MR_SETTINGS)
        settings = frappe.get_single(MR_SETTINGS)
        return (
            [(r.mijnrood_status_id, r.label) for r in settings.status_mapping],
            [(r.mijnrood_role, r.label) for r in settings.role_mapping],
        )

    def _posted_empty(self):
        return self._payload(MR_SETTINGS, status_mapping=[], role_mapping=[])

    def test_stored_tables_are_not_replaced_by_a_posted_empty_table(self):
        for method in ("populate_default_status_mapping", "populate_default_role_mapping"):
            with self.subTest(method=method), singleton_snapshot(MR_SETTINGS):
                self._make_stored_tables([self.STATUS_ROW], [self.ROLE_ROW])
                before = self._stored_tables()
                _result, exc = self._post(self.staff, method, self._posted_empty())
                self.assertIsInstance(exc, frappe.ValidationError, repr(exc))
                self.assertEqual(self._stored_tables(), before)

    def test_first_time_setup_skips_what_is_stored_whatever_is_posted(self):
        with singleton_snapshot(MR_SETTINGS):
            self._make_stored_tables([self.STATUS_ROW], [self.ROLE_ROW])
            before = self._stored_tables()
            result, exc = self._post(self.staff, "first_time_setup", self._posted_empty())
            self.assertIsNone(exc, repr(exc))
            self.assertNotIn("sections_populated", result)
            self.assertEqual(self._stored_tables(), before)

    def test_an_empty_stored_table_is_filled_and_other_posted_values_are_not_kept(self):
        from verenigingen.mijnrood_sync.field_mapping import _DEFAULT_STATUS_ID_MAP

        with singleton_snapshot(MR_SETTINGS):
            self._make_stored_tables()
            stored_port = frappe.db.get_single_value(MR_SETTINGS, "ssh_port")
            posted = self._payload(MR_SETTINGS, status_mapping=[], ssh_port=(stored_port or 22) + 1)
            result, exc = self._post(self.staff, "populate_default_status_mapping", posted)
            self.assertIsNone(exc, repr(exc))
            self.assertTrue(result["success"])
            self.assertEqual(len(self._stored_tables()[0]), len(_DEFAULT_STATUS_ID_MAP))
            self.assertEqual(frappe.db.get_single_value(MR_SETTINGS, "ssh_port"), stored_port)
            self.assertEqual(len(self.posted_docs[0].status_mapping), len(_DEFAULT_STATUS_ID_MAP))

    def test_an_empty_stored_role_table_is_filled(self):
        with singleton_snapshot(MR_SETTINGS):
            self._make_stored_tables()
            result, exc = self._post(self.staff, "populate_default_role_mapping", self._posted_empty())
            self.assertIsNone(exc, repr(exc))
            self.assertTrue(result["success"])
            self.assertIn("ROLE_ADMIN", [role for role, _label in self._stored_tables()[1]])


class TestExpulsionReversalUsesStoredEntry(_StoredRowBase):
    POSTED_DT = EXPULSION
    WATCHED = ("status", "reversal_date", "reversal_reason", "under_appeal", "documentation", "expulsion_type")

    def setUp(self):
        super().setUp()
        self.mail = MagicMock()  # Mock justified: mail boundary, no real mail
        patcher = patch(EXPULSION_MAIL, return_value=self.mail)  # Mock justified: mail boundary, no real mail
        patcher.start()
        self.addCleanup(patcher.stop)
        self.member = self.create_test_member()

    def _entry(self, reversed_already=False):
        doc = frappe.get_doc(
            {
                "doctype": EXPULSION,
                "member_name": self.member.full_name,
                "member_id": self.member.name,
                "expulsion_date": today(),
                "expulsion_type": "Policy Violation",
                "status": "Active",
                "under_appeal": 1,
                "initiated_by": "Administrator",
                "approved_by": "Administrator",
                "documentation": "<p>stored documentation</p>",
            }
        )
        doc.insert()
        self.track_doc(EXPULSION, doc.name)
        if reversed_already:
            doc.reverse_expulsion("stored reason")
        self.mail.reset_mock()  # the fixture's own notifications are not under test
        return doc.name

    def test_a_reversed_entry_is_not_reversed_again_by_a_posted_active_status(self):
        name = self._entry(reversed_already=True)
        before = self._stored(EXPULSION, name, self.WATCHED)
        posted = self._payload(
            name, status="Active", reversal_reason=POSTED, under_appeal=1, documentation="<p>posted</p>"
        )
        _result, exc = self._post(self.staff, "reverse_expulsion", posted, args={"reversal_reason": "again"})
        self.assertIsInstance(exc, frappe.ValidationError, repr(exc))
        self.assertEqual(self._stored(EXPULSION, name, self.WATCHED), before)
        self.assertEqual(self.mail.mock_calls, [], "no second governance notification")

    def test_an_active_entry_is_reversed_with_the_argument_and_its_stored_values(self):
        name = self._entry()
        before = self._stored(EXPULSION, name, self.WATCHED)
        posted = self._payload(
            name, documentation="<p>posted</p>", expulsion_type="Disciplinary Action", reversal_reason=POSTED
        )
        result, exc = self._post(self.staff, "reverse_expulsion", posted, args={"reversal_reason": "argument"})
        self.assertIsNone(exc, repr(exc))
        self.assertTrue(result)
        after = self._stored(EXPULSION, name, self.WATCHED)
        self.assertEqual((after.status, after.reversal_reason, after.under_appeal), ("Reversed", "argument", 0))
        self.assertEqual(after.documentation, before.documentation)
        self.assertEqual(after.expulsion_type, before.expulsion_type)
        self.assertEqual(self.mail.send_simple_email.call_count, 1)
        returned = self.posted_docs[0]
        self.assertEqual((returned.status, returned.reversal_reason), ("Reversed", "argument"))
        self.assertEqual(returned.documentation, before.documentation)

    def test_an_unsaved_entry_is_refused_and_nothing_is_created(self):
        count = frappe.db.count(EXPULSION)
        payload = self._unsaved_payload(
            EXPULSION,
            member_name=self.member.full_name,
            member_id=self.member.name,
            expulsion_date=today(),
            expulsion_type="Policy Violation",
            status="Active",
            initiated_by="Administrator",
            approved_by="Administrator",
            documentation="<p>x</p>",
        )
        _result, exc = self._post(self.staff, "reverse_expulsion", payload, args={"reversal_reason": "r"})
        self.assertIsInstance(exc, frappe.DoesNotExistError, repr(exc))
        self.assertEqual(frappe.db.count(EXPULSION), count)
        self.assertEqual(self.mail.mock_calls, [])


class TestCampaignProjectUsesStoredLink(_StoredRowBase):
    """Run as Administrator: another caller is refused earlier, for a reason this change leaves alone."""

    POSTED_DT = CAMPAIGN

    def _campaign(self):
        campaign = frappe.new_doc(CAMPAIGN)
        campaign.campaign_name = f"Stored {frappe.generate_hash()[:8]}"
        campaign.campaign_type = "Project Funding"
        campaign.status = "Active"
        campaign.start_date = today()
        campaign.insert()
        self.track_doc(CAMPAIGN, campaign.name)
        return campaign.name

    def _project_name(self):
        return f"Stored project {frappe.generate_hash()[:8]}"

    def test_a_stored_project_link_is_not_replaced_by_a_posted_empty_link(self):
        name = self._campaign()
        project = frappe.get_doc(CAMPAIGN, name).create_project(self._project_name())
        self.track_doc("Project", project.name)
        projects = frappe.db.count("Project")
        _result, exc = self._post(
            "Administrator", "create_project", self._payload(name, project=None), args={"project_name": self._project_name()}
        )
        self.assertIsInstance(exc, frappe.ValidationError, repr(exc))
        self.assertEqual(self._stored(CAMPAIGN, name, ["project"]).project, project.name)
        self.assertEqual(frappe.db.count("Project"), projects)

    def test_an_unlinked_campaign_gets_one_project_named_by_the_argument(self):
        name = self._campaign()
        project_name = self._project_name()
        result, exc = self._post(
            "Administrator",
            "create_project",
            self._payload(name, campaign_name=POSTED),
            args={"project_name": project_name},
        )
        self.assertIsNone(exc, repr(exc))
        self.track_doc("Project", result.name)
        stored = self._stored(CAMPAIGN, name, ["project", "campaign_name"])
        self.assertEqual(stored.project, result.name)
        self.assertNotEqual(stored.campaign_name, POSTED)
        self.assertEqual(frappe.db.get_value("Project", stored.project, "project_name"), project_name)
        self.assertEqual(self.posted_docs[0].project, stored.project)

    def test_an_unsaved_campaign_is_refused_and_no_project_is_created(self):
        projects = frappe.db.count("Project")
        payload = self._unsaved_payload(CAMPAIGN, campaign_name="Unsaved", start_date=today())
        _result, exc = self._post("Administrator", "create_project", payload)
        self.assertIsInstance(exc, frappe.DoesNotExistError, repr(exc))
        self.assertEqual(frappe.db.count("Project"), projects)


class TestPontoUserInfoFallsBackToStoredOrganization(_StoredRowBase):
    POSTED_DT = PONTO
    STORED_ORG = "stored-organization"

    def _refresh(self, reply, **posted):
        client = MagicMock()  # Mock justified: Ponto network boundary, no outbound call
        client.get.return_value = reply
        client._use_mtls = True
        with patch(PONTO_CLIENT, return_value=client):  # Mock justified: Ponto network boundary, no outbound call
            outcome = self._post(self.staff, "refresh_user_info", self._payload(PONTO, **posted))
        return outcome

    def test_a_reply_without_an_organization_id_keeps_the_stored_one(self):
        with singleton_snapshot(PONTO):
            frappe.db.set_single_value(PONTO, "organization_id", self.STORED_ORG)
            result, exc = self._refresh({"name": "Org"}, organization_id=POSTED)
            self.assertIsNone(exc, repr(exc))
            self.assertEqual(frappe.db.get_single_value(PONTO, "organization_id"), self.STORED_ORG)
            self.assertEqual(result["organization_id"], self.STORED_ORG)
            self.assertEqual(self.posted_docs[0].organization_id, self.STORED_ORG)

    def test_a_reply_with_an_organization_id_replaces_it(self):
        with singleton_snapshot(PONTO):
            frappe.db.set_single_value(PONTO, "organization_id", self.STORED_ORG)
            result, exc = self._refresh({"name": "Org", "sub": "from-ponto"}, organization_id=POSTED)
            self.assertIsNone(exc, repr(exc))
            self.assertEqual(frappe.db.get_single_value(PONTO, "organization_id"), "from-ponto")
            self.assertEqual(frappe.db.get_single_value(PONTO, "organization_name"), "Org")
            self.assertEqual(self.posted_docs[0].organization_name, "Org")


class TestAgreementCancellationUsesStoredRow(_StoredRowBase):
    """Run as Administrator: the shipped workflow lets only System Manager cancel from Draft."""

    POSTED_DT = AGREEMENT
    WATCHED = ("status", "workflow_state", "cancellation_date", "cancellation_reason", "annual_amount")

    def _make_agreement(self):
        agreement = frappe.new_doc(AGREEMENT)
        agreement.donor = self.create_test_donor().name
        agreement.agreement_type = "Private Written"
        agreement.start_date = today()
        agreement.annual_amount = 1200
        agreement.payment_frequency = "Monthly"
        agreement.payment_method = "Bank Transfer"
        agreement.anbi_eligible = 0
        agreement.status = "Active"
        agreement.agreement_duration_years = "1 Year (Pledge - No ANBI benefits)"
        agreement.insert()
        self.track_doc(AGREEMENT, agreement.name)
        return agreement.name

    def test_a_cancelled_agreement_is_not_cancelled_again_by_a_posted_active_status(self):
        name = self._make_agreement()
        frappe.get_doc(AGREEMENT, name).cancel_agreement("stored reason")
        before = self._stored(AGREEMENT, name, self.WATCHED)
        self.assertEqual(before.status, "Cancelled")
        posted = self._payload(name, status="Active", cancellation_reason=POSTED, annual_amount=9999)
        _result, exc = self._post("Administrator", "cancel_agreement", posted, args={"reason": "again"})
        self.assertIsInstance(exc, frappe.ValidationError, repr(exc))
        self.assertIn("already cancelled", str(exc))
        self.assertEqual(self._stored(AGREEMENT, name, self.WATCHED), before)

    def test_an_active_agreement_is_cancelled_with_the_argument_and_its_stored_values(self):
        name = self._make_agreement()
        before = self._stored(AGREEMENT, name, self.WATCHED)
        posted = self._payload(name, annual_amount=9999, cancellation_reason=POSTED)
        result, exc = self._post("Administrator", "cancel_agreement", posted, args={"reason": "argument"})
        self.assertIsNone(exc, repr(exc))
        self.assertTrue(result)
        after = self._stored(AGREEMENT, name, self.WATCHED)
        self.assertEqual((after.status, after.cancellation_reason), ("Cancelled", "argument"))
        self.assertEqual(after.annual_amount, before.annual_amount)
        self.assertEqual(self.posted_docs[0].status, "Cancelled")
        self.assertEqual(self.posted_docs[0].annual_amount, before.annual_amount)

    def test_an_unsaved_agreement_is_refused_and_nothing_is_created(self):
        count = frappe.db.count(AGREEMENT)
        payload = self._unsaved_payload(AGREEMENT, status="Active", annual_amount=1)
        _result, exc = self._post("Administrator", "cancel_agreement", payload)
        self.assertIsInstance(exc, frappe.DoesNotExistError, repr(exc))
        self.assertEqual(frappe.db.count(AGREEMENT), count)
