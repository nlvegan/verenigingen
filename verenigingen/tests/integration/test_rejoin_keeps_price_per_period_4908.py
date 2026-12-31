# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""A member who comes back is never billed the old number at a new frequency or type (#4908).

Real flows: the form, the emailed link, approval, a real termination, the staff form's submit. The first
membership of a former member is made by approving an application too, or by submitting a Membership.
"""

import json
from unittest.mock import patch

import frappe
from freezegun import freeze_time
from frappe.utils import add_days, add_months, flt, getdate, today

from verenigingen.api.membership_application_review import approve_application, get_application_changes
from verenigingen.services.billing.agreed_dues import AgreedDuesUnclear, left_over_schedules
from verenigingen.services.member.approval.approval_amount import parse_agreed_amount
from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService
from verenigingen.templates.pages.membership_application import get_dues_schedules_for_membership_type
from verenigingen.tests.integration.test_application_record_approval import SUBMISSION, ApprovalCase
from verenigingen.tests.support.termination_request import execute_real_termination
from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule_hooks import (
    delete_dues_schedule_with_backlink_cleanup,
)

SCHEDULE = "Membership Dues Schedule"
ALERT = (
    "verenigingen.services.billing.dues_schedule_creation_service."
    "DuesScheduleCreationService._create_failure_alert"
)


class Rejoin4908(ApprovalCase):
    def setUp(self):
        super().setUp()
        self.monthly = self._type_4908("Monthly 4908", "Monthly", 15, minimum=5)
        self.yearly = self._type_4908("Yearly 4908", "Annual", 120, minimum=5)
        self.free = self._type_4908("Housemate 4908", "Annual", 0, minimum=0)

    # ---------------------------------------------------------------- fixtures

    def _track_membership_4908(self, membership):
        """The drain takes a higher priority first. Cancelling a Membership saves its dues schedule, which is
        refused when the Membership Type (priority 1) is already gone; the Membership then stays behind."""
        self.factory.track_document("Membership", membership, priority=5)

    def _approve_as(self, name, *args, **kwargs):
        result = super()._approve_as(name, *args, **kwargs)
        for membership in frappe.get_all("Membership", {"member": result["member"]}, pluck="name"):
            self._track_membership_4908(membership)
        return result

    def _type_4908(self, name, frequency, standard, minimum=0, **template_values):
        membership_type = self.create_test_membership_type(name, amount=standard or 1, minimum_amount=minimum)
        self._item_4908(membership_type)
        template = frappe.get_doc(SCHEDULE, membership_type.dues_schedule_template)
        template.update(
            {
                "billing_frequency": frequency,
                "dues_rate": standard,
                "suggested_amount": standard,
                "minimum_amount": minimum,
                **template_values,
            }
        )
        template.save()
        self.assertEqual(flt(template.dues_rate), flt(standard), "fixture: the standard amount")
        return membership_type

    @staticmethod
    def _item_4908(membership_type):
        membership_type.get_or_create_membership_item()

    def _template_4908(self, membership_type, frequency, rate):
        return self.ensure_dues_schedule_template(
            f"T4908 {frequency} {frappe.generate_hash(length=6)}",
            {
                "billing_frequency": frequency,
                "dues_rate": rate,
                "suggested_amount": rate,
                "minimum_amount": 5,
                "membership_type": membership_type.name,
                "contribution_mode": "Fixed",
            },
        )

    def _apply_4908(self, membership_type, amount=None, template=None, **values):
        """The payload of the real form: without a choice it sends the amount that it shows."""
        plan = template.name if template else membership_type.dues_schedule_template
        for name in {plan, membership_type.dues_schedule_template}:
            self._let_applicant_choose(name, own_amount=bool(amount))
        plans = get_dues_schedules_for_membership_type(membership_type.name)["schedules"]
        shown = {row["name"]: row["amount"] for row in plans}.get(plan, 0)
        values.update(
            selected_membership_type=membership_type.name,
            selected_dues_schedule=plan,
            custom_contribution_fee=shown if amount is None else amount,
            uses_custom_amount=False,
        )
        return self._stage_and_confirm(**values)

    def _short_4908(self, amount, mode="Flexible"):
        """/word-lid with the monthly type and its own plan."""
        plan = self.monthly.dues_schedule_template
        frappe.db.set_value(SCHEDULE, plan, {"contribution_mode": mode, "allow_custom_amount": 1})
        door_fields = {"membership_type": self.monthly.name, "plans": [{"dues_template": plan, "is_default": 1}]}
        return self._stage_short_and_confirm(door_fields=door_fields, amount=amount)

    def _former_member_4908(self, membership_type, amount=None, template=None):
        """Applied, approved, and left by a real voluntary termination."""
        name = self._apply_4908(membership_type, amount, template)
        member = self._approve_as(name)["member"]
        self._leave_4908(member)
        return member

    def _staff_amount_4908(self, member, amount):
        with self.as_user(self.admin_user.email):
            doc = frappe.get_doc("Member", member)
            doc.dues_rate = amount
            doc.fee_override_reason = "agreed by phone"
            doc.save()

    def _agreed_earlier_4908(self, amount, by="amendment"):
        """A former member of the monthly type with their own amount: an approved amendment, or staff."""
        member = self._approve_as(self._apply_4908(self.monthly))["member"]
        if by == "amendment":
            self._amend_4908(member, amount)
        schedule = frappe.db.get_value(SCHEDULE, {"member": member, "is_template": 0})
        if by == "staff":
            # Shortcut: the amount may be below the minimum
            frappe.db.set_value(SCHEDULE, schedule, "dues_rate", amount)
            self._staff_amount_4908(member, amount)
        self._leave_4908(member)
        self.assertEqual(flt(frappe.db.get_value(SCHEDULE, schedule, "dues_rate")), amount)
        return member

    def _amend_4908(self, member, amount):
        amendment = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "membership": frappe.db.get_value("Membership", {"member": member, "docstatus": 1}),
                "member": member,
                "amendment_type": "Fee Change",
                "requested_amount": amount,
                "reason": "I want to pay more",
                "effective_date": today(),
            }
        ).insert()
        self.track_doc("Contribution Amendment Request", amendment.name)
        if amendment.status == "Pending Approval":
            amendment.approve_amendment("approved in test")
            amendment.reload()
        amendment._force_apply = True
        self.assertEqual(amendment.apply_amendment()["status"], "success")

    def raise_minimum_4908(self, membership_type):
        """From 5 to 10, on the type and on its template."""
        membership_type.reload()
        membership_type.minimum_amount = 10
        membership_type.save()
        template = frappe.get_doc(SCHEDULE, membership_type.dues_schedule_template)
        template.minimum_amount = 10
        template.save()

    def _leave_4908(self, member):
        membership = frappe.db.get_value("Membership", {"member": member, "docstatus": 1, "status": "Active"})
        frappe.db.set_value("Membership", membership, "commitment_end_date", add_days(today(), -60))
        execute_real_termination(self, member, today())
        self.assertEqual(frappe.db.get_value("Member", member, "status"), "Quit")
        self.assertEqual(self._live_4908(member), [], "fixture: the termination cancels the schedule")

    def _staff_form_4908(self, member, membership_type):
        """Staff make a new Membership by hand; returns (membership, alerts to staff)."""
        with patch(ALERT) as alert:
            membership = frappe.get_doc(
                {
                    "doctype": "Membership",
                    "member": member,
                    "membership_type": membership_type.name,
                    "start_date": today(),
                    "status": "Active",
                }
            ).insert()
            self._track_membership_4908(membership.name)
            membership.reload()
            membership.submit()
        return membership, [call.kwargs for call in alert.call_args_list]

    def _live_4908(self, member):
        return frappe.get_all(
            SCHEDULE,
            filters={"member": member, "is_template": 0, "status": ["!=", "Cancelled"]},
            fields=["name", "dues_rate", "billing_frequency", "membership_type", "next_invoice_date"],
        )

    def _invoiced_4908(self, member):
        rows = frappe.get_all("Sales Invoice", {"member": member, "docstatus": 1}, pluck="grand_total")
        return [flt(total) for total in rows]

    def assert_bills_4908(self, member, amount, frequency, membership_type):
        live = self._live_4908(member)
        self.assertEqual(len(live), 1, live)
        self.assertEqual(
            (flt(live[0].dues_rate), live[0].billing_frequency, live[0].membership_type),
            (flt(amount), frequency, membership_type.name),
        )
        return live[0]

    def assert_asks_the_reviewer_4908(self, name, member, old, sent=15, live=0):
        """Stopped before anything changed; the message and the line "Dues" have both amounts."""
        membership_count = frappe.db.count("Membership", {"member": member})
        with self.as_user(self.admin_user.email):
            dues = {row["field"]: row for row in get_application_changes(name)}["dues"]
        with self.assertRaises(AgreedDuesUnclear) as stopped:
            self._approve_as(name)
        for text in (str(stopped.exception), dues["proposed"]):
            for words in (f"{old}.00", f"{sent}.00", "Monthly", "Amount for this approval"):
                self.assertIn(words, text)
        self.assertEqual(len(self._live_4908(member)), live)
        self.assertEqual(frappe.db.count("Membership", {"member": member}), membership_count)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")


class TestApplicationIsTheAgreement4908(Rejoin4908):
    def test_no_amount_chosen_gets_the_standard_of_the_new_type(self):
        member = self._former_member_4908(self.monthly, 31)
        self._approve_as(self._apply_4908(self.yearly))
        self.assert_bills_4908(member, 120, "Annual", self.yearly)

    def test_the_amount_chosen_in_the_new_application_counts(self):
        member = self._former_member_4908(self.monthly, 31)
        self._approve_as(self._apply_4908(self.yearly, 200))
        self.assert_bills_4908(member, 200, "Annual", self.yearly)

    def test_the_same_number_chosen_again_for_a_year_is_a_new_agreement(self):
        member = self._former_member_4908(self.monthly, 100)
        self._approve_as(self._apply_4908(self.yearly, 100))
        self.assert_bills_4908(member, 100, "Annual", self.yearly)

    def test_a_paying_member_who_becomes_a_housemate_is_free(self):
        """Also when an invoice is asked for: 0 is the agreed amount, not a missing one."""
        member = self._former_member_4908(self.monthly, 31)
        result = self._approve_as(self._apply_4908(self.free), create_invoice=True)
        self.assertTrue(result["success"], result)
        self.assert_bills_4908(member, 0, "Annual", self.free)
        billed = frappe.get_all(
            "Sales Invoice",
            {"member": member, "docstatus": ["<", 2], "grand_total": [">", 0]},
            pluck="name",
        )
        self.assertEqual(billed, [], "a housemate gets no invoice with an amount")

    def test_a_housemate_who_becomes_a_paying_member_pays_the_standard(self):
        member = self._former_member_4908(self.free)
        self._approve_as(self._apply_4908(self.monthly))
        self.assert_bills_4908(member, 15, "Monthly", self.monthly)

    def test_the_first_invoice_has_the_new_amount_and_starts_now(self):
        member = self._former_member_4908(self.monthly, 31)
        result = self._approve_as(self._apply_4908(self.yearly), create_invoice=True)
        self.assertFalse(result.get("invoice_failed"), result)
        invoices = frappe.get_all(
            "Sales Invoice",
            {"member": member, "docstatus": ["<", 2]},
            ["grand_total", "custom_coverage_start_date"],
        )
        self.assertEqual([flt(i.grand_total) for i in invoices], [120.0])
        self.assertEqual(getdate(invoices[0].custom_coverage_start_date), getdate(today()))
        live = self.assert_bills_4908(member, 120, "Annual", self.yearly)
        self.assertEqual(getdate(live.next_invoice_date), getdate(add_months(today(), 12)))

    def test_the_first_invoice_of_a_new_applicant_is_the_amount_of_the_schedule(self):
        """A plan can have a rate and another suggested amount: the first invoice took the second one."""
        frappe.db.set_value(SCHEDULE, self.monthly.dues_schedule_template, "suggested_amount", 11)
        result = self._approve_as(self._apply_4908(self.monthly), create_invoice=True)
        self.assert_bills_4908(result["member"], 15, "Monthly", self.monthly)
        amounts = frappe.get_all("Sales Invoice", {"member": result["member"]}, pluck="grand_total")
        self.assertEqual([flt(amount) for amount in amounts], [15.0])

    def test_the_first_invoice_ignores_an_ended_schedule(self):
        member = self._former_member_4908(self.monthly, 31)
        ended = frappe.copy_doc(frappe.get_doc(SCHEDULE, {"member": member, "is_template": 0}))
        ended.schedule_name = f"Ended 4908 {member}"
        ended.insert()
        # Shortcut: ended before the other one, but the first that a lookup without a status finds
        values = {"status": "Cancelled", "dues_rate": 44, "modified": add_days(today(), -400)}
        values.update(next_invoice_date=values["modified"], creation=add_days(today(), 1))
        frappe.db.set_value(SCHEDULE, ended.name, values, update_modified=False)
        self._approve_as(self._apply_4908(self.yearly), create_invoice=True)
        amounts = frappe.get_all("Sales Invoice", {"member": member}, pluck="grand_total")
        self.assertEqual([flt(amount) for amount in amounts], [120.0])

    def test_two_rejoins_in_a_row_leave_one_live_schedule(self):
        member = self._former_member_4908(self.monthly, 31)
        self._approve_as(self._apply_4908(self.yearly, 200))
        self._leave_4908(member)
        self._approve_as(self._apply_4908(self.monthly))
        self.assert_bills_4908(member, 15, "Monthly", self.monthly)

    def test_another_amount_than_the_form_showed_is_never_billed(self):
        for old, by, reviewed in ((40, "amendment", 40), (9, "staff", 15), (0, "staff", 15)):
            with self.subTest(old=old):
                self.email = self._fresh_applicant_email()
                member = self._agreed_earlier_4908(old, by)
                name = self._apply_4908(self.monthly)
                self.assert_asks_the_reviewer_4908(name, member, old)
                self._approve_as(name, agreed_amount=reviewed)
                self.assert_bills_4908(member, reviewed, "Monthly", self.monthly)

    def test_the_standard_picked_on_the_short_form_asks_too(self):
        member = self._agreed_earlier_4908(40)
        name = self._short_4908(amount="15")
        self.assert_asks_the_reviewer_4908(name, member, 40)
        self._approve_as(name, agreed_amount=40)
        self.assert_bills_4908(member, 40, "Monthly", self.monthly)

    def test_an_amount_that_was_typed_replaces_the_earlier_agreement(self):
        for typed in (22, 40):
            with self.subTest(typed=typed):
                self.email = self._fresh_applicant_email()
                member = self._agreed_earlier_4908(40)
                self._approve_as(self._apply_4908(self.monthly, typed))
                self.assert_bills_4908(member, typed, "Monthly", self.monthly)

    def test_an_earlier_agreement_that_is_the_standard_does_not_stop(self):
        member = self._agreed_earlier_4908(40)
        template = frappe.get_doc(SCHEDULE, self.monthly.dues_schedule_template)
        template.update({"dues_rate": 40, "suggested_amount": 40})
        template.save()
        self._approve_as(self._apply_4908(self.monthly))
        self.assert_bills_4908(member, 40, "Monthly", self.monthly)

    def test_mijnrood_without_an_amount_continues_the_earlier_agreement(self):
        """Nobody saw another amount. With an amount that differs, the reviewer decides."""
        for source, sent, billed in (("MijnRood", None, 40), ("MijnRood", 15, None), ("Full Form", None, None)):
            with self.subTest(source=source, sent=sent):
                self.email = self._fresh_applicant_email()
                member = self._agreed_earlier_4908(40)
                name = self._apply_4908(self.monthly, sent)
                payload = frappe.parse_json(frappe.db.get_value(SUBMISSION, name, "payload"))
                payload.update(custom_contribution_fee=sent, uses_custom_amount=1)
                # Shortcut: as MijnRood stages it (_application_payload)
                frappe.db.set_value(SUBMISSION, name, {"source": source, "payload": frappe.as_json(payload)})
                if billed is None:
                    self.assert_asks_the_reviewer_4908(name, member, 40)
                    continue
                with self.as_user(self.admin_user.email):
                    self.assertNotIn("dues", [row["field"] for row in get_application_changes(name)])
                self._approve_as(name)
                self.assert_bills_4908(member, billed, "Monthly", self.monthly)

    def test_an_earlier_agreement_for_another_type_has_ended(self):
        member = self._agreed_earlier_4908(40)
        self._approve_as(self._apply_4908(self.yearly))
        self.assert_bills_4908(member, 120, "Annual", self.yearly)

    def test_a_staff_amount_for_an_unknown_period_asks_the_reviewer(self):
        """Staff wrote another amount on the Member after the member had left."""
        member = self._former_member_4908(self.monthly)
        self._staff_amount_4908(member, 9)
        name = self._apply_4908(self.yearly)
        with self.assertRaisesRegex(AgreedDuesUnclear, "it is not known for which"):
            self._approve_as(name)
        self.assertEqual(self._live_4908(member), [])
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")

        self._approve_as(name, agreed_amount="90")
        self.assert_bills_4908(member, 90, "Annual", self.yearly)

    def test_a_number_on_the_member_that_nobody_chose_is_not_an_agreement(self):
        """Without a reason, or with the one that approval writes itself, it is a leftover."""
        for reason in ("", "Application approval"):
            with self.subTest(reason=reason):
                self.email = self._fresh_applicant_email()
                member = self._former_member_4908(self.monthly, 31)
                # Shortcut: a leftover that differs from the last schedule, as an older version could leave
                leftover = {"dues_rate": 9, "fee_override_reason": reason, "application_custom_fee": 0}
                frappe.db.set_value("Member", member, leftover)
                self._approve_as(self._apply_4908(self.yearly))
                self.assert_bills_4908(member, 120, "Annual", self.yearly)


class TestReviewerApprovesSomethingElse4908(Rejoin4908):
    def _counts_4908(self, member=None):
        return (
            frappe.db.count("Member", {"email": self.email}),
            frappe.db.count("Membership", {"member": member or ""}),
            frappe.db.get_value("Member", member, ["status", "dues_rate"]) if member else None,
        )

    def test_without_a_chosen_amount_the_standard_of_the_approved_type_counts(self):
        member = self._former_member_4908(self.monthly, 31)
        self._approve_as(self._apply_4908(self.monthly), membership_type=self.yearly.name)
        self.assert_bills_4908(member, 120, "Annual", self.yearly)

    def test_a_chosen_amount_stops_the_approval_before_anything_changes(self):
        member = self._former_member_4908(self.monthly, 31)
        name = self._apply_4908(self.monthly, 20)
        before = self._counts_4908(member)
        with self.assertRaises(AgreedDuesUnclear) as stopped:
            self._approve_as(name, membership_type=self.yearly.name)
        self.assertEqual(self._counts_4908(member), before)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")
        for words in (self.monthly.name, self.yearly.name, "20", "120", "Monthly", "Annual"):
            self.assertIn(words, str(stopped.exception))

    def test_following_the_message_to_the_letter_finishes_the_approval(self):
        """For a new applicant. The field and the page of the text are the real ones."""
        name = self._apply_4908(self.monthly, 20)
        with self.assertRaises(AgreedDuesUnclear) as stopped:
            self._approve_as(name, membership_type=self.yearly.name)
        message = str(stopped.exception)
        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 0, "no Member was made")
        label, page = "Amount for this approval", "Membership Application Review"
        self.assertIn(f'fill it in under "{label}" on the page {page}, and approve again', message)
        source = frappe.get_app_path(
            "verenigingen",
            "verenigingen",
            "page",
            "membership_application_review",
            "membership_application_review",
        )
        with open(f"{source}.js") as js, open(f"{source}.json") as meta:
            self.assertIn(f"label: __('{label}')", js.read())
            self.assertEqual(json.load(meta)["title"], page)

        result = self._approve_as(name, membership_type=self.yearly.name, agreed_amount="150.00")

        self.assert_bills_4908(result["member"], 150, "Annual", self.yearly)
        member = frappe.get_doc("Member", result["member"])
        self.assertEqual((flt(member.dues_rate), member.fee_override_by), (150.0, self.admin_user.email))
        self.assertIn("approval", member.fee_override_reason)
        self.assertEqual(member.application_dues_schedule, self.yearly.dues_schedule_template)

    def test_another_frequency_of_the_same_type_stops_too(self):
        """The chosen plan belongs to another type, so approval falls back to the plan of the approved one."""
        template = self._template_4908(self.yearly, "Annual", 100)
        name = self._apply_4908(self.monthly, 60, template)
        with self.assertRaises(AgreedDuesUnclear):
            self._approve_as(name)
        result = self._approve_as(name, agreed_amount=6)
        self.assert_bills_4908(result["member"], 6, "Monthly", self.monthly)

    def test_a_custom_frequency_of_another_length_stops_too(self):
        custom = {"custom_frequency_unit": "Months", "minimum": 5}
        three = self._type_4908("Three months 4908", "Custom", 50, custom_frequency_number=3, **custom)
        six = self._type_4908("Six months 4908", "Custom", 90, custom_frequency_number=6, **custom)
        plan = frappe.get_doc(SCHEDULE, three.dues_schedule_template)
        with self.assertRaises(AgreedDuesUnclear):
            self._approve_as(self._apply_4908(six, 60, plan))

    def test_the_amount_of_the_reviewer_goes_on_a_schedule_that_is_still_live(self):
        for approved, amount, frequency in ((self.monthly, 22, "Monthly"), (self.yearly, 150, "Annual")):
            with self.subTest(frequency=frequency):
                self.email = self._fresh_applicant_email()
                member = self._former_member_4908(self.monthly)
                schedule = frappe.db.get_value(SCHEDULE, {"member": member, "is_template": 0})
                frappe.db.set_value(SCHEDULE, schedule, "status", "Active")  # shortcut: it was left live
                name = self._apply_4908(self.monthly)
                self._approve_as(name, membership_type=approved.name, agreed_amount=amount)
                live = self._live_4908(member)
                self.assertEqual([(flt(s.dues_rate), s.billing_frequency) for s in live], [(amount, frequency)])

    def test_another_type_of_the_same_frequency_stops_too(self):
        other = self._type_4908("Other monthly 4908", "Monthly", 25, 5)
        name = self._apply_4908(self.monthly, 20)
        with self.assertRaises(AgreedDuesUnclear):
            self._approve_as(name, membership_type=other.name)

    def test_a_typed_zero_is_also_the_amount_of_the_first_invoice(self):
        paid = self._type_4908("Paid without minimum 4908", "Annual", 120, minimum=0)
        name = self._apply_4908(self.monthly, 20)
        result = self._approve_as(name, membership_type=paid.name, agreed_amount="0", create_invoice=True)
        self.assert_bills_4908(result["member"], 0, "Annual", paid)
        amounts = frappe.get_all("Sales Invoice", {"member": result["member"]}, pluck="grand_total")
        self.assertFalse([amount for amount in amounts if flt(amount)], amounts)

    def test_the_same_type_and_frequency_goes_on(self):
        template = self._template_4908(self.monthly, "Monthly", 18)
        result = self._approve_as(self._apply_4908(self.monthly, 20, template))
        self.assert_bills_4908(result["member"], 20, "Monthly", self.monthly)

    def test_a_typed_zero_is_an_amount_and_empty_is_not(self):
        for zero in (0, "0", "0.00"):
            with self.subTest(zero=zero):
                self.email = self._fresh_applicant_email()
                name = self._apply_4908(self.monthly, 20)
                for empty in (None, "", "  "):
                    with self.assertRaises(AgreedDuesUnclear):
                        self._approve_as(name, membership_type=self.free.name, agreed_amount=empty)
                result = self._approve_as(name, membership_type=self.free.name, agreed_amount=zero)
                self.assert_bills_4908(result["member"], 0, "Annual", self.free)

    def test_the_amount_is_checked_on_the_server(self):
        name = self._apply_4908(self.monthly, 20)
        number, negative, minimum = "must be a number", "cannot be negative", "below the minimum"
        for wrong, reason in (
            ("abc", number),
            ("nan", number),
            ("inf", number),
            ("-1", negative),
            (-5, negative),
            ("4.99", minimum),
        ):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(frappe.ValidationError, reason) as refused:
                self._approve_as(name, membership_type=self.yearly.name, agreed_amount=wrong)
            self.assertNotIn("Error creating membership", str(refused.exception), "checked before the approval")
        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 0)
        self.assertEqual(parse_agreed_amount("12.346"), 12.35)

    def test_an_amount_against_the_choice_of_the_applicant_is_refused(self):
        name = self._apply_4908(self.monthly, 20)
        with self.assertRaisesRegex(frappe.ValidationError, "Leave the amount empty"):
            self._approve_as(name, agreed_amount=25)
        self._approve_as(name, agreed_amount=20)

    def test_a_name_with_markup_stays_text_in_the_message(self):
        name = self._apply_4908(self.monthly, 20)
        # Shortcut: the forms may refuse such a name, the message must not depend on it
        frappe.db.set_value(SUBMISSION, name, "applicant_name", "<img src=x onerror=alert(1)>")
        for values in ({"membership_type": self.yearly.name}, {"agreed_amount": 25}):
            with self.assertRaises(frappe.ValidationError) as stopped:
                self._approve_as(name, **values)
            self.assertNotIn("<img", str(stopped.exception))
            self.assertIn("&lt;img", str(stopped.exception))

    def test_somebody_without_the_right_to_approve_gets_no_further_with_an_amount(self):
        name = self._apply_4908(self.monthly, 20)
        outsider = self.create_test_user_with_roles(
            email=f"outsider.{frappe.generate_hash(length=6)}@example.com", roles=["Verenigingen Member"]
        )
        with self.as_user(outsider.email), self.assertRaises(frappe.PermissionError):
            approve_application(name, membership_type=self.yearly.name, agreed_amount=1)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")

    def _dashboard_4908(self, name):
        """The answer of the chapter dashboard, which has no field for an amount."""
        from verenigingen.api.chapter_dashboard_api import quick_approve_application

        board = {"permissions": {"can_approve_members": True}}
        with (
            self.as_user(self.admin_user.email),
            patch("verenigingen.templates.pages.chapter_dashboard.get_user_board_role", return_value=board),
            patch("frappe.sendmail"),  # Mock justified: External Service - SMTP delivery
        ):
            try:
                return str(quick_approve_application(name))
            except frappe.ValidationError as refused:
                return str(refused)

    def test_the_dashboard_names_the_applicant_and_the_reason(self):
        """An application whose plan does not fit its type, and one with another amount than agreed earlier."""
        name = self._apply_4908(self.monthly, 60, self._template_4908(self.yearly, "Annual", 100))
        self.email = self._fresh_applicant_email()
        self._agreed_earlier_4908(40)
        for application, amount in ((name, "60.00"), (self._apply_4908(self.monthly), "40.00")):
            text = self._dashboard_4908(application)
            for words in ("Appr", amount, "Amount for this approval"):
                self.assertIn(words, text)
            self.assertEqual(frappe.db.get_value(SUBMISSION, application, "status"), "Pending Review")


class TestStaffForm4908(Rejoin4908):
    def test_the_same_type_and_frequency_continue_the_old_agreement(self):
        member = self._former_member_4908(self.monthly, 31)
        _membership, alerts = self._staff_form_4908(member, self.monthly)
        self.assert_bills_4908(member, 31, "Monthly", self.monthly)
        self.assertEqual(alerts, [])

    def test_a_leftover_import_amount_is_not_the_agreement(self):
        """An import without an amount leaves the minimum of the type on the Member."""
        member = self._former_member_4908(self.monthly, 31)
        frappe.db.set_value("Member", member, "csv_import_custom_fee", 5)
        self._staff_form_4908(member, self.monthly)
        self.assert_bills_4908(member, 31, "Monthly", self.monthly)

    def test_another_type_makes_no_schedule_and_tells_staff(self):
        member = self._former_member_4908(self.monthly, 31)
        frappe.clear_messages()
        membership, alerts = self._staff_form_4908(member, self.yearly)
        shown = [str(message) for message in frappe.get_message_log()]
        self.assertTrue([text for text in shown if "No dues are invoiced for this membership yet" in text], shown)
        self.assertEqual(self._live_4908(member), [])
        self.assertEqual(frappe.db.get_value("Membership", membership.name, ["status", "docstatus"]), ("Active", 1))
        self.assertEqual([a["member_name"] for a in alerts], [member])
        for words in ("31", "120", self.monthly.name, self.yearly.name):
            self.assertIn(words, alerts[0]["error"])

    def test_another_frequency_of_the_same_type_makes_no_schedule(self):
        member = self._former_member_4908(self.monthly, 31)
        template = frappe.get_doc(SCHEDULE, self.monthly.dues_schedule_template)
        frappe.db.set_value("Member", member, "application_dues_schedule", None)
        template.billing_frequency = "Annual"
        template.save()
        _membership, alerts = self._staff_form_4908(member, self.monthly)
        self.assertEqual(self._live_4908(member), [])
        self.assertEqual(len(alerts), 1)

    def test_a_custom_frequency_is_the_same_only_with_the_same_length(self):
        custom = self._type_4908(
            "Custom 4908", "Custom", 50, 5, custom_frequency_number=3, custom_frequency_unit="Months"
        )
        member = self._former_member_4908(custom, 60)
        self._staff_form_4908(member, custom)
        self.assert_bills_4908(member, 60, "Custom", custom)

        self.email = self._fresh_applicant_email()
        member = self._former_member_4908(custom, 60)
        template = frappe.get_doc(SCHEDULE, custom.dues_schedule_template)
        template.custom_frequency_number = 6
        template.save()
        _membership, alerts = self._staff_form_4908(member, custom)
        self.assertEqual(self._live_4908(member), [])
        self.assertEqual(len(alerts), 1)

    def test_a_free_member_who_returns_to_the_same_type_stays_free(self):
        member = self._former_member_4908(self.free)
        _membership, alerts = self._staff_form_4908(member, self.free)
        self.assert_bills_4908(member, 0, "Annual", self.free)
        self.assertEqual(alerts, [])

    def _assert_free_member_is_a_question_4908(self, member, membership_type):
        _membership, alerts = self._staff_form_4908(member, membership_type)
        self.assertEqual(self._live_4908(member), [])
        self.assertEqual(len(alerts), 1)

    def test_a_free_member_who_returns_to_another_type_is_a_question(self):
        """Also if the other type is free: nobody agreed on it."""
        also_free = self._type_4908("Also free 4908", "Monthly", 0, minimum=0)
        for returns_to in (self.monthly, also_free):
            with self.subTest(returns_to=returns_to.name):
                self.email = self._fresh_applicant_email()
                member = self._former_member_4908(self.free)
                self._assert_free_member_is_a_question_4908(member, returns_to)

    def test_a_free_member_whose_type_has_a_price_now_is_a_question(self):
        member = self._former_member_4908(self.free)
        template = frappe.get_doc(SCHEDULE, self.free.dues_schedule_template)
        template.update({"dues_rate": 50, "suggested_amount": 50})
        template.save()
        self._assert_free_member_is_a_question_4908(member, self.free)


class TestMemberWhoNeverLeft4908(Rejoin4908):
    def test_amount_and_frequency_stay_together(self):
        """What the schedule does with another type is decided in #4864; the number alone never moves."""
        member = self._approve_as(self._apply_4908(self.monthly, 31))["member"]
        old = frappe.get_doc("Membership", {"member": member, "docstatus": 1})
        old.db_set("status", "Cancelled")  # shortcut: only the membership ends, the schedule stays live
        self._staff_form_4908(member, self.yearly)
        live = self._live_4908(member)
        self.assertEqual([(flt(s.dues_rate), s.billing_frequency) for s in live], [(31.0, "Monthly")])


