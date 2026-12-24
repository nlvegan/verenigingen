"""#4855: the form's Cancel button and `cancel_membership` leave a membership in the same state.

The button cancels the document (docstatus 2) and left status Active, so everything that looks at the
status only took the membership for a live one. Cancelling runs through the form's own endpoint
(`frappe.desk.form.save.cancel`), amending and saving through `savedocs`.
"""

import json

import frappe
from frappe.desk.form.save import cancel, discard, savedocs
from frappe.utils import add_days, getdate, today

from verenigingen.patches.v2_2 import set_status_of_cancelled_memberships_4855 as patch
from verenigingen.services.termination.termination_integration import cancel_membership_safe
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.schedule_frequency_fixture import ScheduleFrequencyFixtureMixin
from verenigingen.utils.status_transition_guard import AMENDMENT_FLOW, mark_doc_in_status_flow
from verenigingen.verenigingen.doctype.contribution_amendment_request.contribution_amendment_request import (
    process_pending_amendments,
)
from verenigingen.verenigingen.doctype.membership.membership import cancel_membership
from verenigingen.verenigingen_payments.utils.payment_retry import PaymentRetryManager

STATE = ["status", "cancellation_date", "cancellation_type", "cancellation_reason"]


class _FormCancelCase4855(ScheduleFrequencyFixtureMixin, VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.member = self._create_schedule_test_member("FormCancel")

    def _submitted(self, member=None, start_offset_days=-400):
        """More than a year old, so the minimum period plays no part; still Active, as if it was paid on."""
        membership = self._submit_membership_via_template(
            member or self.member, "Monthly", "Monthly", start_date=add_days(today(), -30)
        )
        # PROBE SHORTCUT: moved back by a direct write; a submit with this date would make it Expired.
        membership.db_set("start_date", add_days(today(), start_offset_days))
        return membership.name

    def _press_cancel(self, name):
        frappe.local.response = frappe._dict(docs=[])
        cancel("Membership", name)
        return frappe.response.docs[-1]

    def _press_save(self, values, action="Save"):
        frappe.local.response = frappe._dict(docs=[])
        savedocs(json.dumps(values, default=str), action)
        saved = frappe.response.docs[-1]
        self.track_doc("Membership", saved["name"])
        return saved

    def _stored(self, name, fields=STATE):
        return frappe.db.get_value("Membership", name, fields, as_dict=True)

    def _schedules(self, member=None):
        return frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": (member or self.member).name, "is_template": 0},
            pluck="status",
        )


