"""#4854: a draft membership can get a later start date.

A new start date was compared with the renewal date that was calculated from the old one. Saving goes through the form's own endpoint (`savedocs`). `renewal_date` is
read-only on the form, but the API accepts it: a wrong one is still refused.
"""

import json

import frappe
import frappe.client
from frappe.desk.form.save import savedocs
from frappe.utils import add_days, add_to_date, getdate, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

REFUSED = "Renewal date cannot be before start date"
# billing period, months of a Custom one, minimum period enforced -> how long after the start the renewal is
PERIODS = [
    ("Annual", None, 1, {"months": 12}),
    ("Annual", None, 0, {"months": 12}),
    ("Monthly", None, 1, {"months": 12}),
    ("Monthly", None, 0, {"months": 1}),
    ("Quarterly", None, 0, {"months": 3}),
    ("Daily", None, 1, {"months": 12}),
    ("Daily", None, 0, {"days": 1}),
    ("Lifetime", None, 1, {"months": 12}),
    ("Lifetime", None, 0, {"years": 50}),
    ("Custom", 5, 0, {"months": 5}),
    ("Custom", 24, 1, {"months": 24}),
    (None, None, 1, {"months": 12}),
]


class TestDraftMembershipStartDate4854(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="Start4854", last_name="Date", status="Active").name

    def _type(self, billing_period="Annual", months=None, enforce_minimum=1):
        # Written after the insert: the factory passes only fields its new document already has.
        membership_type = self.create_test_membership_type(membership_type_name="Type4854")
        frappe.db.set_value(
            "Membership Type",
            membership_type.name,
            {
                "billing_period": billing_period,
                "billing_period_in_months": months or 0,
                "enforce_minimum_period": enforce_minimum,
            },
        )
        frappe.clear_document_cache("Membership Type", membership_type.name)
        return membership_type.name

    def _press(self, values, action="Save"):
        frappe.local.response = frappe._dict(docs=[])
        savedocs(json.dumps(values, default=str), action)
        return frappe.response.docs[-1]

    def _new_draft(self, membership_type=None, start_date=None, **values):
        return self._press(
            {
                "doctype": "Membership",
                "__islocal": 1,
                "name": "new-membership-4854",
                "member": self.member,
                "membership_type": membership_type or self._type(),
                "start_date": start_date or today(),
                **values,
            }
        )

    def _dates(self, name):
        return frappe.db.get_value(
            "Membership", name, ["start_date", "renewal_date", "commitment_end_date"], as_dict=True
        )

    def _assert_dates(self, name, start, **period):
        dates = self._dates(name)
        self.assertEqual(getdate(dates.start_date), getdate(start))
        self.assertEqual(getdate(dates.renewal_date), getdate(add_to_date(start, **period)))

    def test_a_draft_can_start_after_its_old_renewal_date_for_every_period(self):
        for billing_period, months, enforce_minimum, period in PERIODS:
            with self.subTest(billing_period=billing_period, enforce_minimum=enforce_minimum):
                draft = self._new_draft(self._type(billing_period, months, enforce_minimum))
                self._assert_dates(draft["name"], today(), **period)
                later = add_days(draft["renewal_date"], 40)

                self._press({**draft, "start_date": later})

                self._assert_dates(draft["name"], later, **period)

    def test_a_draft_can_get_an_earlier_or_past_start_date(self):
        draft = self._new_draft()
        for days in (30, -30, -800):
            start = add_days(today(), days)
            draft = self._press({**draft, "start_date": start})
            self._assert_dates(draft["name"], start, months=12)
        self.assertEqual(draft["status"], "Draft")

    def test_a_draft_can_change_type_and_start_date_together(self):
        draft = self._new_draft(self._type("Annual"))
        later = add_days(today(), 500)
        self._press({**draft, "start_date": later, "membership_type": self._type("Quarterly", None, 0)})
        self._assert_dates(draft["name"], later, months=3)

    def test_a_draft_can_be_submitted_with_a_new_start_date(self):
        draft = self._new_draft()
        later = add_days(draft["renewal_date"], 40)

        submitted = self._press({**draft, "start_date": later}, "Submit")

        self.assertEqual((submitted["docstatus"], submitted["status"]), (1, "Active"))
        self._assert_dates(draft["name"], later, months=12)

    def test_the_commitment_moves_with_the_start_date(self):
        """It would otherwise end before the membership starts."""
        draft = self._new_draft()
        later = add_days(draft["renewal_date"], 40)
        self._press({**draft, "start_date": later})
        self.assertEqual(
            getdate(self._dates(draft["name"]).commitment_end_date), getdate(add_to_date(later, months=12))
        )

    def test_a_commitment_that_was_set_apart_does_not_move(self):
        agreed = add_days(today(), 1000)
        draft = self._new_draft(commitment_end_date=agreed)
        self._press({**draft, "start_date": add_days(today(), 20)})
        self.assertEqual(getdate(self._dates(draft["name"]).commitment_end_date), getdate(agreed))

    def _assert_refused(self, operation):
        with self.assertRaises(frappe.ValidationError) as refused:
            operation()
        self.assertIn(REFUSED, str(refused.exception))

    def test_a_wrong_renewal_date_from_the_api_is_refused(self):
        yesterday = add_days(today(), -1)
        with self.subTest("new"):
            self._assert_refused(lambda: self._new_draft(renewal_date=yesterday))
        draft = self._new_draft()
        with self.subTest("existing"):
            self._assert_refused(
                lambda: frappe.client.set_value("Membership", draft["name"], "renewal_date", yesterday)
            )
        with self.subTest("together with a later start date"):
            later = add_days(today(), 500)
            self._assert_refused(
                lambda: self._press({**draft, "start_date": later, "renewal_date": add_days(later, -1)})
            )
        self._assert_dates(draft["name"], today(), months=12)

    def test_the_old_renewal_date_does_not_stay_when_there_is_no_new_one(self):
        """A Custom period without months gives no renewal date: empty, as in a new draft of that type."""
        without_months = self._type("Custom", None, 0)
        self.assertIsNone(self._dates(self._new_draft(without_months)["name"]).renewal_date, "precondition")
        draft = self._new_draft()
        self._press({**draft, "membership_type": without_months, "start_date": add_days(today(), 500)})
        self.assertIsNone(self._dates(draft["name"]).renewal_date)

    def test_the_start_date_of_a_submitted_membership_cannot_change(self):
        """Control: Frappe's own rule for a submitted document."""
        submitted = self._press(self._new_draft(), "Submit")
        with self.assertRaises(frappe.UpdateAfterSubmitError):
            self._press({**submitted, "start_date": add_days(today(), 500)}, "Update")
        self._assert_dates(submitted["name"], today(), months=12)
