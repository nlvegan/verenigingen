"""#5081: the Treasurer marks a donation as paid, which sends the donor the receipt. Only that.

The button is on the Donor form, which the Treasurer already has. The Treasurer gets no right on Donation,
also not "read": that would open the ANBI report with the tax numbers of donors.

Users get the real role profiles. Jobs are counted by recording frappe.enqueue (counted, not run).

Run:
    bench --site test_site_13 run-tests --app verenigingen \
        --module verenigingen.tests.payment.test_treasurer_marks_donation_paid_5081
"""

from unittest.mock import patch

import frappe
import frappe.client
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
from verenigingen.tests.utils.notification_state import own_notification_keys
from verenigingen.tests.utils.reminder_mail_state import (
    clear_email_cooldowns,
    configure_notification_key,
    ensure_outgoing_email_account,
)
from verenigingen.verenigingen.doctype.donation.donation import (
    mark_donation_paid_as_treasurer,
    send_payment_confirmation_email,
)

RECEIPT = "send_payment_confirmation_email"
TREASURER = "Verenigingen Treasurer"
FULL = ("read", "write", "create", "delete")
# What each profile may do with a donation: the same before and after #5081.
RIGHTS_5081 = {
    "Verenigingen System Administrator": FULL,
    "Verenigingen Administrator": FULL,
    "Verenigingen Webhook User": ("read", "write", "create"),
    TREASURER: (),
    "Verenigingen National Board Member": (),
    "Verenigingen Chapter Board Member": (),
    "Verenigingen Staff": (),
    "Verenigingen Auditor": (),
    "Verenigingen Team Leader": (),
    "Verenigingen Volunteer": (),
    "Verenigingen Member": (),
}
BOOKINGS = ("Journal Entry", "Payment Entry", "Bank Transaction", "GL Entry", "Sales Invoice")


class DonationPaidBase5081(EnhancedTestCase):
    def user_5081(self, profile):
        user = self.create_test_user(
            f"5081-{frappe.generate_hash(length=8)}@example.org", roles=["Verenigingen Member"]
        )  # the profile replaces this role
        grant_matching_role_profiles(user.name, profile)
        return user.name

    def donation_5081(self, **values):
        return frappe.get_doc(
            {
                "doctype": "Donation",
                "donor": self.create_test_donor().name,
                "amount": 25,
                "donation_date": today(),
                "mode_of_payment": "Bank Transfer",
                **values,
            }
        ).insert()

    def mark_5081(self, donation, user):
        """Press the button as this user; the receipts that were queued."""
        receipts = []
        with patch("verenigingen.verenigingen.doctype.donation.donation.frappe.enqueue") as enqueue:
            try:
                with self.as_user(user):
                    mark_donation_paid_as_treasurer(donation)
            finally:
                receipts = [c for c in enqueue.call_args_list if c.args and c.args[0].endswith(RECEIPT)]
        return receipts

    def assert_refused_5081(self, donation, user, message=None, error=frappe.ValidationError):
        with patch("verenigingen.verenigingen.doctype.donation.donation.queue_payment_receipt") as receipt:
            with self.as_user(user), self.assertRaisesRegex(error, message or ""):
                mark_donation_paid_as_treasurer(donation)
        receipt.assert_not_called()

    def stored_5081(self, name):
        """Everything of the donation but the paid mark and who saved it when."""
        row = frappe.get_doc("Donation", name).as_dict()
        for field in ("paid", "modified", "modified_by"):
            row.pop(field)
        return frappe.as_json(row)