class TestFormCancel4855(_FormCancelCase4855):
    def test_the_button_records_the_cancellation(self):
        name = self._submitted()

        shown = self._press_cancel(name)

        self.assertEqual(shown["status"], "Cancelled", "what the form shows")
        stored = self._stored(name, [*STATE, "docstatus"])
        self.assertEqual((stored.docstatus, stored.status), (2, "Cancelled"))
        self.assertEqual(getdate(stored.cancellation_date), getdate(today()))
        self.assertEqual(stored.cancellation_type, "Immediate")
        self.assertFalse(stored.cancellation_reason, "nobody gave a reason")
        self.assertEqual(self._schedules(), ["Cancelled"])

    def _around_the_member(self, member):
        """What hangs on the member, apart from the names of its own records."""
        fields = ["status", "membership_status", "current_membership_plan", "current_dues_schedule"]
        row = frappe.db.get_value("Member", member.name, fields, as_dict=True)
        row.has_plan = bool(row.pop("current_membership_plan"))
        row.has_schedule = bool(row.pop("current_dues_schedule"))
        return {
            **row,
            "schedules": self._schedules(member),
            "chapters": frappe.get_all(
                "Chapter Member", {"member": member.name}, ["parent", "enabled", "status", "leave_reason"]
            ),
            "mandates": frappe.get_all("SEPA Mandate", {"member": member.name}, ["status", "is_active"]),
        }

    def _member_with_everything(self, chapter):
        member = self._create_schedule_test_member("Whole")
        chapter.reload()
        chapter.append(
            "members", {"member": member.name, "enabled": 1, "status": "Active", "chapter_join_date": today()}
        )
        chapter.save()
        self.create_test_sepa_mandate(member=member.name)
        return member

    def test_the_button_and_cancel_membership_end_in_the_same_state(self):
        chapter = self.create_test_chapter()
        states = {}
        for route in ("button", "endpoint"):
            member = self._member_with_everything(chapter)
            name = self._submitted(member)
            before = self._around_the_member(member)
            if route == "button":
                self._press_cancel(name)
            else:
                cancel_membership(name)
            after = self._around_the_member(member)
            self.assertEqual(before["schedules"], ["Active"], "precondition")
            self.assertTrue(before["chapters"], "precondition")
            self.assertEqual([m.status for m in before["mandates"]], ["Active"], "precondition")
            ended = {"schedules": ["Cancelled"], "has_schedule": False}
            self.assertEqual(after, {**before, **ended}, "only the schedule ends with it")
            states[route] = {**self._stored(name), **after}
        self.assertEqual(states["button"], states["endpoint"])

    def test_a_cancellation_that_was_already_recorded_is_kept(self):
        name = self._submitted()
        cancel_membership(name, add_days(today(), -5), "Moved abroad", "End of Period")

        self._press_cancel(name)

        stored = self._stored(name)
        self.assertEqual(stored.status, "Cancelled")
        self.assertEqual(getdate(stored.cancellation_date), getdate(add_days(today(), -5)))
        self.assertEqual(
            (stored.cancellation_type, stored.cancellation_reason), ("End of Period", "Moved abroad")
        )

    def test_a_cancellation_planned_for_later_happens_now(self):
        name = self._submitted()
        cancel_membership(name, add_days(today(), 20), "Moves next month", "End of Period")

        self._press_cancel(name)

        stored = self._stored(name)
        self.assertEqual(getdate(stored.cancellation_date), getdate(today()))
        self.assertEqual(
            (stored.cancellation_type, stored.cancellation_reason), ("Immediate", "Moves next month")
        )

    def test_a_retry_of_a_payment_is_not_linked_to_the_cancelled_membership(self):
        """One of the readers that look at the status only."""
        name = self._submitted()
        invoice = self.create_test_sales_invoice(customer=self.member.customer)
        self._press_cancel(name)

        retry = PaymentRetryManager().get_or_create_retry_record(invoice.name)
        self.track_doc("SEPA Payment Retry", retry.name)

        self.assertEqual(retry.member, self.member.name, "precondition")
        self.assertFalse(retry.membership)

    def test_a_termination_afterwards_finds_nothing_to_cancel(self):
        name = self._submitted()
        self._press_cancel(name)
        before = self._stored(name, [*STATE, "modified"])

        self.assertTrue(cancel_membership_safe(name, add_days(today(), 1), "Terminated"))

        self.assertEqual(self._stored(name, [*STATE, "modified"]), before)

    def test_a_discarded_draft_is_not_a_draft_any_more(self):
        draft = self.create_test_membership(
            member=self.member.name, membership_type=self.create_test_membership_type().name
        )
        self.assertEqual((draft.docstatus, draft.status), (0, "Draft"), "precondition")

        discard("Membership", draft.name)

        stored = self._stored(draft.name, ["docstatus", "status"])
        self.assertEqual((stored.docstatus, stored.status), (2, "Cancelled"))

    def test_cancel_membership_also_stops_a_schedule_linked_to_an_older_membership(self):
        """As the button does since #2134: the new membership took over the schedule of the expired one."""
        first = self._submitted()
        frappe.db.set_value("Membership", first, "status", "Expired")  # PROBE SHORTCUT
        second = self._submitted()
        self.assertEqual(self._schedules(), ["Active"], "precondition: one schedule, taken over")
        self.assertTrue(
            frappe.db.exists("Membership Dues Schedule", {"membership": first, "status": "Active"}),
            "precondition",
        )

        cancel_membership(second)

        self.assertEqual(self._schedules(), ["Cancelled"])