class TestScheduleLeftOver4908(Rejoin4908):
    """The old schedule is still there when the member applies again."""

    def _left_over_4908(self, status="Active", more=0):
        """Pays 8, the minimum rises to 10, the member leaves, and the schedule is still there."""
        self.monthly = self._type_4908("Monthly 4908", "Monthly", 15, minimum=5)
        member = self._approve_as(self._apply_4908(self.monthly, 8))["member"]
        schedule = frappe.db.get_value(SCHEDULE, {"member": member, "is_template": 0})
        for _number in range(more):
            extra = frappe.copy_doc(frappe.get_doc(SCHEDULE, schedule))
            extra.update({"schedule_name": f"Extra 4908 {member}", "status": "Cancelled"})
            extra.insert()
        self.raise_minimum_4908(self.monthly)
        self._leave_4908(member)
        # Shortcut: a termination before #4965 left the schedule as it was
        for name in frappe.get_all(SCHEDULE, {"member": member, "is_template": 0}, pluck="name"):
            frappe.db.set_value(SCHEDULE, name, "status", status if name == schedule else "Active")
        self.assertEqual(len(self._live_4908(member)), 1 + more, "fixture: what is left over")
        self.assertEqual({row.dues_rate for row in self._live_4908(member)}, {8})
        return member

    def assert_invoices_4908(self, member, amount, frequency, membership_type):
        """The schedule, the first invoice, and the one of the next period."""
        live = self.assert_bills_4908(member, amount, frequency, membership_type)
        schedule = frappe.get_doc(SCHEDULE, live.name)
        self.assertEqual(schedule.status, "Active")
        self.assertEqual(
            schedule.membership,
            frappe.db.get_value("Membership", {"member": member, "status": "Active", "docstatus": 1}),
        )
        with freeze_time(getdate(schedule.next_invoice_date)):
            second = schedule.generate_invoice()
        self.assertTrue(second, "the second period is invoiced")
        invoices = frappe.get_all("Sales Invoice", {"member": member}, ["grand_total", "custom_coverage_start_date"])
        self.assertEqual([flt(row.grand_total) for row in invoices], [amount, amount], invoices)
        for row in invoices:
            self.assertGreaterEqual(getdate(row.custom_coverage_start_date), getdate(today()))

    def test_the_applicant_gets_the_amount_they_saw_or_typed(self):
        for typed, billed in ((None, 15), (22, 22)):
            with self.subTest(typed=typed):
                self.email = self._fresh_applicant_email()
                member = self._left_over_4908()
                self._approve_as(self._apply_4908(self.monthly, typed), create_invoice=True)
                self.assert_invoices_4908(member, billed, "Monthly", self.monthly)

    def test_the_amount_of_the_reviewer_counts(self):
        member = self._left_over_4908()
        name = self._apply_4908(self.monthly)
        self._approve_as(name, membership_type=self.yearly.name, agreed_amount=150, create_invoice=True)
        self.assert_invoices_4908(member, 150, "Annual", self.yearly)

    def test_a_paused_or_suspended_schedule_is_active_again(self):
        for status in ("Paused", "Suspended"):
            with self.subTest(status=status):
                self.email = self._fresh_applicant_email()
                member = self._left_over_4908(status)
                self._approve_as(self._apply_4908(self.monthly), create_invoice=True)
                self.assert_invoices_4908(member, 15, "Monthly", self.monthly)

    def test_of_more_than_one_only_one_goes_on(self):
        member = self._left_over_4908(more=1)
        self._approve_as(self._apply_4908(self.monthly), create_invoice=True)
        self.assert_invoices_4908(member, 15, "Monthly", self.monthly)

    def test_an_agreement_on_a_schedule_left_over_asks_the_reviewer(self):
        member = self._left_over_4908()
        self._staff_amount_4908(member, 8)
        name = self._apply_4908(self.monthly)
        self.assert_asks_the_reviewer_4908(name, member, 8, live=1)
        self._approve_as(name, agreed_amount=12, create_invoice=True)
        self.assert_invoices_4908(member, 12, "Monthly", self.monthly)

    def test_only_an_application_and_only_an_earlier_schedule(self):
        """UNIT-LEVEL: a retry finds the schedule of its own membership, and an import has no application."""
        member = self._approve_as(self._apply_4908(self.monthly, 8))["member"]
        membership = frappe.get_doc("Membership", {"member": member, "docstatus": 1})
        schedule = self._live_4908(member)[0].name
        frappe.db.set_value(SCHEDULE, schedule, "last_invoice_date", today())
        member_doc = frappe.get_doc("Member", member)
        earlier = frappe._dict(name="earlier", membership_type=self.monthly.name, start_date=today())
        for of, from_application in ((membership, True), (earlier, False)):
            with self.subTest(from_application=from_application):
                MembershipCreationService()._ensure_dues_schedule_exists(
                    member_doc, of, self.monthly, from_application=from_application
                )
                row = frappe.db.get_value(SCHEDULE, schedule, ["dues_rate", "last_invoice_date"])
                self.assertEqual(row, (8, getdate(today())))
        self.assertEqual(len(left_over_schedules(member)), 1)
        frappe.db.set_value(SCHEDULE, schedule, "test_mode", 1)
        self.assertEqual(left_over_schedules(member), [])