class TestTreasurerMarksPaid5081(DonationPaidBase5081):
    def setUp(self):
        super().setUp()
        self.treasurer = self.user_5081(TREASURER)

    def test_paid_one_receipt_nothing_else(self):
        donation = self.donation_5081(donation_notes="5081")
        stored = self.stored_5081(donation.name)
        booked = {doctype: frappe.db.count(doctype) for doctype in BOOKINGS}

        receipts = self.mark_5081(donation.name, self.treasurer)

        self.assertEqual([c.kwargs["donation_id"] for c in receipts], [donation.name])
        self.assertEqual(frappe.db.get_value("Donation", donation.name, "paid"), 1)
        self.assertEqual(self.stored_5081(donation.name), stored)
        self.assertEqual({doctype: frappe.db.count(doctype) for doctype in BOOKINGS}, booked)
        self.assertEqual(
            frappe.db.get_value("Donation History", {"donation_reference": donation.name}, "paid"), 1,
            "the list on the donor, from which the button takes the unpaid ones",
        )

    def test_the_treasurer_sees_the_unpaid_donation_on_the_donor(self):
        """The button is there and takes the donation from this list."""
        donation = self.donation_5081()
        with self.as_user(self.treasurer):
            donor = frappe.client.get("Donor", donation.donor)
        self.assertEqual([(r["donation_reference"], r["paid"]) for r in donor["donor_history"]], [(donation.name, 0)])

    def test_who_did_it_is_recorded(self):
        donation = self.donation_5081()
        # Mock justified: in a test run Frappe leaves out the change log, on a real site it writes it
        with patch("frappe.in_test", False):
            self.mark_5081(donation.name, self.treasurer)
        self.assertEqual(frappe.db.get_value("Donation", donation.name, "modified_by"), self.treasurer)
        version = frappe.get_last_doc("Version", {"ref_doctype": "Donation", "docname": donation.name})
        self.assertEqual(version.owner, self.treasurer)
        self.assertIn("paid", [change[0] for change in frappe.parse_json(version.data)["changed"]])

    def test_a_second_click_sends_no_second_receipt(self):
        donation = self.donation_5081()
        self.assertEqual(len(self.mark_5081(donation.name, self.treasurer)), 1)
        self.assert_refused_5081(donation.name, self.treasurer, "already marked as paid")

    def test_a_submitted_or_cancelled_donation(self):
        for docstatus, message in ((1, "Not allowed to change .*Paid"), (2, "Cannot edit cancelled document")):
            with self.subTest(message):
                donation = self.donation_5081()
                frappe.db.set_value("Donation", donation.name, "docstatus", docstatus)
                self.assert_refused_5081(donation.name, self.treasurer, message)
                self.assertEqual(frappe.db.get_value("Donation", donation.name, "paid"), 0)

    def test_an_unknown_donation(self):
        self.assert_refused_5081("Assoc-Dnt-5081", self.treasurer, error=frappe.DoesNotExistError)

    def test_a_waiting_mollie_donation_keeps_its_payment_id(self):
        """The late notification finds the donation by it: test_mollie_gap_donation_financial_chain."""
        payment_id = f"tr_{frappe.generate_hash(length=10)}"
        donation = self.donation_5081(mode_of_payment="Mollie", payment_id=payment_id)
        self.assertEqual(len(self.mark_5081(donation.name, self.treasurer)), 1)
        self.assertEqual(frappe.db.get_value("Donation", donation.name, "payment_id"), payment_id)

    def test_the_purpose_is_not_changed_for_want_of_a_right(self):
        """Without write right the validation makes "Specific Goal" without a text "General"."""
        donation = self.donation_5081()
        frappe.db.set_value("Donation", donation.name, "donation_purpose_type", "Specific Goal")
        self.assert_refused_5081(donation.name, self.treasurer, "Specific Goal Description is required")
        self.assertEqual(
            frappe.db.get_value("Donation", donation.name, ["donation_purpose_type", "paid"]), ("Specific Goal", 0)
        )


class TestReceiptPerDonation5081(DonationPaidBase5081):
    """The mail has a cooldown of 60 minutes: per donation, not per donor."""

    KEY = "donation_payment_confirmation"

    def setUp(self):
        super().setUp()
        ensure_outgoing_email_account(self)
        self.addCleanup(clear_email_cooldowns)
        clear_email_cooldowns()
        own_notification_keys(self, self.KEY)
        configure_notification_key(self.KEY, 1, 60)

    def test_two_donations_of_one_donor_give_two_receipts(self):
        first = self.donation_5081()
        second = self.donation_5081(donor=first.donor)
        treasurer = self.user_5081(TREASURER)
        for donation in (first, second):
            job = self.mark_5081(donation.name, treasurer)[0]
            self.assertTrue(send_payment_confirmation_email(job.kwargs["donation_id"]))
        self.assertFalse(send_payment_confirmation_email(first.name), "the same donation again")
        mailed = [mail["kwargs"]["reference_name"] for mail in self.get_sent_emails(method="frappe.sendmail")]
        self.assertEqual(mailed, [first.name, second.name])