class TestAmendmentOfEndedMembership4855(_FormCancelCase4855):
    """A fee change needs a live membership; one that waits when the membership ends must be closable."""

    def _fee_change(self, membership, amount, status, **changes):
        request = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "member": self.member.name,
                "membership": membership,
                "amendment_type": "Fee Change",
                "requested_amount": amount,
                "reason": "Change 4855",
                "effective_date": today(),
            }
        ).insert()
        self.track_doc("Contribution Amendment Request", request.name)
        # PROBE SHORTCUT: the approval itself has its own tests; a date passes by waiting.
        frappe.db.set_value(request.doctype, request.name, {"status": status, **changes})
        return request.name

    def _request(self, name):
        return frappe.get_doc("Contribution Amendment Request", name)

    def _rates(self):
        schedules = frappe.get_all(
            "Membership Dues Schedule",
            {"member": self.member.name, "is_template": 0, "status": "Active"},
            pluck="dues_rate",
        )
        return [frappe.db.get_value("Member", self.member.name, "dues_rate"), *schedules]

    def _rejoin_after(self, end_membership):
        first = self._submitted()
        old = self._fee_change(first, 42, "Approved")
        end_membership(first)
        process_pending_amendments()
        self.assertNotEqual(self._rates(), [42], "nothing is applied to the member that left")

        new = self._fee_change(self._submitted(), 20, "Approved")
        process_pending_amendments()
        self.assertEqual(self._request(new).status, "Applied", "precondition")
        self.assertEqual(self._rates(), [20, 20], "precondition")
        process_pending_amendments()

        self.assertEqual(self._rates(), [20, 20], "the change of the ended membership came back")
        closed = self._request(old)
        self.assertEqual((closed.status, closed.applied_date), ("Cancelled", None))
        self.assertIn(first, closed.internal_notes)

    def test_an_old_change_does_not_come_back_after_a_rejoin_button(self):
        self._rejoin_after(self._press_cancel)

    def test_an_old_change_does_not_come_back_after_a_rejoin_endpoint(self):
        self._rejoin_after(cancel_membership)

    def test_an_approved_change_is_closed_after_its_date_as_well(self):
        name = self._submitted()
        request = self._fee_change(name, 42, "Approved", effective_date=add_days(today(), -3))
        self._press_cancel(name)

        result = process_pending_amendments()

        self.assertEqual(result["errors"], 0, "closing it is no failure")
        self.assertEqual(self._request(request).status, "Cancelled")

    def test_a_change_whose_date_has_passed_is_applied_once(self):
        """The hourly job was down on the day itself. The save refused the date after the rate was written."""
        request = self._fee_change(
            self._submitted(), 42, "Approved", effective_date=add_days(today(), -3)
        )

        process_pending_amendments()

        self.assertEqual(self._request(request).status, "Applied")
        self.assertEqual(self._rates(), [42, 42])

    def test_a_change_that_cannot_be_saved_as_applied_writes_nothing(self):
        request = self._fee_change(self._submitted(), 42, "Approved")
        before = self._rates()
        # PROBE SHORTCUT: below the minimum fee, as after the minimum was raised.
        frappe.db.set_value("Contribution Amendment Request", request, "requested_amount", 1)
        doc = self._request(request)

        self.assertEqual(doc.apply_amendment()["status"], "error")

        self.assertEqual(self._rates(), before)
        self.assertEqual((doc.status, self._request(request).status), ("Approved", "Approved"))

    def test_a_pending_change_can_only_be_rejected(self):
        name = self._submitted()
        request = self._fee_change(name, 42, "Pending Approval")
        self._press_cancel(name)

        with self.assertRaisesRegex(frappe.ValidationError, "Active or Inactive memberships"):
            self._request(request).approve_amendment()
        frappe.db.set_value("Contribution Amendment Request", request, "effective_date", add_days(today(), -3))
        self._request(request).reject_amendment("Membership ended")

        self.assertEqual(self._request(request).status, "Rejected")

    def test_a_newer_change_cancels_the_planned_one_of_the_ended_membership(self):
        name = self._submitted()
        old = self._fee_change(name, 42, "Approved", effective_date=add_days(today(), 20))
        self._press_cancel(name)
        rejoined = self._submitted()
        self.assertEqual(self._request(old).status, "Approved", "precondition")

        self._fee_change(rejoined, 20, "Approved")  # approved by itself on insert, which cancels the others

        self.assertEqual(self._request(old).status, "Cancelled")

    def test_a_new_request_for_an_ended_membership_is_refused_with_any_status(self):
        name = self._submitted()
        self._press_cancel(name)
        # A type change: nothing saves it a second time, so only the check of the insert can refuse it.
        other_type = self.create_test_membership_type().name
        for status in ("Draft", "Rejected", "Cancelled"):
            request = frappe.get_doc(
                {
                    "doctype": "Contribution Amendment Request",
                    "member": self.member.name,
                    "membership": name,
                    "amendment_type": "Membership Type Change",
                    "requested_membership_type": other_type,
                    "reason": "Change 4855",
                    "effective_date": today(),
                    "status": status,
                }
            )
            mark_doc_in_status_flow(request, AMENDMENT_FLOW)
            with self.assertRaisesRegex(frappe.ValidationError, "Active or Inactive memberships"):
                request.insert()


