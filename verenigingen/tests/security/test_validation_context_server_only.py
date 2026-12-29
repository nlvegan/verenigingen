"""Validation shortcuts depend on server-side context only.

Several validations skip a check (or force a value) when the server code that legitimately
needs the shortcut says so. That signal comes from a server-side context entered by code, never
from an attribute of the document being saved.

Each test saves through the five entry routes below, once as-is and once with extra
underscore-named entries in the submitted document. The outcome has to be identical (same
exception type and message, stored row unchanged), and a permitted change keeps working.
Routes (``frappe.handler.execute_cmd`` where the route is a whitelisted
method; the REST handlers are called at function level because a real request would commit):

* ``frappe.client.save``      (full document)
* ``frappe.client.set_value`` (dict form)
* ``frappe.desk.form.save.savedocs``
* REST v1 ``update_doc``      (PUT /api/resource)
* REST v2 ``update_doc``      (PUT /api/v2/document)

Stand-ins (stated, per the probe-shortcut rule): a lapsed membership and a Suspended member are
put in place with ``frappe.db.set_value`` instead of the lapse/suspension flows; the dues-schedule
and board-seat fixtures come from the factory (``create_test_membership``,
``create_test_board_member``).
"""

import json
from contextlib import contextmanager

import frappe
from frappe.api import v1 as api_v1, v2 as api_v2
from frappe.utils import add_days, getdate, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin

OWN_ACTION = "can only be set by its own action"
FEE_REFUSAL = "permission to override membership fees"
ROUTES = ("client_save", "client_set_value", "savedocs", "rest_v1", "rest_v2")


@contextmanager
def _ctx_form(**form):
    previous = frappe.local.form_dict
    # Mock justified: execution context - the request form a whitelisted method reads, restored below
    frappe.local.form_dict = frappe._dict(form)
    try:
        yield
    finally:
        # Mock justified: execution context - restoring the form saved above
        frappe.local.form_dict = previous


def _ctx_send(route, doctype, name, changes):
    """One request-shaped update of ``doctype/name`` with ``changes`` on the given route."""
    changes = dict(changes)
    stored = frappe.get_doc(doctype, name).as_dict()
    stored.update(changes)
    if route == "client_save":
        with _ctx_form(doc=json.dumps(stored, default=str)):
            return frappe.handler.execute_cmd("frappe.client.save")
    if route == "client_set_value":
        with _ctx_form(doctype=doctype, name=name, fieldname=json.dumps(changes, default=str)):
            return frappe.handler.execute_cmd("frappe.client.set_value")
    if route == "savedocs":
        with _ctx_form(doc=json.dumps(stored, default=str), action="Save"):
            return frappe.handler.execute_cmd("frappe.desk.form.save.savedocs")
    if route == "rest_v1":
        with _ctx_form(data=json.dumps(changes, default=str)):
            return api_v1.update_doc(doctype, name)
    with _ctx_form(**changes):
        return api_v2.update_doc(doctype, name)


def _ctx_outcome(call):
    """(exception type name, message) of a refused call, or None when it went through."""
    try:
        call()
    except Exception as error:
        return (type(error).__name__, str(error))
    return None