class TestFirstInvoiceIsTheNewAgreement5041(Rejoin4908):
    def test_the_first_invoice_and_the_schedule_have_the_standard_amount_of_the_new_application(self):
        """Member.dues_rate still has the amount of the old schedule; nobody chose it for the new one."""
        cases = (
            (self.monthly, None, self.yearly, 120),
            (self.yearly, None, self.monthly, 15),
            (self.monthly, 31, self.yearly, 120),
            (self.yearly, 31, self.monthly, 15),
            (self.monthly, 31, self.monthly, 15),
        )
        for deleted in (False, True):
            for old, on_schedule, new, expected in cases:
                with self.subTest(old=old.name, on_schedule=on_schedule, new=new.name, deleted=deleted):
                    self.email = self._fresh_applicant_email()
                    member = self._approve_as(self._apply_4908(old))["member"]
                    schedule = frappe.get_doc(SCHEDULE, {"member": member, "is_template": 0})
                    if on_schedule:
                        schedule.dues_rate = on_schedule
                        schedule.save()
                    self._leave_4908(member)
                    if deleted:
                        delete_dues_schedule_with_backlink_cleanup(schedule.name, member)
                    left = flt(on_schedule or schedule.dues_rate)
                    self.assertEqual(flt(frappe.db.get_value("Member", member, "dues_rate")), left, "fixture")
                    self._approve_as(self._apply_4908(new), create_invoice=True)
                    frequency = "Annual" if new is self.yearly else "Monthly"
                    self.assert_bills_4908(member, expected, frequency, new)
                    self.assertEqual(self._invoiced_4908(member), [expected])


