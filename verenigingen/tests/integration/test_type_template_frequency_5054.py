"""#5054: the dues plan (template) of a new Membership Type is billed on the period of that type.

Every new type got an Annual plan, so a member of a Monthly type was invoiced once a year.
"""

import frappe
from frappe.utils import add_days, add_months, flt, getdate, strip_html_tags

from verenigingen.services.billing.template_creation_service import (
    TemplateCreationService,
    starting_billing_terms,
)
from verenigingen.services.member.application.membership_application_service import (
    get_membership_application_service,
)
from verenigingen.tests.integration.test_application_record_approval import ApprovalCase
from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule import (
    create_template_for_membership_type,
)

PLAN = "Membership Dues Schedule"
TYPE = "Membership Type"
TERMS = ["billing_frequency", "custom_frequency_number", "custom_frequency_unit", "invoice_days_before"]
MONTHS = "billing_period_in_months"

# what the type says -> the frequency of its plan, and how many days before the period it is invoiced
PERIODS = (
    ({"billing_period": "Daily"}, ("Daily", 0, None, 1)),
    ({"billing_period": "Monthly"}, ("Monthly", 0, None, 10)),
    ({"billing_period": "Quarterly"}, ("Quarterly", 0, None, 30)),
    ({"billing_period": "Biannual"}, ("Semi-Annual", 0, None, 30)),
    ({"billing_period": "Annual"}, ("Annual", 0, None, 30)),
    ({"billing_period": "Custom", MONTHS: 4}, ("Custom", 4, "Months", 30)),
    # no period to take over: Annual, as it was
    ({}, ("Annual", 0, None, 30)),
    ({"billing_period": "Lifetime"}, ("Annual", 0, None, 30)),
)