class ServerContextRoutesMixin(MemberOwnershipProbeMixin):
    """User fixtures and the same-outcome assertion shared by the gate tests."""

    def _ctx_member_with_schedule(self, label, with_login=True):
        """(user or None, member name, schedule name) for a member with an active membership."""
        if with_login:
            user, member = self._plain_member_linked_user(label)
        else:
            user, member = None, self.create_test_member(first_name=label)
        self.link_member_to_customer(member)
        self.create_test_membership(member_name=member.name)
        member.reload()
        schedule = self.get_active_schedule_for_member(member.name)
        return user, member.name, schedule.name

    def _ctx_chapter_with_seats(self):
        """A chapter with a Basic seat, an Admin seat and one plain member whose schedule exists."""
        chapter = self.create_test_chapter()
        basic = self.create_test_board_member(chapter.name, permissions_level="Basic", first_name="CtxBasic")
        admin = self.create_test_board_member(chapter.name, permissions_level="Admin", first_name="CtxAdmin")
        user, member, schedule = self._ctx_member_with_schedule("CtxTarget", with_login=False)
        frappe.get_doc("Chapter", chapter.name).add_member(member)
        return frappe._dict(
            chapter=chapter.name, basic=basic.user, admin=admin.user, member=member, schedule=schedule
        )

    def _ctx_staff(self, label="CtxStaff"):
        return self._staff_user(label, role="Verenigingen Staff")

    def _ctx_system_manager(self, label):
        email = f"ctx-sysmgr-{label}-{frappe.generate_hash(length=6)}@example.com"
        return self.create_test_user(email, roles=["System Manager"]).name

    def _create_ctx_approved_future_amendment(self):
        """(owner user, amendment): an Approved fee amendment whose effective date is in the future,
        belonging to a plain member (approval is a stand-in)."""
        user, member, _schedule = self._ctx_member_with_schedule("CtxAmend")
        membership = frappe.db.get_value("Membership", {"member": member, "docstatus": 1}, "name")
        amendment = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "membership": membership,
                "member": member,
                "amendment_type": "Fee Change",
                "requested_amount": 135.0,
                "reason": "ctx amendment",
                "effective_date": add_days(today(), 30),
                "status": "Draft",
            }
        ).insert(ignore_permissions=True)
        self.track_doc("Contribution Amendment Request", amendment.name)
        amendment.db_set("status", "Approved")  # stand-in for the approval flow
        amendment.db_set("owner", user)  # stand-in for the member having filed it themselves
        return user, amendment

    def _ctx_row(self, doctype, name, fields):
        return frappe.db.get_value(doctype, name, fields, as_dict=True)

    def assertSameRefusal(self, user, doctype, name, changes, extra, fields, expect, routes=ROUTES):
        """Without the extra keys the save is refused (message contains ``expect``: refused by the
        check under test, not by something earlier); with them it is refused identically."""
        for route in routes:
            with self.subTest(route=route, user=user.split("@")[0][:18], keys=",".join(sorted(extra))):
                before = self._ctx_row(doctype, name, fields)
                with self.set_user(user):
                    plain = _ctx_outcome(lambda: _ctx_send(route, doctype, name, changes))
                    with_extra = _ctx_outcome(lambda: _ctx_send(route, doctype, name, {**changes, **extra}))
                self.assertIsNotNone(plain, "control: the save is refused without the extra keys")
                self.assertIn(expect, plain[1], "control: refused by the check under test")
                self.assertEqual(with_extra, plain, "the extra keys changed the outcome")
                self.assertEqual(self._ctx_row(doctype, name, fields), before, "the stored row changed")


def _ctx_assert_row_kept(test, user, doctype, name, extra, fields):
    """A payload carrying only extra keys (no field change) leaves the stored row as it was."""
    for route in ROUTES:
        with test.subTest(route=route, keys=",".join(sorted(extra))):
            before = test._ctx_row(doctype, name, fields)
            with test.set_user(user):
                outcome = _ctx_outcome(lambda: _ctx_send(route, doctype, name, dict(extra)))
            test.assertIsNone(outcome, "a save with no field change is an ordinary no-op save")
            test.assertEqual(test._ctx_row(doctype, name, fields), before)