class TestLifetimeIsPaidOnce4908(Rejoin4908):
    """A Lifetime membership has no dues schedule (#4450), so the first invoice is its only one."""

    def setUp(self):
        super().setUp()
        self.lifetime = self._type_4908("Lifetime 4908", "Annual", 300, minimum=0)
        frappe.db.set_value("Membership Type", self.lifetime.name, "billing_period", "Lifetime")

    def assert_pays_once_4908(self, result, amount):
        """The invoice of the approval, and what a retry of a failed invoice would bill."""
        member = result["member"]
        self.assertEqual(self._live_4908(member), [])
        self.assertEqual(self._invoiced_4908(member), [amount])
        membership = frappe.get_doc(
            "Membership", {"member": member, "docstatus": 1, "membership_type": self.lifetime.name}
        )
        MembershipCreationService()._create_membership_invoice(
            frappe.get_doc("Member", member), membership, frappe.get_doc("Membership Type", self.lifetime.name)
        )
        self.assertEqual(self._invoiced_4908(member), [amount, amount], "a retry")

    def test_the_old_amount_per_month_is_not_the_price_of_a_lifetime(self):
        for case in ("standard", "chosen", "amendment"):
            with self.subTest(case=case):
                self.email = self._fresh_applicant_email()
                if case == "amendment":
                    member = self._agreed_earlier_4908(40)
                else:
                    member = self._former_member_4908(self.monthly, 31 if case == "chosen" else None)
                self.assert_pays_once_4908(
                    self._approve_as(self._apply_4908(self.lifetime), create_invoice=True), 300
                )
                self.assertFalse(flt(frappe.db.get_value("Member", member, "dues_rate")))

    def test_an_amount_chosen_for_a_lifetime_is_billed_once(self):
        self._former_member_4908(self.monthly, 31)
        result = self._approve_as(self._apply_4908(self.lifetime, 500), create_invoice=True)
        self.assert_pays_once_4908(result, 500)
        self.assertEqual(flt(frappe.db.get_value("Member", result["member"], "dues_rate")), 500)

    def test_the_amount_of_the_reviewer_for_a_lifetime_is_billed_once(self):
        for amount in (0, 450, 300):  # 0 first: later ERPNext has a price for it (#4728)
            with self.subTest(amount=amount):
                self.email = self._fresh_applicant_email()
                name = self._apply_4908(self.monthly, 31)
                result = self._approve_as(
                    name, membership_type=self.lifetime.name, agreed_amount=amount, create_invoice=True
                )
                self.assert_pays_once_4908(result, amount)
                self.assertEqual(flt(frappe.db.get_value("Member", result["member"], "dues_rate")), amount)

    def test_the_amount_of_a_lifetime_is_not_that_of_a_running_schedule(self):
        """The first invoice reads the schedule, but not the one of another membership of the member."""
        self._former_member_4908(self.monthly, 31)
        name = self._apply_4908(self.lifetime)
        member = self._approve_as(name)["member"]
        schedule = frappe.db.get_value(SCHEDULE, {"member": member, "is_template": 0})
        # Shortcut: the member also has a membership with a schedule
        frappe.db.set_value(SCHEDULE, schedule, "status", "Active")
        MembershipCreationService()._create_membership_invoice(
            frappe.get_doc("Member", member),
            frappe.get_doc("Membership", {"member": member, "membership_type": self.lifetime.name}),
            frappe.get_doc("Membership Type", self.lifetime.name),
        )
        self.assertEqual(self._invoiced_4908(member), [300])


