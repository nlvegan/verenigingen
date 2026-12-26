"""#4961: the amount an applicant chose on /apply_for_membership is the amount that is stored and billed.

The page sent 0 for an own amount and the server took it, so the member was billed the standard amount.
What the page itself does is in tests/unit/apply-for-membership-amount-4961.test.js.
"""

import json

import frappe
from frappe.utils import flt, fmt_money

from verenigingen.api.membership_application import submit_application
from verenigingen.services.member.application.membership_application_service import (
    get_membership_application_service,
)
from verenigingen.tests.integration.test_application_record_approval import SUBMISSION, ApprovalCase

NO_AMOUNTS = (None, "", 0, "0", 0.0)
RATE = 80.0  # the type of ApprovalCase costs 25, so half of the plan's rate is above that


class TestApplicationAmount4961(ApprovalCase):
    def _plan(self, mode, rate=RATE, membership_type=None, **fields):
        membership_type = membership_type or self.membership_type
        template = self.ensure_dues_schedule_template(
            f"Amount {mode} {frappe.generate_hash(length=6)}",
            {
                "billing_frequency": "Annual",
                "dues_rate": rate,
                "suggested_amount": rate,
                "minimum_amount": membership_type.minimum_amount,
                "membership_type": membership_type.name,
                "contribution_mode": mode,
            },
        )
        self.assertEqual((template.contribution_mode, template.dues_rate), (mode, rate))
        if fields:
            frappe.db.set_value("Membership Dues Schedule", template.name, fields)
        return template.name

    def _free_type(self):
        free = self.factory.ensure_membership_type(
            f"Free Type {frappe.generate_hash(length=6)}", {"amount": 0, "billing_period": "Annual"}
        )
        self.assertEqual(flt(frappe.db.get_value("Membership Type", free.name, "minimum_amount")), 0)
        return free

    def _submit(self, plan=None, **overrides):
        """What a guest gets back, and the payload that was stored for it (None if nothing was)."""
        self.email = self._fresh_applicant_email()
        data = self._full_form_data(selected_dues_schedule=plan, **overrides)
        previous = frappe.session.user
        self._request_from_fresh_ip()
        frappe.set_user("Guest")
        try:
            response = submit_application(**data)
        finally:
            frappe.set_user(previous)
        rows = frappe.get_all(SUBMISSION, {"email": self.email}, ["name", "payload"])
        for row in rows:
            self.track_doc(SUBMISSION, row.name)
        return response, json.loads(rows[0].payload) if rows else None

    def _assert_refused(self, reason, lowest, plan, **overrides):
        response, stored = self._submit(plan, **overrides)
        self.assertFalse(response["success"], response)
        self.assertEqual(response["error"]["message"], f"{reason} The minimum amount is {fmt_money(lowest, currency=self._currency(plan))}.")
        self.assertIsNone(stored)

    def _currency(self, plan):
        return frappe.db.get_value("Membership Dues Schedule", plan, "currency") or "EUR"

    def _assert_accepted(self, plan, **overrides):
        response, stored = self._submit(plan, **overrides)
        self.assertTrue(response["success"], response)
        return stored

    def test_a_plan_with_a_choice_is_refused_without_an_amount(self):
        for mode in ("Flexible", "Income-Based"):
            plan = self._plan(mode)
            for amount in NO_AMOUNTS:
                with self.subTest(mode=mode, amount=amount):
                    self._assert_refused(
                        "Please choose an amount for this payment plan.", 40, plan, custom_contribution_fee=amount
                    )
            with self.subTest(mode=mode, amount="not sent"):
                self._assert_refused("Please choose an amount for this payment plan.", 40, plan)

    def test_the_plan_of_the_type_counts_when_none_or_a_strange_one_is_sent(self):
        other_type = self.factory.ensure_membership_type(
            f"Other Type {frappe.generate_hash(length=6)}", {"amount": 25.00, "billing_period": "Annual"}
        )
        fixed_of_other_type = self._plan("Fixed", membership_type=other_type)
        own_default = self.membership_type.dues_schedule_template
        frappe.db.set_value("Membership Dues Schedule", own_default, "contribution_mode", "Flexible")
        no_template = self._plan("Fixed")
        frappe.db.set_value("Membership Dues Schedule", no_template, "is_template", 0)
        filters = {"name": self._plan("Fixed")}  # a guest can send any JSON, but only a name picks a plan
        for sent in (None, "", "no such plan", ["a", "list"], filters, fixed_of_other_type, no_template):
            with self.subTest(sent=sent):
                response, stored = self._submit(sent, custom_contribution_fee=0)
                self.assertIn("Please choose an amount for this payment plan.", response["error"]["message"])
                self.assertIsNone(stored)

    def test_an_amount_that_is_too_low_or_no_number_is_refused(self):
        plan = self._plan("Flexible")
        for amount in (39.99, "39.99", -50, 0.001):
            with self.subTest(amount=amount):
                self._assert_refused("This amount is too low.", 40, plan, custom_contribution_fee=amount)
        for amount in ("veertig", "nan", "inf", [40]):
            with self.subTest(amount=amount):
                self._assert_refused("Please enter a valid amount.", 40, plan, custom_contribution_fee=amount)

    def test_the_minimum_is_never_below_what_approval_accepts(self):
        """Half of 30 is 15, but approval refuses a schedule below the type's own minimum of 25."""
        plan = self._plan("Flexible", rate=30.0)
        self._assert_refused("This amount is too low.", 25, plan, custom_contribution_fee=20)
        self.assertEqual(self._assert_accepted(plan, custom_contribution_fee=25)["custom_contribution_fee"], 25)

    def test_the_default_plan_of_the_type_can_raise_the_minimum_but_not_lower_it(self):
        """Approval takes the higher of the two, also when the settings contradict each other."""
        plan = self._plan("Flexible", rate=30.0)
        default = self.membership_type.dues_schedule_template
        for minimum, rate, lowest in ((35, 50, 35), (5, 10, 25)):
            with self.subTest(minimum=minimum):
                frappe.db.set_value(
                    "Membership Dues Schedule", default, {"minimum_amount": minimum, "dues_rate": rate}
                )
                self.assertEqual(self._shown_minimum(plan), lowest)
                self._assert_refused(
                    "This amount is too low.", lowest, plan, custom_contribution_fee=lowest - 1
                )

    def _shown_minimum(self, plan):
        schedules = get_membership_application_service().get_dues_schedules(self.membership_type.name)["schedules"]
        return {row["name"]: row["contribution_settings"]["lowest_amount"] for row in schedules}[plan]

    def test_the_page_shows_the_minimum_that_the_server_enforces(self):
        """The rate counts; the suggested amount only when there is no rate."""
        for rates in ({"dues_rate": RATE, "suggested_amount": 200}, {"dues_rate": 0, "suggested_amount": RATE}):
            with self.subTest(**rates):
                plan = self._plan("Flexible")
                frappe.db.set_value("Membership Dues Schedule", plan, rates)
                self.assertEqual(self._shown_minimum(plan), 40)
                self._assert_accepted(plan, custom_contribution_fee=40)
                self._assert_refused("This amount is too low.", 40, plan, custom_contribution_fee=39.99)

    def test_a_type_whose_plans_are_no_templates_of_it_shows_the_minimum_too(self):
        """The page then offers the default template of the type, by another route in the service."""
        default = self.membership_type.dues_schedule_template
        frappe.db.set_value(
            "Membership Dues Schedule",
            {"membership_type": self.membership_type.name, "is_template": 1},
            "status",
            "Paused",
        )
        schedules = get_membership_application_service().get_dues_schedules(self.membership_type.name)["schedules"]
        self.assertEqual([row["name"] for row in schedules], [default])
        self.assertEqual(schedules[0]["contribution_settings"]["lowest_amount"], 25)

    def test_a_fixed_plan_and_a_free_one_need_no_amount(self):
        free = self._free_type()
        for plan, chosen_type in (
            (self._plan("Fixed"), self.membership_type.name),
            (self._plan("Fixed", rate=0.0, membership_type=free), free.name),
            (self._plan("Flexible", rate=0.0, membership_type=free), free.name),
        ):
            for amount in NO_AMOUNTS:
                with self.subTest(plan=plan, amount=amount):
                    self._assert_accepted(
                        plan, selected_membership_type=chosen_type, custom_contribution_fee=amount
                    )

    def _assert_not_of_the_plan(self, plan, amount):
        response, stored = self._submit(plan, custom_contribution_fee=amount)
        self.assertFalse(response["success"], response)
        self.assertEqual(
            response["error"]["message"],
            "This amount does not belong to this payment plan. The prices may have changed: reload the page "
            "and choose again.",
        )
        self.assertIsNone(stored)

    def test_the_server_checks_the_same_choices_as_the_page_shows_for_a_fixed_plan(self):
        plan = self._plan("Fixed", rate=33.33)
        for amount in (33.33, "33.33", None):
            with self.subTest(amount=amount):
                self._assert_accepted(plan, custom_contribution_fee=amount)
        for amount in (33.32, 33.34, 16.67, 66.66):
            with self.subTest(amount=amount):
                self._assert_not_of_the_plan(plan, amount)

    def test_the_server_checks_the_same_choices_as_the_page_shows_without_an_own_amount(self):
        """The page rounds what it shows to cents: 33.33 x 1.25 is 41.6625."""
        choices = {"suggestion_multipliers": "1,1.25,2", "allow_custom_amount": 0}
        plan = self._plan("Flexible", rate=33.33, **choices)
        for amount in (33.33, 41.66, 66.66):
            with self.subTest(amount=amount):
                self._assert_accepted(plan, custom_contribution_fee=amount)
        for amount in (33.34, 41.68, 50):
            with self.subTest(amount=amount):
                self._assert_not_of_the_plan(plan, amount)

    def test_half_a_cent_is_accepted_whichever_way_the_page_rounds_it(self):
        choices = {"suggestion_multipliers": "1,1.5", "allow_custom_amount": 0}
        plan = self._plan("Flexible", rate=40.01, **choices)  # 60.015
        for amount in (60.01, 60.02):
            with self.subTest(amount=amount):
                self._assert_accepted(plan, custom_contribution_fee=amount)

    def test_a_price_that_changed_while_the_page_was_open_asks_to_reload(self):
        plan = self._plan("Fixed")
        frappe.db.set_value("Membership Dues Schedule", plan, "dues_rate", RATE + 5)
        self._assert_not_of_the_plan(plan, RATE)
        self._assert_accepted(plan, custom_contribution_fee=RATE + 5)

    def test_an_own_amount_is_accepted_where_the_plan_allows_it(self):
        for mode in ("Flexible", "Income-Based"):
            with self.subTest(mode=mode):
                self._assert_accepted(self._plan(mode), custom_contribution_fee=51.23)

    def _shown_plans(self):
        """What the page gets, by name."""
        result = get_membership_application_service().get_dues_schedules(self.membership_type.name)
        return {row["name"]: row for row in result["schedules"]}

    def test_a_plan_without_a_rate_shows_accepts_and_bills_its_suggested_amount(self):
        rates = {"dues_rate": 0, "suggested_amount": 30}
        plan = self._plan("Fixed", **rates)
        self.assertEqual(self._shown_plans()[plan]["amount"], 30)
        self._assert_not_of_the_plan(plan, 29)
        application = self._stage_and_confirm(
            email=self._fresh_applicant_email(), selected_dues_schedule=plan, custom_contribution_fee=30
        )
        result = self._approve_as(application, create_invoice=True)
        self.assertEqual(frappe.db.get_value("Sales Invoice", result["invoice"], "grand_total"), 30)

        choices = self._plan("Flexible", suggestion_multipliers="1,2", allow_custom_amount=0, **rates)
        shown = self._shown_plans()[choices]["contribution_settings"]["suggestions"]
        self.assertEqual([row["amount"] for row in shown], [30, 60])
        for amount in (30, 60):
            self._assert_accepted(choices, custom_contribution_fee=amount)

    def test_the_default_plan_shows_its_suggested_amount_too(self):
        """The page gets it by another route when the type has no other plans."""
        default = self.membership_type.dues_schedule_template
        of_type = {"membership_type": self.membership_type.name, "is_template": 1}
        frappe.db.set_value("Membership Dues Schedule", of_type, "status", "Paused")
        frappe.db.set_value("Membership Dues Schedule", default, {"dues_rate": 0, "suggested_amount": 30})
        self.assertEqual(self._shown_plans()[default]["amount"], 30)

    def test_a_plan_that_is_no_longer_offered_asks_to_reload(self):
        plan = self._plan("Fixed")
        self._assert_accepted(plan, custom_contribution_fee=RATE)
        frappe.db.set_value("Membership Dues Schedule", plan, "status", "Paused")
        self.assertNotIn(plan, self._shown_plans())
        for amount in (RATE, None):
            with self.subTest(amount=amount):
                response, stored = self._submit(plan, custom_contribution_fee=amount)
                self.assertEqual(
                    response["error"]["message"],
                    "This payment plan is no longer offered. Reload the page and choose again.",
                )
                self.assertIsNone(stored)

    def test_the_default_plan_is_accepted_when_the_page_offers_nothing_else(self):
        of_type = {"membership_type": self.membership_type.name, "is_template": 1}
        frappe.db.set_value("Membership Dues Schedule", of_type, "status", "Paused")
        ((name, shown),) = self._shown_plans().items()
        self._assert_accepted(name, custom_contribution_fee=shown["amount"])

    def test_an_income_plan_without_a_rate_is_not_free(self):
        plan = self._plan("Income-Based", rate=0.0, membership_type=(free := self._free_type()))
        self._assert_refused(
            "Please choose an amount for this payment plan.",
            0,
            plan,
            selected_membership_type=free.name,
            custom_contribution_fee=0,
        )

    def test_an_application_without_a_type_is_not_asked_for_an_amount(self):
        """The volunteer form sends no type, plan or amount."""
        self.assertIsNotNone(self._assert_accepted(None, selected_membership_type=None))
        self._assert_accepted(None, selected_membership_type=None, custom_contribution_fee=0.01)

    def test_the_chosen_amount_is_stored_put_on_the_schedule_and_invoiced(self):
        for mode, amount, own in (
            ("Flexible", 55.0, True),
            ("Flexible", 160.0, False),
            ("Income-Based", 47.5, True),
            ("Fixed", RATE, False),
        ):
            with self.subTest(mode=mode, amount=amount):
                self.email = self._fresh_applicant_email()
                application = self._stage_and_confirm(
                    selected_dues_schedule=self._plan(mode),
                    custom_contribution_fee=amount,
                    uses_custom_amount=own,
                )
                payload = json.loads(frappe.db.get_value(SUBMISSION, application, "payload"))
                self.assertEqual(payload["custom_contribution_fee"], amount)

                result = self._approve_as(application, create_invoice=True)

                self.assertEqual(
                    frappe.db.get_value(
                        "Membership Dues Schedule", {"member": result["member"], "is_template": 0}, "dues_rate"
                    ),
                    amount,
                )
                self.assertEqual(
                    frappe.db.get_value("Sales Invoice", result["invoice"], "grand_total"), amount
                )