class TestMemberValidationContextIsServerOnly(ServerContextRoutesMixin, EnhancedTestCase):
    STATUS_KEYS = {"_termination_in_progress": 1, "_termination_final_status": "Deceased"}
    FEE_KEYS = ({"_system_update": 1}, {"_csv_import": 1}, {"_system_update": 1, "_csv_import": 1})

    def test_status_write_ignores_document_attributes(self):
        user, member, _schedule = self._ctx_member_with_schedule("CtxStatus")
        self.assertSameRefusal(
            user, "Member", member, {"status": "Deceased"}, self.STATUS_KEYS, ["status", "member_end_date"], OWN_ACTION
        )

    def test_suspended_status_is_kept_when_document_attributes_are_present(self):
        user, member, _schedule = self._ctx_member_with_schedule("CtxSuspended")
        frappe.db.set_value("Member", member, "status", "Suspended")  # stand-in for the suspension flow
        keys = {"_termination_in_progress": 1, "_termination_final_status": "Active"}
        self.assertSameRefusal(user, "Member", member, {"status": "Active"}, keys, ["status"], OWN_ACTION)

    def test_status_write_ignores_document_attributes_for_a_chapter_record(self):
        seats = self._ctx_chapter_with_seats()
        self.assertSameRefusal(
            seats.admin, "Member", seats.member, {"status": "Deceased"}, self.STATUS_KEYS, ["status"], OWN_ACTION
        )

    def test_an_unchanged_save_with_document_attributes_keeps_the_status(self):
        """No status change is requested: the keys must not make the save write one."""
        user, member, _schedule = self._ctx_member_with_schedule("CtxAlone")
        _ctx_assert_row_kept(self, user, "Member", member, self.STATUS_KEYS, ["status", "member_end_date"])

    def test_an_unchanged_save_with_document_attributes_keeps_a_suspended_status(self):
        user, member, _schedule = self._ctx_member_with_schedule("CtxAloneSusp")
        frappe.db.set_value("Member", member, "status", "Suspended")  # stand-in for the suspension flow
        keys = {"_termination_in_progress": 1, "_termination_final_status": "Active"}
        _ctx_assert_row_kept(self, user, "Member", member, keys, ["status"])

    def test_an_unchanged_save_with_document_attributes_keeps_the_status_for_a_chapter_record(self):
        seats = self._ctx_chapter_with_seats()
        _ctx_assert_row_kept(self, seats.admin, "Member", seats.member, self.STATUS_KEYS, ["status"])

    def test_fee_fields_ignore_document_attributes(self):
        user, member, _schedule = self._ctx_member_with_schedule("CtxFee")
        for keys in self.FEE_KEYS:
            self.assertSameRefusal(user, "Member", member, {"dues_rate": 1.5}, keys, ["dues_rate"], FEE_REFUSAL)

    def test_fee_fields_ignore_document_attributes_for_a_chapter_record(self):
        seats = self._ctx_chapter_with_seats()
        for keys in self.FEE_KEYS:
            self.assertSameRefusal(
                seats.admin, "Member", seats.member, {"dues_rate": 1.5}, keys, ["dues_rate"], FEE_REFUSAL
            )

    INERT_KEYS = {"_force_duration_update": 1, "_chapter_assignment_in_progress": 1, "_suppress_customer_messages": 1}

    def test_the_remaining_member_attribute_reads_do_not_change_the_outcome(self):
        """These three attributes only force a display recompute or silence a message; carrying them
        changes neither the refusal nor the row. (The basic seat's refusal text is not asserted: only
        that it is the same with and without the keys.)"""
        seats = self._ctx_chapter_with_seats()
        self.assertSameRefusal(
            seats.admin, "Member", seats.member, {"dues_rate": 1.5}, self.INERT_KEYS, ["dues_rate"], FEE_REFUSAL
        )
        self.assertSameRefusal(
            seats.basic, "Member", seats.member, {"dues_rate": 1.5}, self.INERT_KEYS, ["dues_rate"], ""
        )

    def test_bulk_update_fee_fields_ignore_document_attributes(self):
        user, member, _schedule = self._ctx_member_with_schedule("CtxBulk")
        before = self._ctx_row("Member", member, ["dues_rate"])
        failures = []
        for keys in ({}, {"_system_update": 1, "_csv_import": 1}):
            doc = {"doctype": "Member", "docname": member, "dues_rate": 1.5, **keys}
            with self.set_user(user), _ctx_form(docs=json.dumps([doc])):
                failed = frappe.handler.execute_cmd("frappe.client.bulk_update")["failed_docs"]
            self.assertEqual(len(failed), 1, "control: the update is refused" if not keys else "the keys opened it")
            failures.append(failed[0]["exc"].strip().splitlines()[-1])
        self.assertIn(FEE_REFUSAL, failures[0])
        self.assertEqual(failures[0], failures[1], "the extra keys changed the refusal")
        self.assertEqual(self._ctx_row("Member", member, ["dues_rate"]), before)

    def test_control_an_allowed_fee_change_is_identical_with_or_without_the_attributes(self):
        """CONTROL: the refusals above are about who is asking, not about the field."""
        staff = self._ctx_staff()
        for keys in ({}, {"_system_update": 1}):
            _user, member, _schedule = self._ctx_member_with_schedule("CtxFeeStaff", with_login=False)
            with self.set_user(staff):
                _ctx_send("client_set_value", "Member", member, {"dues_rate": 1.5, **keys})
            self.assertEqual(frappe.db.get_value("Member", member, "dues_rate"), 1.5)