class TestNobodyElseAndNothingElse5081(DonationPaidBase5081):
    def test_the_rights_of_every_profile_are_what_they_were(self):
        donation = self.donation_5081()
        self.assertEqual(
            set(RIGHTS_5081), set(frappe.get_all("Role Profile", {"name": ["like", "Verenigingen %"]}, pluck="name"))
        )
        for profile, rights in RIGHTS_5081.items():
            with self.subTest(profile):
                user = self.user_5081(profile)
                has = tuple(p for p in FULL if frappe.has_permission("Donation", p, doc=donation, user=user))
                self.assertEqual(has, rights)

    def test_no_other_profile_can_use_the_function(self):
        donation = self.donation_5081()
        for profile in set(RIGHTS_5081) - {TREASURER}:
            with self.subTest(profile):
                self.assert_refused_5081(donation.name, self.user_5081(profile), error=frappe.PermissionError)
        self.assert_refused_5081(donation.name, "Guest", error=frappe.PermissionError)
        self.assertEqual(frappe.db.get_value("Donation", donation.name, "paid"), 0)

    def test_an_administrator_still_ticks_it_on_the_form(self):
        donation = self.donation_5081()
        with self.as_user(self.user_5081("Verenigingen Administrator")):
            frappe.client.set_value("Donation", donation.name, "paid", 1)
        self.assertEqual(frappe.db.get_value("Donation", donation.name, "paid"), 1)

    def test_every_other_way_is_refused_to_the_treasurer(self):
        from frappe.desk.doctype.bulk_update.bulk_update import submit_cancel_or_update_docs
        from frappe.desk.form.save import savedocs

        from verenigingen.api.anbi_operations import generate_anbi_report
        from verenigingen.templates.pages.donate import mark_donation_paid

        donation = self.donation_5081()
        stored = self.stored_5081(donation.name)
        changed = {**donation.as_dict(), "amount": 9999, "paid": 1}
        new = {
            "doctype": "Donation", "donor": donation.donor, "amount": 1, "donation_date": today(),
            "mode_of_payment": "Bank Transfer",
        }
        ways = {
            "set_value paid": lambda: frappe.client.set_value("Donation", donation.name, "paid", 1),
            "set_value amount": lambda: frappe.client.set_value("Donation", donation.name, "amount", 9999),
            "set_value donor": lambda: frappe.client.set_value("Donation", donation.name, "donor", "x"),
            "client.save": lambda: frappe.client.save(frappe.as_json(changed)),
            "the form": lambda: savedocs(frappe.as_json(changed), "Save"),
            "client.insert": lambda: frappe.client.insert(new),
            "client.delete": lambda: frappe.client.delete("Donation", donation.name),
            "read": lambda: frappe.client.get("Donation", donation.name),
            "list": lambda: frappe.get_list("Donation"),
            "Data Import": lambda: frappe.get_doc(
                {"doctype": "Data Import", "reference_doctype": "Donation", "import_type": "Update Existing Records"}
            ).insert(),
        }
        treasurer = self.user_5081(TREASURER)
        for way, call in ways.items():
            with self.subTest(way), self.as_user(treasurer), self.assertRaises(frappe.PermissionError):
                call()
        with self.subTest("the ANBI report, with tax numbers"), self.as_user(treasurer):
            with self.assertRaisesRegex(frappe.ValidationError, "Insufficient permissions"):
                generate_anbi_report(today(), today(), include_bsn=1)
        with self.subTest("the function of the donation page"), self.as_user(treasurer):
            self.assertEqual(mark_donation_paid(donation.name), {"error": "Insufficient permissions"})
        # Mock justified: bulk edit commits or rolls back per document, and that would take the donation of this test
        with self.subTest("bulk edit"), patch("frappe.db.commit"), patch("frappe.db.rollback"):
            with self.as_user(treasurer):
                failed = submit_cancel_or_update_docs(
                    "Donation", frappe.as_json([donation.name]), "update", frappe.as_json({"paid": 1})
                )
            self.assertEqual(failed, [donation.name])
        self.assertEqual(frappe.db.get_value("Donation", donation.name, "paid"), 0)
        self.assertEqual(self.stored_5081(donation.name), stored)
