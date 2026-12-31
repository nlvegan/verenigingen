# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""An amendment to a type with another frequency says how often the amount is billed (#4933).

Empty still means "the frequency the member has" (#1937). But if the new type is normally billed at another
one, somebody has to say so before the amendment is made. Through to the invoice.
"""

from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from frappe.utils import add_days, flt, getdate, today

from verenigingen.services.approval import ContributionAmendmentApprovalService
from verenigingen.services.billing.bulk_invoice_generation_service import (
    get_bulk_invoice_generation_service,
)
from verenigingen.services.billing.sepa_return_dunning_service import (
    COUNTED,
    record_failed_collection,
    reset_failures_after_clean_window,
)
from verenigingen.templates.pages import membership_adjustment
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault, is_write_statement
from verenigingen.tests.fixtures.singleton_backup import committing_backup_singleton
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.schedule_frequency_fixture import ScheduleFrequencyFixtureMixin
from verenigingen.verenigingen.doctype.contribution_amendment_request.contribution_amendment_request import (
    get_amendment_billing,
    process_pending_amendments,
)
from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule import (
    MembershipDuesSchedule,
)

CAR = "Contribution Amendment Request"
SCHEDULE = "Membership Dues Schedule"


class TestAmendmentNamesTheFrequency4933(ScheduleFrequencyFixtureMixin, VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self._new_member_4933()

    def _new_member_4933(self):
        """Also for the next round of a loop: a second setUp would forget what must be cleaned up."""
        self.member = self._create_schedule_test_member("AmendNames")
        self.membership = self._submit_membership_via_template(
            self.member, "Monthly", "Monthly", start_date=today()
        )
        self.yearly = self._type_4933("Annual")

    def _type_4933(self, frequency, billing_period="Annual"):
        mtype = self.create_test_membership_type(billing_period=billing_period)
        template = frappe.get_doc(SCHEDULE, {"is_template": 1, "membership_type": mtype.name})
        template.update({"billing_frequency": frequency})
        if frequency == "Custom":
            template.update({"custom_frequency_number": 2, "custom_frequency_unit": "Months"})
        template.save()
        return mtype.name

    def _set_schedule_4933(self, **values):
        frappe.db.set_value(SCHEDULE, {"member": self.member.name, "is_template": 0}, values)

    def _new_4933(self, mtype=None, **values):
        return frappe.get_doc(
            {
                "doctype": CAR,
                "membership": self.membership.name,
                "member": self.member.name,
                "amendment_type": "Membership Type Change",
                "requested_membership_type": mtype or self.yearly,
                "requested_amount": 120,
                "reason": "test",
                "effective_date": today(),
                **values,
            }
        )

    def _insert_4933(self, *args, **values):
        doc = self._new_4933(*args, **values).insert()
        self.track_doc(CAR, doc.name)
        return doc

    def _made_before_4933(self, **values):
        """A pending amendment from before this rule: no frequency was asked."""
        doc = self._insert_4933(replacement_billing_frequency="Monthly", **values)
        frappe.db.set_value(CAR, doc.name, "replacement_billing_frequency", None)
        return frappe.get_doc(CAR, doc.name)

    def _invoice_4933(self, doc):
        """Approve and apply; (amount, months) of the next invoice."""
        if doc.status == "Pending Approval":
            doc.approve_amendment()
        result = doc.apply_amendment()
        self.assertEqual(result["status"], "success", result)
        doc.reload()
        return self._invoice_of_4933(doc.new_dues_schedule)

    def _invoice_of_4933(self, schedule):
        invoice = frappe.get_doc(SCHEDULE, schedule).generate_invoice(force=True)
        self.track_doc("Sales Invoice", invoice.name)
        start = getdate(invoice.custom_coverage_start_date)
        after = getdate(add_days(invoice.custom_coverage_end_date, 1))
        return flt(invoice.grand_total), (after.year - start.year) * 12 + after.month - start.month

    def assert_refused_4933(self, call, *words):
        with self.assertRaises(frappe.ValidationError) as refused:
            call()
        for word in (*words, "120.00"):
            self.assertIn(word, str(refused.exception))

    def test_without_a_frequency_it_is_refused(self):
        self.assert_refused_4933(self._new_4933().insert, "per month", "per year", self.yearly)

    def test_the_present_frequency_can_be_chosen(self):
        doc = self._insert_4933(replacement_billing_frequency="Monthly")
        self.assertEqual(self._invoice_4933(doc), (120.0, 1))

    def test_the_usual_frequency_can_be_chosen(self):
        doc = self._insert_4933(replacement_billing_frequency="Annual")
        self.assertEqual(self._invoice_4933(doc), (120.0, 12))

    def test_nothing_is_asked_if_the_frequency_is_the_same(self):
        doc = self._insert_4933(self._type_4933("Monthly"))
        self.assertFalse(doc.replacement_billing_frequency)
        self.assertEqual(self._invoice_4933(doc), (120.0, 1))

    def test_a_fee_change_with_another_type_is_refused_too(self):
        self.assert_refused_4933(self._new_4933(amendment_type="Fee Change").insert, "per month", "per year")
        self._insert_4933(amendment_type="Fee Change", requested_membership_type=None)

    def test_a_fee_change_that_names_the_same_type_asks_nothing(self):
        """It changes only the amount, and a frequency may not be given there."""
        self._set_schedule_4933(billing_frequency="Quarterly")
        doc = self._insert_4933(self.membership.membership_type, amendment_type="Fee Change")
        self.assertEqual(get_amendment_billing(doc.as_json())["billed"], "€ 120.00 per quarter")

    def test_a_paused_schedule_counts_and_no_schedule_asks_nothing(self):
        self._set_schedule_4933(status="Paused")
        self.assert_refused_4933(self._new_4933().insert, "per month")
        self._set_schedule_4933(status="Cancelled")
        doc = self._insert_4933()
        self.assertEqual(get_amendment_billing(doc.as_json())["billed"], "€ 120.00 per year")

    def test_without_an_amount_the_minimum_is_named(self):
        frappe.db.set_value("Membership Type", self.yearly, "minimum_amount", 120)
        self.assert_refused_4933(self._new_4933(requested_amount=None).insert)

    def test_a_type_without_a_template_uses_its_billing_period(self):
        frappe.db.set_value("Membership Type", self.yearly, "dues_schedule_template", None)
        self.assert_refused_4933(self._new_4933().insert, "per year")
        frappe.db.set_value("Membership Type", self.yearly, "billing_period", None)
        frappe.clear_document_cache("Membership Type", self.yearly)
        self._insert_4933()

    def test_custom_frequencies(self):
        two_months = self._type_4933("Custom", billing_period="Monthly")
        self.assert_refused_4933(self._new_4933(two_months).insert, "every 2 months", "per month")

        # The field has no "Custom", so the present frequency cannot be filled in: not refused, but shown.
        self._set_schedule_4933(
            billing_frequency="Custom", custom_frequency_number=2, custom_frequency_unit="Months"
        )
        self.assertFalse(get_amendment_billing(self._new_4933(two_months).as_json())["ask"])
        doc = self._insert_4933()
        billing = get_amendment_billing(doc.as_json())
        self.assertTrue(billing["ask"])
        self.assertEqual(billing["billed"], "€ 120.00 every 2 months")
        self.assertEqual([option["value"] for option in billing["options"]], ["Custom", "Annual"])
        self._set_schedule_4933(custom_frequency_number=3)
        billing = get_amendment_billing(self._new_4933(two_months).as_json())
        self.assertEqual((billing["present"], billing["usual"]), ("every 3 months", "every 2 months"))

    # ------------------------------------------------------------------ the hourly job

    def _hourly_jobs_4933(self, times=2):
        """Returns the messages to staff."""
        # Mock justified: External Service - who gets the mail depends on the users of the site
        with patch(
            f"{process_pending_amendments.__module__}.notify_administrators", return_value={"success": True}
        ) as notify:
            for _i in range(times):
                process_pending_amendments()
        return [call.kwargs for call in notify.call_args_list if self.member.name in call.kwargs["message"]]

    def _every_two_months_4933(self):
        self._set_schedule_4933(
            billing_frequency="Custom", custom_frequency_number=2, custom_frequency_unit="Months"
        )

    def _live_4933(self):
        return frappe.get_all(
            SCHEDULE,
            {"member": self.member.name, "is_template": 0, "status": ["!=", "Cancelled"]},
            ["name", "dues_rate", "billing_frequency", "custom_frequency_number", "custom_frequency_unit"],
        )

    def _invoice_of_live_4933(self):
        (live,) = self._live_4933()
        return self._invoice_of_4933(live.name)

    def test_the_hourly_job_keeps_every_two_months(self):
        self._every_two_months_4933()
        doc = self._insert_4933(amendment_type="Fee Change")
        self.assertEqual(doc.status, "Approved")
        self.assertEqual(self._hourly_jobs_4933(), [])
        self.assertEqual(frappe.db.get_value(CAR, doc.name, "status"), "Applied")
        self.assertEqual(self._invoice_of_live_4933(), (120.0, 2))

    def test_without_a_schedule_the_custom_frequency_of_the_type_is_used(self):
        self._set_schedule_4933(status="Cancelled")
        doc = self._insert_4933(self._type_4933("Custom", billing_period="Monthly"))
        self.assertEqual(self._invoice_4933(doc), (120.0, 2))

    def test_if_the_new_schedule_fails_the_old_one_stays_and_staff_hear_it_once_a_day(self):
        doc = self._insert_4933(amendment_type="Fee Change", replacement_billing_frequency="Annual")
        before = self._live_4933()
        self.expectErrorLog("Amendment Dues Schedule Error")
        # Mock justified: fault injection, after the old schedule was cancelled
        with patch.object(MembershipDuesSchedule, "validate", side_effect=frappe.ValidationError("schedule-boom-4933")):
            (told,) = self._hourly_jobs_4933()
        self.assertEqual(self._live_4933(), before)
        self.assertIn("schedule-boom-4933", told["message"])
        self.assertIn(doc.name, told["message"])
        doc.reload()
        self.assertEqual(doc.status, "Approved", "the job tries again")
        self.assertIn("schedule-boom-4933", doc.internal_notes)

        self.assertEqual(self._hourly_jobs_4933(1), [])
        self.assertEqual(self._invoice_of_live_4933(), (120.0, 12))

    def test_staff_hear_it_if_applying_raises(self):
        doc = self._insert_4933(amendment_type="Fee Change", replacement_billing_frequency="Annual")
        # Mock justified: fault injection, an error outside the part that is rolled back
        with patch.object(
            ContributionAmendmentApprovalService, "apply_amendment", side_effect=RuntimeError("boom-4933")
        ):
            (told,) = self._hourly_jobs_4933()
        self.assertIn(doc.name, told["message"])
        self.assertIn("boom-4933", told["message"])

    def _with_a_login_4933(self):
        """The member has a user, and the yearly type its own role profile."""
        user = self.create_test_user(f"amend{frappe.generate_hash(length=6)}@test.invalid", ["Verenigingen Member"])
        frappe.db.set_value("Member", self.member.name, "user", user.name)
        profile = frappe.get_doc(
            {"doctype": "Role Profile", "role_profile": f"Yearly 4933 {frappe.generate_hash(length=6)}"}
        ).insert()
        self.track_doc("Role Profile", profile.name)
        frappe.db.set_value("Membership Type", self.yearly, "role_profile", profile.name)
        return user.name

    def _stored_4933(self, request):
        """What the database holds of everything that an amendment writes."""
        membership = frappe.db.get_value("Membership", self.membership.name, "membership_type")
        member = frappe.db.get_value(
            "Member", self.member.name, ["dues_rate", "current_membership_type"], as_dict=True
        )
        history = frappe.db.count("Member Fee Change History", {"parent": self.member.name})
        status = frappe.db.get_value(CAR, request, "status")
        return self._live_4933(), membership, member, history, status

    def _writes_from_4933(self, request):
        """Selects the writes from the moment that the job reads this request."""
        begun = []

        def selected(text, args):
            if not begun and request in f"{text} {args!r}":
                begun.append(True)
            return bool(begun) and is_write_statement(text)

        return selected

    def test_a_real_lock_error_undoes_everything_and_the_job_tries_again(self):
        """In the hourly job: nothing is written, staff get no message, and an hour later it is applied.
        The request of another member, applied just before in the same run, stays applied."""
        places = (
            ("Membership Type Change", "_update_member_role_profile"),
            ("Membership Type Change", "update_schedule_for_type_change"),
            ("Fee Change", "cancel_schedule"),
            ("Fee Change", "update_member_current_dues_schedule"),
            ("Fee Change", "_update_member_fee_fields"),
        )
        # A timeout there is made good by the save of the member; a deadlock has undone everything
        only_a_deadlock = (("Membership Type Change", "update_member_dues_rate"),)
        for code in (1205, 1213):
            for amendment_type, place in places + (only_a_deadlock if code == 1213 else ()):
                with self.subTest(code=code, place=place):
                    # Applied first; the job stores the outcome per request, and with it all that is made here
                    earlier = self._insert_4933(
                        amendment_type="Fee Change", requested_membership_type=None, requested_amount=130
                    )
                    if earlier.status != "Approved":
                        earlier.approve_amendment()
                    self._new_member_4933()
                    user = self._with_a_login_4933()
                    doc = self._insert_4933(
                        amendment_type=amendment_type, replacement_billing_frequency="Annual"
                    )
                    if doc.status != "Approved":
                        doc.approve_amendment()
                    before = self._stored_4933(doc.name)
                    self.expectErrorLog("Amendment Processing Lock Error")
                    # Its first write is for the old schedule, the second one for the new
                    skip = int(place == "update_member_current_dues_schedule")
                    with driver_fault(
                        code,
                        frames={place},
                        predicate=self._writes_from_4933(doc.name),
                        skip=skip,
                        rollback_sql="ROLLBACK",
                    ) as fired:
                        told = self._hourly_jobs_4933(1)
                    self.assertTrue(fired, "the fault was never reached")
                    self.assertEqual(self._stored_4933(doc.name), before)
                    self.assertEqual(before[-1], "Approved")
                    self.assertEqual(frappe.db.get_value(CAR, earlier.name, "status"), "Applied")
                    self.assertEqual(told, [])

                    self._hourly_jobs_4933(1)
                    self.assertEqual(frappe.db.get_value(CAR, doc.name, "status"), "Applied")
                    if amendment_type == "Membership Type Change":
                        profile = frappe.db.get_value("Membership Type", self.yearly, "role_profile")
                        self.assertIn(profile, [row.role_profile for row in frappe.get_doc("User", user).role_profiles])
                    self.assertEqual(self._invoice_of_live_4933(), (120.0, 12))

    def test_a_real_lock_error_reaches_somebody_who_applies_it_by_hand(self):
        self._with_a_login_4933()
        for code in (1205, 1213):
            with self.subTest(code=code):
                doc = self._insert_4933(replacement_billing_frequency="Annual")
                doc.approve_amendment()
                before = self._stored_4933(doc.name)
                frappe.db.savepoint("request_4933")  # stands for the start of the request
                with driver_fault(
                    code,
                    frames={"_update_member_role_profile"},
                    write_only=True,
                    rollback_sql="ROLLBACK TO SAVEPOINT request_4933",
                ) as fired:
                    with self.assertRaises((frappe.QueryTimeoutError, frappe.QueryDeadlockError)):
                        doc.apply_amendment()
                self.assertTrue(fired)
                self.assertEqual(self._stored_4933(doc.name), before)
                frappe.delete_doc(CAR, doc.name, force=True)

    # ------------------------------------------------------------------ every live schedule

    def test_a_schedule_in_dunning_is_asked_about_changed_and_stays_in_dunning(self):
        for status in ("Grace Period", "Suspended", "Payment Plan Active"):
            for amendment_type in ("Membership Type Change", "Fee Change"):
                with self.subTest(status=status, amendment_type=amendment_type):
                    self._new_member_4933()
                    suspended = int(status == "Suspended")
                    until = add_days(today(), 9)
                    self._set_schedule_4933(
                        status=status, grace_period_until=until, suspended_by_dunning=suspended
                    )
                    self.assert_refused_4933(
                        self._new_4933(amendment_type=amendment_type).insert, "per month", "per year"
                    )
                    doc = self._insert_4933(
                        amendment_type=amendment_type, replacement_billing_frequency="Annual"
                    )
                    if doc.status != "Approved":
                        doc.approve_amendment()
                    self.assertEqual(doc.apply_amendment()["status"], "success")
                    (live,) = self._live_4933()
                    self.assertEqual((live.dues_rate, live.billing_frequency), (120, "Annual"))
                    kept = frappe.db.get_value(
                        SCHEDULE, live.name, ["status", "grace_period_until", "suspended_by_dunning"], as_dict=True
                    )
                    self.assertEqual(
                        (kept.status, getdate(kept.grace_period_until), kept.suspended_by_dunning),
                        (status, getdate(until), suspended),
                    )

    # ------------------------------------------------------------------ and is billed again after dunning

    def _amend_in_dunning_4933(self, status):
        """While the schedule has this status; the amendment is applied by the hourly job."""
        schedule = frappe.db.get_value(SCHEDULE, {"member": self.member.name, "is_template": 0})
        self.assertEqual(frappe.db.get_value(SCHEDULE, schedule, "status"), status, "precondition")
        doc = self._insert_4933(amendment_type="Fee Change", replacement_billing_frequency="Annual")
        if doc.status != "Approved":
            doc.approve_amendment()
        self._hourly_jobs_4933(1)
        self.assertEqual(frappe.db.get_value(CAR, doc.name, "status"), "Applied")
        self.assertNotIn(self._live_4933()[0].name, self._billed_by_the_bulk_run_4933())
        self.assertEqual(
            frappe.db.get_value("Membership", self.membership.name, "membership_type"),
            self.membership.membership_type,
            "a fee change does not change the type of the membership",
        )

    def _billed_by_the_bulk_run_4933(self):
        return get_bulk_invoice_generation_service().get_eligible_schedules(today()).eligible_schedules

    def assert_billed_again_4933(self):
        (live,) = self._live_4933()
        self.assertEqual(frappe.db.get_value(SCHEDULE, live.name, "status"), "Active")
        # PROBE SHORTCUT: the paid period is over, by moving its invoice back
        self._last_month_4933(live.name)
        self.assertIn(live.name, self._billed_by_the_bulk_run_4933())
        self.assertEqual(self._invoice_of_4933(live.name), (120.0, 12))

    def _last_month_4933(self, schedule):
        for invoice in frappe.get_all(
            "Sales Invoice",
            {"membership_dues_schedule_display": schedule},
            ["name", "custom_coverage_start_date", "custom_coverage_end_date"],
        ):
            frappe.db.set_value(
                "Sales Invoice",
                invoice.name,
                {
                    "custom_coverage_start_date": add_days(today(), -31),
                    "custom_coverage_end_date": add_days(today(), -1),
                },
            )
        frappe.db.set_value(SCHEDULE, schedule, "next_invoice_date", today())

    def _failed_collections_4933(self, times):
        """An unpaid dues invoice whose collection the bank returned this many times."""
        frappe.db.set_single_value("Verenigingen Settings", "grace_period_auto_apply", 1)
        schedule = frappe.get_doc(SCHEDULE, {"member": self.member.name, "is_template": 0})
        invoice = schedule.generate_invoice(force=True)
        self.track_doc("Sales Invoice", invoice.name)
        for number in range(times):
            self.assertEqual(
                record_failed_collection(invoice.name, f"return-{invoice.name}-{number}", reason_code="AM04"),
                COUNTED,
            )
        return invoice

    def _pays_4933(self, invoice):
        account = {"company": invoice.company, "account_type": "Cash", "is_group": 0}
        payment = get_payment_entry(
            "Sales Invoice", invoice.name, bank_account=frappe.db.get_value("Account", account)
        )
        payment.update({"reference_no": "arrears-4933", "reference_date": today()})
        payment.insert().submit()
        self.track_doc("Payment Entry", payment.name)
        reset_failures_after_clean_window()

    @committing_backup_singleton("Verenigingen Settings")  # the job commits
    def test_a_fee_change_in_a_grace_period_is_billed_after_the_arrears_are_paid(self):
        invoice = self._failed_collections_4933(1)
        self._amend_in_dunning_4933("Grace Period")
        self._pays_4933(invoice)
        self.assert_billed_again_4933()

    @committing_backup_singleton("Verenigingen Settings")  # the job commits
    def test_a_fee_change_while_suspended_is_billed_after_the_arrears_are_paid(self):
        invoice = self._failed_collections_4933(3)
        self._amend_in_dunning_4933("Suspended")
        self._pays_4933(invoice)
        self.assert_billed_again_4933()

    def _payment_plan_4933(self):
        plan = frappe.get_doc(
            {
                "doctype": "Payment Plan",
                "member": self.member.name,
                "membership_dues_schedule": frappe.db.get_value(
                    SCHEDULE, {"member": self.member.name, "is_template": 0}
                ),
                "plan_type": "Equal Installments",
                "total_amount": 30,
                "number_of_installments": 2,
                "frequency": "Monthly",
                "start_date": today(),
                "status": "Draft",
            }
        ).insert()
        self.track_doc("Payment Plan", plan.name)
        self.assertTrue(plan.activate_plan())
        return plan

    def test_a_fee_change_during_a_payment_plan_is_billed_after_the_plan_was_cancelled(self):
        plan = self._payment_plan_4933()
        self._amend_in_dunning_4933("Payment Plan Active")
        plan.reload()
        plan.cancel_plan("test")
        self.assert_billed_again_4933()

    def test_a_fee_change_during_a_payment_plan_is_billed_after_the_plan_was_completed(self):
        """Nothing reopens the schedule when the plan is complete; staff cancel the plan for that."""
        plan = self._payment_plan_4933()
        self._amend_in_dunning_4933("Payment Plan Active")
        for number in (1, 2):
            plan.reload()
            plan.process_payment(number, 15, f"plan-{number}", today())
        plan.reload()
        self.assertEqual(plan.status, "Completed")
        plan.cancel_plan("test")
        self.assert_billed_again_4933()

    # ------------------------------------------------------------------ the amount

    def _approved_without_an_amount_4933(self, minimum, later):
        """Approved for the minimum of the type, which changes before the amendment is applied."""
        template = {"is_template": 1, "membership_type": self.yearly}
        frappe.db.set_value(SCHEDULE, template, "dues_rate", 200)  # above every minimum here
        frappe.db.set_value("Membership Type", self.yearly, "minimum_amount", minimum)
        doc = self._insert_4933(requested_amount=None, replacement_billing_frequency="Annual")
        doc.approve_amendment()
        frappe.db.set_value("Membership Type", self.yearly, "minimum_amount", later)
        self.assertEqual(flt(frappe.db.get_value(CAR, doc.name, "requested_amount")), minimum)
        return frappe.get_doc(CAR, doc.name)

    def test_the_minimum_that_was_approved_is_billed_after_it_went_down(self):
        doc = self._approved_without_an_amount_4933(120, later=90)
        self.assertEqual(self._invoice_4933(doc), (120.0, 12))

    def test_nothing_changes_if_the_minimum_went_up_after_the_approval(self):
        """The schedule may not be below the minimum, and the new minimum was not approved."""
        for minimum in (120, 0):
            with self.subTest(minimum=minimum):
                self._new_member_4933()
                doc = self._approved_without_an_amount_4933(minimum, later=150)
                self.assert_not_applied_4933(doc, "150")

    def test_what_was_approved_is_billed_if_the_schedule_changes_after_that(self):
        doc = self._insert_4933(self._type_4933("Monthly"))
        doc.approve_amendment()
        self._set_schedule_4933(billing_frequency="Annual")
        self._hourly_jobs_4933()
        self.assertEqual(self._invoice_of_live_4933(), (120.0, 1))

    def test_what_was_approved_automatically_is_billed_too(self):
        self._insert_4933(self._type_4933("Monthly"), amendment_type="Fee Change")
        self._set_schedule_4933(billing_frequency="Annual")
        self._hourly_jobs_4933()
        self.assertEqual(self._invoice_of_live_4933(), (120.0, 1))

    # ------------------------------------------------------------------ never a guess

    def assert_not_applied_4933(self, doc, *words):
        """Nothing changed, and staff hear why."""
        before = self._live_4933()
        (told,) = self._hourly_jobs_4933()
        for word in words:
            self.assertIn(word, told["message"])
        self.assertEqual(self._live_4933(), before)
        self.assertEqual(frappe.db.get_value(CAR, doc.name, "status"), "Approved")

    def test_a_frequency_that_is_filled_in_after_the_approval_is_not_billed(self):
        monthly = {"replacement_billing_frequency": "Monthly"}
        for approved, custom, words in (
            (monthly, False, ("per month", "per year")),
            ({"amendment_type": "Fee Change", **monthly}, False, ("per month", "per year")),
            ({}, True, ("every 2 months", "per year")),  # Custom leaves the field empty
        ):
            for status in ("Active", "Grace Period"):  # a schedule in arrears is changed, not replaced
                with self.subTest(approved=approved, custom=custom, status=status):
                    self._new_member_4933()
                    if custom:
                        self._every_two_months_4933()
                    doc = self._insert_4933(**approved)
                    if doc.status != "Approved":
                        doc.approve_amendment()
                    self._set_schedule_4933(status=status)
                    # Shortcut: what a save of the approved request leaves
                    frappe.db.set_value(CAR, doc.name, "replacement_billing_frequency", "Annual")
                    self.assert_not_applied_4933(doc, *words)

    def test_a_custom_frequency_that_changed_after_the_approval_is_not_billed(self):
        self._every_two_months_4933()
        doc = self._insert_4933()
        doc.approve_amendment()
        self._set_schedule_4933(custom_frequency_number=3)
        self.assert_not_applied_4933(doc, "every 2 months", "every 3 months")
        self._set_schedule_4933(custom_frequency_number=2)
        self._hourly_jobs_4933()
        self.assertEqual(self._invoice_of_live_4933(), (120.0, 2))

    def test_only_the_amount_changes_but_the_schedule_got_another_frequency(self):
        doc = self._insert_4933(amendment_type="Fee Change", requested_membership_type=None)
        self.assertEqual(doc.status, "Approved")
        self._set_schedule_4933(billing_frequency="Annual")
        self.assert_not_applied_4933(doc, "per month", "per year")

    def test_without_a_schedule_the_frequency_that_the_approver_saw_is_billed(self):
        self._set_schedule_4933(status="Cancelled")
        doc = self._insert_4933()
        doc.approve_amendment()
        template = frappe.db.get_value("Membership Type", self.yearly, "dues_schedule_template")
        frappe.db.set_value(SCHEDULE, template, "billing_frequency", "Monthly")
        self._hourly_jobs_4933()
        self.assertEqual(self._invoice_of_live_4933(), (120.0, 12))

    def test_without_a_schedule_a_custom_template_that_changed_is_not_billed(self):
        self._set_schedule_4933(status="Cancelled")
        two_months = self._type_4933("Custom", billing_period="Monthly")
        doc = self._insert_4933(two_months)
        doc.approve_amendment()
        template = frappe.db.get_value("Membership Type", two_months, "dues_schedule_template")
        frappe.db.set_value(SCHEDULE, template, "custom_frequency_number", 3)
        self.assert_not_applied_4933(doc, "every 2 months", "every 3 months")

    def _type_without_template_4933(self, **values):
        frappe.db.set_value("Membership Type", self.yearly, {"dues_schedule_template": None, **values})
        frappe.clear_document_cache("Membership Type", self.yearly)

    def test_if_nothing_says_how_often_it_must_be_filled_in(self):
        self._set_schedule_4933(status="Cancelled")
        self._type_without_template_4933(billing_period=None)
        self.assert_refused_4933(self._new_4933().insert, self.yearly, "Replacement Billing Frequency")
        doc = self._insert_4933(replacement_billing_frequency="Annual")
        self.assertEqual(self._invoice_4933(doc), (120.0, 12))

    def test_a_custom_template_without_a_length_does_not_say_how_often(self):
        """Nor does the yearly period of its type: the template says that it is another one."""
        self._set_schedule_4933(status="Cancelled")
        template = frappe.db.get_value("Membership Type", self.yearly, "dues_schedule_template")
        frappe.db.set_value(SCHEDULE, template, "billing_frequency", "Custom")
        self.assert_refused_4933(self._new_4933().insert, self.yearly, "Replacement Billing Frequency")

    def test_an_older_amendment_of_which_nothing_says_how_often(self):
        self._set_schedule_4933(status="Cancelled")
        pending = self._insert_4933()
        self._type_without_template_4933(billing_period=None)
        self.assert_refused_4933(pending.approve_amendment, "Replacement Billing Frequency")
        # approved before this rule: nothing is made, not a monthly schedule
        frappe.db.set_value(CAR, pending.name, "status", "Approved")
        self.assert_not_applied_4933(pending, "Replacement Billing Frequency")
        self.assertEqual(self._live_4933(), [])

    def test_a_type_without_a_template_that_is_billed_every_two_months(self):
        self._type_without_template_4933(billing_period="Custom", billing_period_in_months=2)
        self.assert_refused_4933(self._new_4933().insert, "per month", "every 2 months")
        self._set_schedule_4933(status="Cancelled")
        self.assertEqual(self._invoice_4933(self._insert_4933()), (120.0, 2))

    def test_what_a_client_sends_as_the_approved_frequency_has_no_effect(self):
        self._every_two_months_4933()
        doc = self._insert_4933(approved_billing_period="every 3 months")
        self.assertFalse(doc.approved_billing_period)
        doc.approve_amendment()
        self.assertEqual(doc.approved_billing_period, "Custom 2 Months")
        doc.approved_billing_period = "Custom 3 Months"
        doc.save()
        self.assertEqual(doc.approved_billing_period, "Custom 2 Months")

    def test_saving_an_older_approved_request_does_not_approve_the_present_frequency(self):
        doc = self._insert_4933(self._type_4933("Monthly"))
        frappe.db.set_value(CAR, doc.name, "status", "Approved")
        self._set_schedule_4933(billing_frequency="Annual")
        doc.reload()
        doc.internal_notes = "a note"
        doc.save()
        self.assertFalse(doc.replacement_billing_frequency)

    def test_a_request_that_moves_to_another_member_is_asked_again(self):
        doc = self._insert_4933(self._type_4933("Annual"), replacement_billing_frequency="Annual")
        frappe.db.set_value(CAR, doc.name, "replacement_billing_frequency", None)
        self._set_schedule_4933(billing_frequency="Annual")
        other = self._create_schedule_test_member("AmendOther")
        membership = self._submit_membership_via_template(other, "Monthly", "Monthly", start_date=today())
        doc.reload()
        doc.membership = membership.name
        self.assert_refused_4933(doc.save, "per month", "per year")

    def test_a_choice_that_is_not_the_usual_one_is_named(self):
        self._set_schedule_4933(billing_frequency="Annual")
        monthly = self._type_4933("Monthly")
        for frequency, unusual in (("Annual", True), ("Monthly", False)):
            billing = get_amendment_billing(
                self._new_4933(monthly, replacement_billing_frequency=frequency).as_json()
            )
            self.assertEqual((billing["unusual"], billing["ask"]), (unusual, False))

    # ------------------------------------------------------------------ to and from Lifetime (#4450)

    NOTHING_4933 = "nothing; a Lifetime membership has no dues schedule"

    def _lifetime_4933(self):
        return self._type_4933("Annual", billing_period="Lifetime")

    def _apply_4933(self, doc):
        doc.approve_amendment()
        result = doc.apply_amendment()
        self.assertEqual(result["status"], "success", result)
        doc.reload()

    def test_to_lifetime_asks_nothing_and_says_that_nothing_is_billed(self):
        lifetime = self._lifetime_4933()
        for amount in (120, 0):  # with 0 there is no amount to show, but the schedule still ends
            billing = get_amendment_billing(self._new_4933(lifetime, requested_amount=amount).as_json())
            self.assertEqual((billing["billed"], billing["ask"]), (self.NOTHING_4933, False))
        doc = self._insert_4933(lifetime)
        self.assertEqual(self._mail_4933(doc.approve_amendment)["new_amount"], self.NOTHING_4933)

        self.assertEqual(doc.apply_amendment()["status"], "success")

        doc.reload()
        self.assertFalse(doc.new_dues_schedule)
        self.assertFalse(doc.replacement_billing_frequency)
        self.assertEqual(self._live_4933(), [])

    def test_to_lifetime_without_an_amount_does_not_fill_one_in(self):
        """The minimum of the type is not billed, so it must not become the amount of the member either."""
        before = frappe.db.get_value("Member", self.member.name, "dues_rate")
        doc = self._insert_4933(self._lifetime_4933(), requested_amount=0)
        self._apply_4933(doc)
        self.assertFalse(doc.requested_amount)
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "dues_rate"), before)

    def test_to_lifetime_without_a_schedule_and_without_a_template(self):
        self._set_schedule_4933(status="Cancelled")
        self._type_without_template_4933(billing_period="Lifetime")
        self._apply_4933(self._insert_4933())
        self.assertEqual(self._live_4933(), [])

    def test_a_frequency_for_lifetime_is_refused(self):
        new = self._new_4933(self._lifetime_4933(), replacement_billing_frequency="Annual")
        with self.assertRaisesRegex(frappe.ValidationError, "has no dues schedule"):
            new.insert()

    def test_an_older_request_to_lifetime_with_a_frequency_can_be_approved(self):
        doc = self._insert_4933(self._lifetime_4933())
        frappe.db.set_value(CAR, doc.name, "replacement_billing_frequency", "Monthly")
        doc.reload()
        self._apply_4933(doc)
        self.assertFalse(doc.replacement_billing_frequency)
        self.assertEqual(self._live_4933(), [])

    def test_the_page_for_members_asks_nothing_for_lifetime(self):
        lifetime = self._lifetime_4933()
        # Mock justified: who is logged in; the types and frequencies are real
        with patch.object(membership_adjustment, "get_current_user_member_name", return_value=self.member.name):
            types = membership_adjustment.get_available_membership_types()["membership_types"]
        by_name = {row["name"]: row for row in types}
        self.assertEqual(by_name[lifetime]["frequencies"], [])
        self.assertEqual(len(by_name[self.yearly]["frequencies"]), 2, "control")

    def test_a_type_that_became_lifetime_after_the_approval_is_not_applied(self):
        doc = self._insert_4933(replacement_billing_frequency="Annual")
        doc.approve_amendment()
        frappe.db.set_value("Membership Type", self.yearly, "billing_period", "Lifetime")
        self.assert_not_applied_4933(doc, "per year", "once")
        self.assertEqual(len(self._live_4933()), 1)

    def test_a_type_that_was_lifetime_at_the_approval_is_not_billed(self):
        lifetime = self._lifetime_4933()
        doc = self._insert_4933(lifetime)
        doc.approve_amendment()
        frappe.db.set_value("Membership Type", lifetime, "billing_period", "Annual")
        self.assert_not_applied_4933(doc, "once", "per month")

    def test_from_lifetime_bills_the_new_type_at_its_own_frequency(self):
        """The amount of the Lifetime membership is not taken over, and there is no present frequency to keep."""
        self._apply_4933(self._insert_4933(self._lifetime_4933(), requested_amount=500))
        doc = self._insert_4933(requested_amount=120)
        self.assertEqual(get_amendment_billing(doc.as_json())["billed"], "€ 120.00 per year")
        self.assertEqual(self._invoice_4933(doc), (120.0, 12))

    def test_from_lifetime_without_an_amount_bills_the_minimum_of_the_new_type(self):
        self._apply_4933(self._insert_4933(self._lifetime_4933(), requested_amount=500))
        frappe.db.set_value("Membership Type", self.yearly, "minimum_amount", 12)
        self.assertEqual(self._invoice_4933(self._insert_4933(requested_amount=0)), (12.0, 12))

    def test_a_fee_change_that_names_a_lifetime_type_is_still_asked(self):
        """It does not change the type of the membership, so the schedule goes on and the amount is billed."""
        new = self._new_4933(self._lifetime_4933(), amendment_type="Fee Change")
        self.assert_refused_4933(new.insert, "normally billed once", "per month")
        new.replacement_billing_frequency = "Monthly"
        self.assertEqual(get_amendment_billing(new.as_json())["billed"], "€ 120.00 per month")

    # ------------------------------------------------------------------ pending from before

    def test_an_older_pending_amendment_is_not_stuck_and_shows_what_is_billed(self):
        doc = self._made_before_4933()
        doc.run_method("onload")
        billing = doc.get_onload("billing")
        self.assertEqual(billing["billed"], "€ 120.00 per month")
        self.assertEqual(billing["usual"], "per year")
        self.assertTrue(billing["ask"])
        self.assertEqual(self._invoice_4933(doc), (120.0, 1))
        doc.run_method("onload")
        self.assertIsNone(doc.get_onload("billing"), "it is applied: nothing is going to be billed by it")

    def test_an_older_pending_amendment_can_be_rejected_and_corrected(self):
        doc = self._made_before_4933()
        doc.internal_notes = "a note"
        doc.save()
        doc.requested_amount = 120.5
        with self.assertRaisesRegex(frappe.ValidationError, "per year"):
            doc.save()
        doc.reload()
        doc.replacement_billing_frequency = "Annual"
        doc.save()
        doc.replacement_billing_frequency = ""
        self.assert_refused_4933(doc.save, "per year")
        doc.reload()
        doc.reject_amendment("no")
        self.assertEqual(doc.status, "Rejected")

    # ------------------------------------------------------------------ the form

    def test_the_form_gets_the_question_for_an_unsaved_amendment(self):
        billing = get_amendment_billing(self._new_4933().as_json())
        self.assertTrue(billing["ask"])
        self.assertEqual(billing["billed"], "€ 120.00 per month")
        self.assertEqual(
            billing["options"],
            [
                {"value": "Monthly", "label": "per month"},
                {"value": "Annual", "label": "per year"},
            ],
        )
        chosen = get_amendment_billing(self._new_4933(replacement_billing_frequency="Annual").as_json())
        self.assertFalse(chosen["ask"])
        self.assertEqual(chosen["billed"], "€ 120.00 per year")
        self.assertIsNone(get_amendment_billing(self._new_4933(membership=None).as_json()))

    def test_the_form_gets_nothing_about_a_membership_that_the_user_may_not_read(self):
        email = f"other{frappe.generate_hash(length=6)}@test.invalid"
        other = self.create_test_user(email, ["Verenigingen Chapter Board Member"])
        with self.as_user(other.name):
            self.assertIsNone(get_amendment_billing(self._new_4933(membership=None).as_json()), "may call it")
            with self.assertRaises(frappe.PermissionError):
                get_amendment_billing(self._new_4933().as_json())

    # ------------------------------------------------------------------ the mails

    def _mail_4933(self, call):
        # Mock justified: External Service - what the template gets is what the mail shows
        with patch(
            "verenigingen.services.communication.email_service.EmailService.send_templated_email"
        ) as send:
            call()
        (sent,) = send.call_args_list
        return sent.kwargs["context"]

    def test_the_mails_name_the_frequency_next_to_the_amount(self):
        doc = self._made_before_4933()
        self.assertEqual(self._mail_4933(doc.approve_amendment)["new_amount"], "€ 120.00 per month")
        frappe.delete_doc(CAR, doc.name, force=True)
        doc = self._insert_4933(replacement_billing_frequency="Annual")
        context = self._mail_4933(lambda: doc.reject_amendment("no"))
        self.assertEqual(context["requested_amount"], "€ 120.00 per year")

    # ------------------------------------------------------------------ the page for members

    def _submit_on_page_4933(self, mtype=None, **values):
        # Mock justified: which member is logged in is not what this tests
        with patch.object(membership_adjustment, "get_current_user_member_name", return_value=self.member.name):
            result = membership_adjustment.submit_membership_type_change_request(
                mtype or self.yearly, reason="test", requested_amount=120, **values
            )
        result = result.get("data") or result
        self.track_doc(CAR, result["amendment_id"])
        return frappe.get_doc(CAR, result["amendment_id"])

    def test_the_page_shows_the_frequency_of_each_type(self):
        monthly = self._type_4933("Monthly")
        with patch.object(membership_adjustment, "get_current_user_member_name", return_value=self.member.name):
            result = membership_adjustment.get_available_membership_types()
        types = {row["name"]: row for row in (result.get("data") or result)["membership_types"]}
        self.assertEqual(types[self.yearly]["per"], "per year")
        self.assertEqual(
            types[self.yearly]["frequencies"],
            [{"value": "Monthly", "label": "per month"}, {"value": "Annual", "label": "per year"}],
        )
        self.assertEqual(types[monthly]["frequencies"], [])

    def test_the_page_refuses_without_a_frequency_and_takes_the_choice(self):
        self.assert_refused_4933(self._submit_on_page_4933, "per month", "per year")
        self.assert_refused_4933(
            lambda: self._submit_on_page_4933(billing_frequency="Daily"), "per month", "per year"
        )
        doc = self._submit_on_page_4933(billing_frequency="Annual")
        self.assertEqual(doc.replacement_billing_frequency, "Annual")
        self.assertEqual(doc.status, "Pending Approval")

    def test_the_pending_list_and_the_notice_to_approvers_name_the_frequency(self):
        frappe.db.set_value("Member", self.member.name, "user", "Administrator")
        # Mock justified: the notice is read, not sent
        with patch("verenigingen.utils.notification_helpers.create_system_notification") as notice:
            self._submit_on_page_4933(billing_frequency="Annual")
        self.assertIn("€ 120.00 per year", notice.call_args.kwargs["message"])
        context = frappe._dict()
        with patch.object(membership_adjustment, "setup_portal_context", return_value=self.member.name):
            membership_adjustment.get_context(context)
        self.assertEqual([row.billed for row in context.pending_requests], ["€ 120.00 per year"])

    def test_the_page_does_not_offer_a_custom_frequency_that_cannot_be_stored(self):
        two_months = self._type_4933("Custom", billing_period="Monthly")
        self.assert_refused_4933(lambda: self._submit_on_page_4933(two_months, billing_frequency="Custom"))
        doc = self._submit_on_page_4933(two_months, billing_frequency="Monthly")
        self.assertEqual(doc.replacement_billing_frequency, "Monthly")

    def test_the_page_can_keep_a_custom_frequency_and_ignores_a_choice_that_was_not_asked(self):
        doc = self._submit_on_page_4933(self._type_4933("Monthly"), billing_frequency="Annual")
        self.assertFalse(doc.replacement_billing_frequency)
        frappe.delete_doc(CAR, doc.name, force=True)
        self._set_schedule_4933(
            billing_frequency="Custom", custom_frequency_number=2, custom_frequency_unit="Months"
        )
        self.assert_refused_4933(self._submit_on_page_4933, "every 2 months")
        doc = self._submit_on_page_4933(billing_frequency="Custom")
        self.assertFalse(doc.replacement_billing_frequency)