class TestWhatTheFormsSend4908(Rejoin4908):
    """/apply_for_membership sends the amount it shows, also if nobody chose it."""

    def test_the_shown_standard_amount_is_no_choice(self):
        name = self._apply_4908(self.monthly)
        payload = json.loads(frappe.db.get_value(SUBMISSION, name, "payload"))
        self.assertEqual(flt(payload["custom_contribution_fee"]), 15, "fixture: the form sends the amount")
        result = self._approve_as(name, membership_type=self.yearly.name)
        self.assert_bills_4908(result["member"], 120, "Annual", self.yearly)
        self.assertFalse(frappe.db.get_value("Member", result["member"], "application_custom_fee"))

    def test_the_standard_amount_of_another_plan_of_the_type(self):
        template = self._template_4908(self.monthly, "Quarterly", 30)
        result = self._approve_as(self._apply_4908(self.monthly, template=template))
        self.assert_bills_4908(result["member"], 30, "Quarterly", self.monthly)
        self.email = self._fresh_applicant_email()
        name = self._apply_4908(self.monthly, 15, template)  # 15 is the standard per month, not per quarter
        with self.assertRaises(AgreedDuesUnclear):
            self._approve_as(name, membership_type=self.yearly.name)

    def test_zero_for_a_paid_type_is_a_choice_the_reviewer_must_confirm(self):
        name = self._apply_4908(self.monthly, 0)
        for approved in (self.monthly, self.yearly):
            with self.subTest(approved=approved.name), self.assertRaises(AgreedDuesUnclear):
                self._approve_as(name, membership_type=approved.name)
        result = self._approve_as(name, agreed_amount=15)
        self.assert_bills_4908(result["member"], 15, "Monthly", self.monthly)

    def test_a_plan_without_a_rate_bills_the_suggested_amount_that_the_form_shows(self):
        frappe.db.set_value(SCHEDULE, self.monthly.dues_schedule_template, {"dues_rate": 0, "suggested_amount": 11})
        result = self._approve_as(self._apply_4908(self.monthly))
        self.assert_bills_4908(result["member"], 11, "Monthly", self.monthly)

    def test_a_zero_for_a_plan_without_a_rate_must_be_confirmed(self):
        """The form shows and sends the suggested amount of such a plan (#4961), so a 0 is not from the form."""
        frappe.db.set_value(SCHEDULE, self.monthly.dues_schedule_template, {"dues_rate": 0, "suggested_amount": 11})
        name = self._apply_4908(self.monthly, 0)
        with self.assertRaises(AgreedDuesUnclear):
            self._approve_as(name)
        self.assert_bills_4908(self._approve_as(name, agreed_amount=11)["member"], 11, "Monthly", self.monthly)

    def test_the_plan_of_another_type_does_not_make_its_amount_a_standard(self):
        """A request that was made by hand: a paid type with the plan of a free one."""
        plan = frappe.get_doc(SCHEDULE, self.free.dues_schedule_template)
        name = self._apply_4908(self.monthly, 0, plan)
        with self.assertRaises(AgreedDuesUnclear):
            self._approve_as(name)

    def test_what_was_picked_on_the_short_form_is_a_choice(self):
        """/word-lid preselects no amount. Only a Fixed plan shows its amount without a choice."""
        name = self._short_4908(amount="15")
        with self.assertRaises(AgreedDuesUnclear):
            self._approve_as(name, membership_type=self.yearly.name)
        with self.assertRaisesRegex(frappe.ValidationError, "Leave the amount empty"):
            self._approve_as(name, agreed_amount=20)
        self.assert_bills_4908(self._approve_as(name)["member"], 15, "Monthly", self.monthly)

        self.email = self._fresh_applicant_email()
        name = self._short_4908(amount="15", mode="Fixed")
        result = self._approve_as(name, membership_type=self.yearly.name)
        self.assert_bills_4908(result["member"], 120, "Annual", self.yearly)

    def test_a_free_type_on_the_full_form(self):
        result = self._approve_as(self._apply_4908(self.free))
        self.assert_bills_4908(result["member"], 0, "Annual", self.free)
        self.email = self._fresh_applicant_email()
        result = self._approve_as(self._apply_4908(self.free), membership_type=self.monthly.name)
        self.assert_bills_4908(result["member"], 15, "Monthly", self.monthly)

    def test_the_free_housemate_form(self):
        for approved, amount, frequency in ((None, 0, "Annual"), (self.monthly, 15, "Monthly")):
            with self.subTest(approved=approved and approved.name):
                self.email = self._fresh_applicant_email()
                name = self._stage_short_and_confirm(
                    door_fields={
                        "form_shape": "Housemate",
                        "monthly_dues_template": None,
                        "membership_type": self.free.name,
                    },
                    housemate_of_name="Piet Payer",
                    housemate_confirmed="1",
                    amount="",
                    iban="",
                    consent="",
                    magazine_delivery="",
                    starter_guide_delivery="",
                )
                other = {"membership_type": approved.name} if approved else {}
                result = self._approve_as(name, **other)
                self.assert_bills_4908(result["member"], amount, frequency, approved or self.free)