class TestAmendAfterFormCancel4855(_FormCancelCase4855):
    def _amended_values(self, name, **changes):
        """What the form sends: with Amend, `frappe.model.copy_doc` copies the no_copy fields too."""
        source = frappe.get_doc("Membership", name).as_dict()
        for field in ("name", "creation", "modified", "modified_by", "owner", "docstatus", "idx"):
            source.pop(field)
        return {
            **source,
            "docstatus": 0,
            "__islocal": 1,
            "__unsaved": 1,
            "name": "new-membership-4855",
            "amended_from": name,
            **changes,
        }

    def _cancelled(self):
        name = self._submitted()
        cancel_membership(name, add_days(today(), -2), "By mistake", "Immediate")
        self._press_cancel(name)
        return name

    def test_an_amended_draft_starts_as_a_new_membership(self):
        source = self._cancelled()

        draft = self._press_save(self._amended_values(source))

        stored = self._stored(draft["name"])
        self.assertEqual(stored.status, "Draft")
        self.assertIsNone(stored.cancellation_date)
        self.assertIsNone(stored.cancellation_reason)
        self.assertEqual(self._stored(source).cancellation_reason, "By mistake", "the original is kept")

    def test_an_amended_draft_becomes_active_with_a_live_schedule(self):
        draft = self._press_save(self._amended_values(self._cancelled(), start_date=today()))

        submitted = self._press_save(draft, "Submit")

        self.assertEqual((submitted["docstatus"], submitted["status"]), (1, "Active"))
        self.assertEqual(self._schedules(), ["Active"])

    def test_an_amended_draft_can_start_after_the_old_renewal_date(self):
        source = self._submit_membership_via_template(self.member, "Monthly", "Monthly", today()).name
        self._press_cancel(source)
        old = self._stored(source, ["renewal_date", "commitment_end_date"])
        start = add_days(old.renewal_date, 40)

        draft = self._press_save(self._amended_values(source, start_date=start))

        dates = self._stored(draft["name"], ["renewal_date", "commitment_end_date"])
        self.assertGreater(getdate(dates.renewal_date), getdate(start))
        self.assertGreater(getdate(dates.commitment_end_date), getdate(start))

    def test_a_cancellation_that_staff_enter_in_the_amendment_is_kept(self):
        draft = self._press_save(
            self._amended_values(
                self._cancelled(), cancellation_date=add_days(today(), 90), cancellation_reason="Agreed"
            )
        )

        stored = self._stored(draft["name"])
        self.assertEqual(getdate(stored.cancellation_date), getdate(add_days(today(), 90)))
        self.assertEqual(stored.cancellation_reason, "Agreed")


class TestDuplicate4855(_FormCancelCase4855):
    def test_the_cancellation_is_not_copied(self):
        """The form's Duplicate leaves out what is `no_copy`; Amend copies that as well.

        Read from the file: the meta of a site is as old as its last migrate.
        """
        path = frappe.get_app_path(
            "verenigingen", "verenigingen", "doctype", "membership", "membership.json"
        )
        fields = {field["fieldname"]: field for field in frappe.get_file_json(path)["fields"]}
        for fieldname in ("cancellation_date", "cancellation_reason", "cancellation_type"):
            self.assertEqual(fields[fieldname].get("no_copy"), 1, fieldname)


class TestExistingRowsPatch4855(_FormCancelCase4855):
    def _old_row(self, status):
        """What the button left behind before the fix. PROBE SHORTCUT: the code cannot make it any more."""
        name = self._submitted(self._create_schedule_test_member("Old"))
        frappe.db.set_value("Membership", name, {"docstatus": 2, "status": status}, update_modified=False)
        return name

    def test_only_the_status_of_cancelled_documents_changes(self):
        old = [self._old_row("Active"), self._old_row("Expired")]
        frappe.db.sql("UPDATE `tabMembership` SET status = NULL WHERE name = %s", self._old_row("Active"))
        live = self._submitted()
        fields = ["*"]
        before = {name: self._stored(name, fields) for name in (*old, live)}

        patch.execute()

        for name in old:
            self.assertEqual(self._stored(name, fields), {**before[name], "status": "Cancelled"})
        self.assertEqual(self._stored(live, fields), before[live])
        self.assertFalse(
            frappe.db.sql("SELECT name FROM `tabMembership` WHERE docstatus = 2 AND NOT status <=> 'Cancelled'")
        )

        patch.execute()  # a second run changes nothing
        self.assertEqual(self._stored(live, fields), before[live])

    def test_the_patch_is_registered(self):
        from frappe.modules import patch_handler

        from verenigingen.setup import patch_fragments

        patch_fragments.install()
        self.assertIn(
            "verenigingen.patches.v2_2.set_status_of_cancelled_memberships_4855",
            patch_handler.get_patches_from_app("verenigingen"),
        )