class TestDuesScheduleValidationContextIsServerOnly(ServerContextRoutesMixin, EnhancedTestCase):
    FIELDS = ["status", "billing_frequency", "next_invoice_date", "notes", "dues_rate"]

    def _changes(self, schedule):
        return {"status": "Paused", "next_invoice_date": add_days(today(), 900)}

    def test_schedule_edits_ignore_document_attributes(self):
        user, _member, schedule = self._ctx_member_with_schedule("CtxSched")
        self.assertSameRefusal(
            user, "Membership Dues Schedule", schedule, self._changes(schedule), {"_ignore_permissions": 1}, self.FIELDS, "Members cannot modify the field"
        )

    def test_schedule_edits_ignore_document_attributes_for_a_chapter_record(self):
        seats = self._ctx_chapter_with_seats()
        for seat in (seats.basic, seats.admin):
            self.assertSameRefusal(
                seat,
                "Membership Dues Schedule",
                seats.schedule,
                self._changes(seats.schedule),
                {"_ignore_permissions": 1},
                self.FIELDS,
                "permission to edit this dues schedule",
            )

    def test_schedule_minimum_checks_ignore_document_attributes_for_a_chapter_record(self):
        seats = self._ctx_chapter_with_seats()
        keys = {"_skip_minimum_validation": 1, "_skip_template_validation": 1}
        for seat in (seats.basic, seats.admin):
            self.assertSameRefusal(
                seat,
                "Membership Dues Schedule",
                seats.schedule,
                {"dues_rate": 0.01},
                keys,
                self.FIELDS,
                "permission to edit this dues schedule",
            )

    def test_the_lapsed_membership_check_ignores_document_attributes(self):
        user, member, schedule = self._ctx_member_with_schedule("CtxLapsed")
        frappe.db.set_value("Membership", {"member": member}, "status", "Expired")  # stand-in for the lapse flow
        self.assertSameRefusal(
            user,
            "Membership Dues Schedule",
            schedule,
            {"notes": "edited"},
            {"_skip_membership_validation": 1},
            self.FIELDS,
            "does not have an active membership",
        )

    def test_the_minimum_amount_check_ignores_document_attributes(self):
        user, _member, schedule = self._ctx_member_with_schedule("CtxMinimum")
        keys = {"_skip_minimum_validation": 1, "_skip_template_validation": 1}
        self.assertSameRefusal(user, "Membership Dues Schedule", schedule, {"dues_rate": 0.01}, keys, self.FIELDS, "minimum")

    def test_control_an_allowed_schedule_edit_is_identical_with_or_without_the_attributes(self):
        staff = self._ctx_staff()
        for keys in ({}, {"_ignore_permissions": 1}):
            _user, _member, schedule = self._ctx_member_with_schedule("CtxSchedStaff", with_login=False)
            with self.set_user(staff):
                _ctx_send("client_set_value", "Membership Dues Schedule", schedule, {"notes": "staff edit", **keys})
            self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule, "notes"), "staff edit")