class TestPreview4908(Rejoin4908):
    def _dues_row_4908(self, name):
        with self.as_user(self.admin_user.email):
            rows = {row["field"]: row for row in get_application_changes(name)}
        self.assertNotIn("dues_rate", rows, "the bare number says nothing about the frequency")
        return rows.get("dues")

    def test_the_preview_shows_amount_frequency_and_type_and_approval_does_that(self):
        member = self._former_member_4908(self.monthly, 31)
        name = self._apply_4908(self.yearly)
        row = self._dues_row_4908(name)
        for words in ("31", "Monthly", self.monthly.name):
            self.assertIn(words, row["current"])
        for words in ("120", "Annual", self.yearly.name):
            self.assertIn(words, row["proposed"])
        self._approve_as(name)
        self.assert_bills_4908(member, 120, "Annual", self.yearly)

    def test_the_preview_says_that_a_sent_zero_or_another_frequency_will_stop(self):
        yearly_plan = self._template_4908(self.yearly, "Annual", 100)
        for amount, template in ((0, None), (60, yearly_plan)):
            with self.subTest(amount=amount):
                self.email = self._fresh_applicant_email()
                self._former_member_4908(self.monthly, 31)
                name = self._apply_4908(self.monthly, amount, template)
                with self.as_user(self.admin_user.email):
                    dues = {row["field"]: row for row in get_application_changes(name)}["dues"]
                with self.assertRaises(AgreedDuesUnclear) as stopped:
                    self._approve_as(name)
                self.assertEqual(dues["proposed"], str(stopped.exception))

    def test_nothing_is_shown_if_nothing_changes(self):
        self._former_member_4908(self.monthly, 31)
        self.assertIsNone(self._dues_row_4908(self._apply_4908(self.monthly, 31)))