class TestTypeTemplateFrequency5054(ApprovalCase):
    def _type_of(self, **values):
        name = f"T5054 {frappe.generate_hash(length=6)}"
        doc = frappe.get_doc(
            {
                "doctype": TYPE,
                "membership_type_name": name,
                "minimum_amount": 5,
                "role_profile": "Verenigingen Member",
                "is_active": 1,
                **values,
            }
        ).insert()
        self.track_doc(TYPE, name)
        self.track_doc(PLAN, doc.dues_schedule_template)
        return doc.reload()

    def _terms(self, plan):
        frequency, number, unit, lead = frappe.db.get_value(PLAN, plan, TERMS)
        # the unit has no meaning, and a default, when the frequency is not Custom
        return frequency, number or 0, unit if frequency == "Custom" else None, lead

    def _type_without_plan(self, **values):
        doc = self._type_of(**values)
        plan = doc.dues_schedule_template
        frappe.db.set_value(TYPE, doc.name, "dues_schedule_template", None)
        frappe.delete_doc(PLAN, plan, force=True)
        return doc.name

    def _messages(self):
        return [strip_html_tags(message.get("message", "")) for message in frappe.get_message_log()]

    def test_the_plan_of_a_new_type_has_the_period_of_the_type(self):
        for values, terms in PERIODS:
            with self.subTest(**values):
                self.assertEqual(self._terms(self._type_of(**values).dues_schedule_template), terms)

    def test_the_two_other_ways_to_make_a_plan_do_the_same(self):
        ways = {
            "service": lambda name: TemplateCreationService().create_default_template(name).name,
            "endpoint": create_template_for_membership_type,
        }
        for way, make in ways.items():
            for values, terms in PERIODS:
                with self.subTest(way=way, **values):
                    plan = make(self._type_without_plan(**values))
                    self.track_doc(PLAN, plan)
                    self.assertEqual(self._terms(plan), terms)

    def test_custom_without_months_is_annual(self):
        """A save refuses it, but an old type can have it."""
        name = self._type_without_plan(billing_period="Annual")
        frappe.db.set_value(TYPE, name, {"billing_period": "Custom", MONTHS: 0})
        self.assertEqual(starting_billing_terms(frappe.get_doc(TYPE, name))["billing_frequency"], "Annual")

    def test_the_message_for_staff_names_the_period_next_to_the_amount(self):
        for language, values, period in (
            ("en", {"billing_period": "Monthly"}, "Monthly"),
            ("en", {}, "Annual"),
            ("nl", {"billing_period": "Monthly"}, "Maandelijks"),
            ("nl", {"billing_period": "Biannual"}, "Halfjaarlijks"),
            ("nl", {"billing_period": "Custom", MONTHS: 4}, "Aangepast (4 Maanden)"),
        ):
            with self.subTest(language=language, **values):
                frappe.clear_messages()
                previous, frappe.local.lang = frappe.local.lang, language
                try:
                    plan = self._type_of(**values).dues_schedule_template
                finally:
                    frappe.local.lang = previous
                messages = [message for message in self._messages() if plan in message]
                self.assertEqual(len(messages), 1, messages)
                self.assertRegex(messages[0], r"15[.,]00")
                self.assertIn(period, messages[0])

    def test_the_message_for_a_lifetime_type_names_no_period(self):
        """Such a membership has no schedule, so "Annual" would be untrue."""
        frappe.clear_messages()
        plan = self._type_of(billing_period="Lifetime").dues_schedule_template
        messages = [message for message in self._messages() if plan in message]
        self.assertEqual(len(messages), 1, messages)
        self.assertNotIn("Annual", messages[0])

    def _save_and_read(self, name, **values):
        frappe.clear_messages()
        doc = frappe.get_doc(TYPE, name)
        doc.update(values)
        doc.save()
        return [message for message in self._messages() if doc.dues_schedule_template in message]

    def test_a_type_with_another_period_than_its_plan_is_saved_with_a_message(self):
        doc = self._type_of(billing_period="Annual")
        before = self._terms(doc.dues_schedule_template)
        messages = self._save_and_read(doc.name, billing_period="Monthly")
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("Monthly", messages[0])
        self.assertIn("Annual", messages[0])
        self.assertEqual(frappe.db.get_value(TYPE, doc.name, "billing_period"), "Monthly")
        self.assertEqual(self._terms(doc.dues_schedule_template), before)
        # also at a later save that is about something else
        self.assertEqual(len(self._save_and_read(doc.name, description="changed")), 1)

    def test_no_message_when_there_is_nothing_to_compare_or_no_difference(self):
        doc = self._type_of(billing_period="Annual")
        for values in (
            {"description": "changed"},
            {"billing_period": "Custom", MONTHS: 12},  # as long as Annual
            {"billing_period": ""},
            {"billing_period": "Lifetime"},
        ):
            with self.subTest(**values):
                self.assertEqual(self._save_and_read(doc.name, **values), [])

    def test_no_message_about_an_old_template_without_a_frequency(self):
        """It names no period, so there is nothing that differs from the type."""
        doc = self._type_of(billing_period="Monthly")
        for blank in ("", None):
            with self.subTest(blank=blank):
                frappe.db.set_value(PLAN, doc.dues_schedule_template, "billing_frequency", blank)
                self.assertEqual(self._save_and_read(doc.name, description=f"changed {blank}"), [])

    def test_a_member_keeps_the_schedule_when_the_type_gets_another_period(self):
        doc = self._type_of(billing_period="Annual")
        member = self.create_test_member(birth_date="1990-01-01")
        self.create_test_membership(member=member.name, membership_type=doc.name).submit()
        schedule = frappe.db.get_value(PLAN, {"member": member.name, "is_template": 0})
        before = frappe.get_doc(PLAN, schedule).as_dict()
        self._save_and_read(doc.name, billing_period="Monthly")
        self.assertEqual(before.billing_frequency, "Annual")
        self.assertEqual(frappe.get_doc(PLAN, schedule).as_dict(), before)

    def test_a_whole_application_on_a_new_monthly_type(self):
        """Page, submit, confirm, approve: 15 for one month, and the next invoice a month later."""
        doc = self._type_of(billing_period="Monthly")
        doc.get_or_create_membership_item()
        plan = doc.dues_schedule_template
        (offer,) = get_membership_application_service().get_dues_schedules(doc.name)["schedules"]
        self.assertEqual((offer["name"], offer["amount"], offer["billing_display"]), (plan, 15, "per month"))

        application = self._stage_and_confirm(selected_membership_type=doc.name, selected_dues_schedule=plan)
        result = self._approve_as(application, membership_type=doc.name, create_invoice=True)
        self.assertFalse(result["invoice_failed"], result)

        invoice = frappe.get_doc("Sales Invoice", result["invoice"])
        start = getdate(invoice.custom_coverage_start_date)
        self.assertEqual(flt(invoice.grand_total), 15)
        self.assertEqual(getdate(invoice.custom_coverage_end_date), add_days(add_months(start, 1), -1))
        schedule = frappe.db.get_value(
            PLAN,
            {"member": result["member"], "is_template": 0},
            ["billing_frequency", "dues_rate", "invoice_days_before", "next_invoice_date"],
            as_dict=True,
        )
        self.assertEqual(schedule.billing_frequency, "Monthly")
        self.assertEqual((flt(schedule.dues_rate), schedule.invoice_days_before), (15, 10))
        self.assertEqual(getdate(schedule.next_invoice_date), getdate(add_months(start, 1)))