def _ctx_create(route, doctype, doc):
    """One request-shaped insert of ``doc`` on a creating route."""
    doc = {"doctype": doctype, **doc}
    if route == "client_insert":
        with _ctx_form(doc=json.dumps(doc, default=str)):
            return frappe.handler.execute_cmd("frappe.client.insert")
    payload = {k: v for k, v in doc.items() if k != "doctype"}
    if route == "rest_v1":
        with _ctx_form(data=json.dumps(payload, default=str)):
            return api_v1.create_doc(doctype)
    with _ctx_form(**payload):
        return api_v2.create_doc(doctype)


CREATE_ROUTES = ("client_insert", "rest_v1", "rest_v2")


class TestOtherValidationContextsAreServerOnly(ServerContextRoutesMixin, EnhancedTestCase):
    def test_membership_renewal_date_ignores_document_attributes(self):
        """A back-dated start date gives the same renewal date with or without the extra key."""
        staff = self._ctx_staff()
        membership_type = self.create_test_membership_type()
        start = add_days(today(), -1100)
        for route in CREATE_ROUTES:
            with self.subTest(route=route):
                renewals = []
                for keys in ({}, {"_is_csv_import": 1}):
                    member = self.create_test_member(first_name="CtxRenewal")
                    doc = {
                        "member": member.name,
                        "membership_type": membership_type.name,
                        "start_date": start,
                        "status": "Active",
                        **keys,
                    }
                    with self.set_user(staff):
                        created = _ctx_create(route, "Membership", doc)
                    name = created["name"] if isinstance(created, dict) else created.name
                    renewals.append(getdate(frappe.db.get_value("Membership", name, "renewal_date")))
                self.assertEqual(renewals[0], renewals[1])
                self.assertLess(renewals[1], getdate(today()), "control: the renewal date follows the start date")

    def test_a_new_schedules_stored_minimum_ignores_document_attributes(self):
        """The stored (read-only) minimum of a NEW schedule is the same with or without the extra key,
        also when the template's own minimum lies below the membership type's (a misconfigured one).
        The schedule is created Cancelled so no active membership or live-schedule check is in play."""
        staff = self._ctx_staff()
        membership_type = self.create_test_membership_type("Ctx NewSched Type", minimum_amount=24)
        template = frappe.db.get_value("Membership Type", membership_type.name, "dues_schedule_template")
        self.assertTrue(template, "setup: the type carries a template")
        # stand-in: a misconfigured template (below the type's minimum, no amount of its own)
        frappe.db.set_value(
            "Membership Dues Schedule", template, {"minimum_amount": 5, "dues_rate": 0, "suggested_amount": 0}
        )
        for route in CREATE_ROUTES:
            with self.subTest(route=route):
                stored = []
                for keys in ({}, {"_skip_template_validation": 1}):
                    member = self.create_test_member(first_name="CtxNewSched")
                    doc = {
                        "schedule_name": f"Ctx new schedule {frappe.generate_hash(length=8)}",
                        "member": member.name,
                        "membership_type": membership_type.name,
                        "is_template": 0,
                        "status": "Cancelled",
                        "billing_frequency": "Monthly",
                        "dues_rate": 30,
                        "next_invoice_date": today(),
                        **keys,
                    }
                    with self.set_user(staff):
                        created = _ctx_create(route, "Membership Dues Schedule", doc)
                    name = created["name"] if isinstance(created, dict) else created.name
                    self.track_doc("Membership Dues Schedule", name)
                    stored.append(frappe.db.get_value("Membership Dues Schedule", name, "minimum_amount"))
                self.assertEqual(stored[0], stored[1])
                self.assertEqual(stored[0], 24, "control: the type's minimum wins over the template's")

    def test_membership_renewal_date_ignores_document_attributes_on_client_submit(self):
        """frappe.client.submit builds the document from the submitted data too."""
        staff = self._ctx_staff()
        membership_type = self.create_test_membership_type()
        renewals = []
        for keys in ({}, {"_is_csv_import": 1}):
            member = self.create_test_member(first_name="CtxSubmitRenewal")
            draft = frappe.get_doc(
                {
                    "doctype": "Membership",
                    "member": member.name,
                    "membership_type": membership_type.name,
                    "start_date": add_days(today(), -1100),
                    "status": "Active",
                }
            ).insert()
            self.track_doc("Membership", draft.name)
            payload = {**draft.as_dict(), **keys}
            with self.set_user(staff), _ctx_form(doc=json.dumps(payload, default=str)):
                frappe.handler.execute_cmd("frappe.client.submit")
            self.assertEqual(frappe.db.get_value("Membership", draft.name, "docstatus"), 1)
            renewals.append(getdate(frappe.db.get_value("Membership", draft.name, "renewal_date")))
        self.assertEqual(renewals[0], renewals[1])
        self.assertLess(renewals[1], getdate(today()), "control: the renewal date follows the start date")

    def _ctx_batch_row_with_unknown_mandate(self):
        """A batch row on a real invoice whose mandate reference matches no active mandate."""
        from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
        from verenigingen.tests.support.sepa_test_company import get_eur_test_company

        self.expectErrorLog("Fiscal Year Auto-Creation Error")
        member = self.create_test_member(birth_date="1990-01-01")
        self.create_test_membership(member_name=member.name)
        mandate = SEPATestDataFactory(seed=9292, use_faker=True).create_test_sepa_mandate(
            member=member.name, status="Active"
        )
        membership = frappe.db.get_value("Membership", {"member": member.name, "docstatus": 1}, "name")
        invoice = self.create_test_sales_invoice(
            customer=member.name, company=get_eur_test_company(), membership=membership, grand_total=25.0
        )
        member.reload()
        return {
            "invoice": invoice.name,
            "membership": membership,
            "member": member.name,
            "member_name": member.full_name,
            "amount": 25.0,
            "currency": "EUR",
            "iban": mandate.iban,
            "mandate_reference": "MNDT-CTX-NEVER-EXISTS",
            "status": "Pending",
            "sequence_type": "FRST",
        }

    def test_batch_sequence_errors_ignore_document_attributes(self):
        staff = self._ctx_staff()
        row = self._ctx_batch_row_with_unknown_mandate()
        batch = {
            "batch_date": today(),
            "batch_description": "ctx batch",
            "batch_type": "CORE",
            "sequence_type": "FRST",
            "currency": "EUR",
            "invoices": [row],
        }
        for route in CREATE_ROUTES:
            with self.subTest(route=route):
                with self.set_user(staff):
                    plain = _ctx_outcome(lambda: _ctx_create(route, "Direct Debit Batch", batch))
                    with_extra = _ctx_outcome(
                        lambda: _ctx_create(route, "Direct Debit Batch", {**batch, "_automated_processing": 1})
                    )
                self.assertIsNotNone(plain)
                self.assertIn("Critical sequence type validation errors", plain[1])
                self.assertEqual(with_extra, plain)

    def test_a_future_dated_amendment_ignores_document_attributes(self):
        """The owner applies their own amendment through run_doc_method (the document comes from the
        payload). Before its effective date the answer is "scheduled", with or without the extra key."""
        user, amendment = self._create_ctx_approved_future_amendment()
        answers = []
        for keys in ({}, {"_force_apply": 1}):
            doc = frappe.get_doc("Contribution Amendment Request", amendment.name).as_dict()
            doc.update(keys)
            frappe.local.response.pop("message", None)
            with self.set_user(user), _ctx_form(docs=json.dumps(doc, default=str), method="apply_amendment"):
                try:
                    frappe.handler.execute_cmd("run_doc_method")
                    answers.append((None, frappe.local.response.get("message")))
                except Exception as error:
                    answers.append(((type(error).__name__, str(error)), None))
            self.assertEqual(
                frappe.db.get_value("Contribution Amendment Request", amendment.name, "status"), "Approved"
            )
        self.assertIsNone(answers[0][0], answers)
        self.assertEqual(answers[0][1]["status"], "warning", "control: the early apply is declined")
        self.assertEqual(answers[1], answers[0])