class TestImport4908(Rejoin4908):
    def _import_4908(self, member, membership_type, amount, period):
        from verenigingen.services.csv_import.membership_import_service import get_membership_import_service

        row = {
            "membership_type": membership_type.name,
            "payment_period": period,
            "member_since": today(),
            "dues_rate": amount,
        }
        return get_membership_import_service().create_membership_from_csv(frappe.get_doc("Member", member), row)

    def test_the_amount_of_the_row_counts_if_its_frequency_fits(self):
        member = self._former_member_4908(self.monthly, 31)
        self._import_4908(member, self.yearly, 200, "Jaarlijks")
        self.assert_bills_4908(member, 200, "Annual", self.yearly)

    def test_an_amount_per_month_is_not_billed_per_year(self):
        member = self._former_member_4908(self.monthly, 31)
        self.expectErrorLog("")
        with self.assertRaisesRegex(frappe.ValidationError, "Monthly"):
            self._import_4908(member, self.yearly, 20, "Maandelijks")
        self.assertEqual(self._live_4908(member), [])

    def test_a_row_without_an_amount_does_not_move_the_old_number(self):
        member = self._former_member_4908(self.monthly, 31)
        self.expectErrorLog("")
        with self.assertRaises(frappe.ValidationError):
            self._import_4908(member, self.yearly, None, "Jaarlijks")
        self.assertEqual(self._live_4908(member), [])
