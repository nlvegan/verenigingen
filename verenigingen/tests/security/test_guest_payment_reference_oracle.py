"""The shared payment-reference ownership lookup must not reveal whether a reference exists (#2045).

``load_owned_reference`` resolves a caller-supplied ``(reference_doctype, reference name)`` for the
guest ``donate.retry_payment`` flow. An unknown name and an existing one the caller does not own
must cost the same number of queries and raise the same message.

(The WSGI half of this module drove the guest ``mollie_checkout.make_payment`` and
``hooks.api.initiate_payment`` endpoints. Both were deleted in #2237 together with the dead guest
checkout page, so that probe went with them; the lookup tests below never touched them.)
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestOwnedReferenceLookup(EnhancedTestCase):
    """The lookup itself, for the shapes the WSGI fixture cannot build cheaply."""

    def _query_count(self, doctype, name, email):
        from frappe.database.database import Database

        from verenigingen.verenigingen_payments.utils.reference_ownership import (
            PaymentReferenceRefused,
            load_owned_reference,
        )

        real_sql = Database.sql
        counter = {"n": 0}

        def counting_sql(db, *args, **kwargs):
            counter["n"] += 1
            return real_sql(db, *args, **kwargs)

        with self.as_user("Guest"):
            with patch.object(Database, "sql", counting_sql):
                with self.assertRaises(PaymentReferenceRefused) as ctx:
                    load_owned_reference(doctype, name, email)
        return counter["n"], str(ctx.exception), len(frappe.local.message_log)

    def _assert_unknown_matches_existing(self, doctype, existing_name, unknown_name):
        self._query_count(doctype, existing_name, "stranger@example.com")  # warm caches
        existing = self._query_count(doctype, existing_name, "stranger@example.com")
        unknown = self._query_count(doctype, unknown_name, "stranger@example.com")
        self.assertEqual(existing, unknown)
        self.assertEqual(existing[1], "Payment reference not found")

    def test_payment_plan_payment_with_a_member_costs_the_same_as_an_unknown_one(self):
        member = self.create_test_member()
        plan_payment = frappe.get_doc(
            {"doctype": "Payment Plan Payment", "installment_number": 1, "amount": 5.0,
             "currency": "EUR", "status": "Pending", "member": member.name}
        )
        plan_payment.insert(ignore_mandatory=True, ignore_links=True)
        self.track_doc("Payment Plan Payment", plan_payment.name)
        self._assert_unknown_matches_existing("Payment Plan Payment", plan_payment.name, "PPP-NOPE-1")

    def test_the_members_own_email_proves_ownership_of_a_plan_payment(self):
        """Control: the Member lookup is real, not a stub that always refuses."""
        from verenigingen.verenigingen_payments.utils.reference_ownership import load_owned_reference

        member = self.create_test_member()
        plan_payment = frappe.get_doc(
            {"doctype": "Payment Plan Payment", "installment_number": 1, "amount": 5.0,
             "currency": "EUR", "status": "Pending", "member": member.name}
        )
        plan_payment.insert(ignore_mandatory=True, ignore_links=True)
        self.track_doc("Payment Plan Payment", plan_payment.name)
        doc = load_owned_reference("Payment Plan Payment", plan_payment.name, f" {member.email.upper()} ")
        self.assertEqual(doc.name, plan_payment.name)

    def test_sales_invoice_costs_the_same_as_an_unknown_one(self):
        member = self.create_test_member()
        invoice = self.create_test_sales_invoice(member.name)
        self.track_doc("Sales Invoice", invoice.name)
        self._assert_unknown_matches_existing("Sales Invoice", invoice.name, "ACC-SINV-NOPE-1")

    def _member_invoice(self, *, link_member_field):
        """A member invoice as the real writers leave it: blank contact_email (#2103).

        Stand-in said plainly: the factory builds the invoice and `db_set` blanks contact_email
        and sets/clears `member`, mirroring (not running) the real invoice writers.
        """
        member = self.create_test_member()
        invoice = self.create_test_sales_invoice(member.name)
        self.track_doc("Sales Invoice", invoice.name)
        invoice.db_set("contact_email", None)
        invoice.db_set("member", member.name if link_member_field else None)
        return member, invoice

    def test_member_invoice_via_member_field_costs_the_same_as_an_unknown_one(self):
        _member, invoice = self._member_invoice(link_member_field=True)
        self._assert_unknown_matches_existing("Sales Invoice", invoice.name, "ACC-SINV-NOPE-1")

    def test_member_invoice_via_customer_costs_the_same_as_an_unknown_one(self):
        _member, invoice = self._member_invoice(link_member_field=False)
        self._assert_unknown_matches_existing("Sales Invoice", invoice.name, "ACC-SINV-NOPE-1")

    def test_the_members_email_proves_ownership_of_a_member_invoice(self):
        from verenigingen.verenigingen_payments.utils.reference_ownership import load_owned_reference

        for link_member_field in (True, False):
            member, invoice = self._member_invoice(link_member_field=link_member_field)
            with self.subTest(link_member_field=link_member_field):
                doc = load_owned_reference("Sales Invoice", invoice.name, f" {member.email.upper()} ")
                self.assertEqual(doc.name, invoice.name)

    def test_an_unknown_invoice_is_not_owned_by_a_member_with_an_empty_customer(self):
        """The customer fallback runs for an unknown invoice too (equal query counts), with an empty
        customer. A Member whose customer is '' must not become that invoice's owner."""
        from verenigingen.verenigingen_payments.utils.reference_ownership import _owner_email_on_file

        member = self.create_test_member()
        member.db_set("customer", "")
        self.assertEqual(frappe.db.count("Member", {"customer": ""}), 1)
        self.assertEqual(_owner_email_on_file("Sales Invoice", "ACC-SINV-NOPE-1"), "")

    def _donation_after_donor_email_change(self):
        """A Donation saved BEFORE its donor's email changed (#2183), through the real writers.

        Donor.save() is the real email-change flow; nothing re-fetches the Donation, so its
        ``donor_email`` snapshot keeps the OLD address (asserted, so the fixture cannot drift).
        """
        donor = frappe.get_doc(
            {"doctype": "Donor", "donor_name": "Own2183", "donor_type": "Individual",
             "donor_email": "own2183.old@example.com", "currency": "EUR"}
        )
        donor.flags.ignore_customer_sync = True
        donor.insert()
        self.track_doc("Donor", donor.name)
        donation = frappe.get_doc(
            {"doctype": "Donation", "donor": donor.name, "donation_date": frappe.utils.today(),
             "amount": 10.0, "mode_of_payment": "Mollie", "status": "One-time",
             "donation_purpose_type": "General", "paid": 0}
        ).insert()
        self.track_doc("Donation", donation.name)
        old_email = donor.donor_email
        donor.donor_email = "own2183.new@example.com"
        donor.flags.ignore_customer_sync = True
        donor.save()
        self.assertEqual(frappe.db.get_value("Donation", donation.name, "donor_email"), old_email)
        return donation, old_email, donor.donor_email

    def test_a_donation_is_owned_by_the_donors_live_email_not_the_snapshot(self):
        """#2183 ruling (a): the Donor's current address proves ownership; the stale snapshot does not."""
        from verenigingen.verenigingen_payments.utils.reference_ownership import (
            PaymentReferenceRefused,
            load_owned_reference,
        )

        donation, old_email, new_email = self._donation_after_donor_email_change()
        self.assertEqual(load_owned_reference("Donation", donation.name, f" {new_email.upper()} ").name,
                         donation.name)
        with self.assertRaises(PaymentReferenceRefused):
            load_owned_reference("Donation", donation.name, old_email)

    def test_donation_costs_the_same_as_an_unknown_one(self):
        donation, _old, _new = self._donation_after_donor_email_change()
        self._assert_unknown_matches_existing("Donation", donation.name, "DON-NOPE-2183")

    def test_a_donation_whose_donor_has_no_email_is_not_owned_by_a_blank_email(self):
        from verenigingen.verenigingen_payments.utils.reference_ownership import _owner_email_on_file

        donation, _old, _new = self._donation_after_donor_email_change()
        frappe.db.set_value("Donor", donation.donor, "donor_email", "")  # stand-in: blank live email
        self.assertEqual(_owner_email_on_file("Donation", donation.name), "")

    def test_a_filter_dict_as_the_name_is_refused_not_read_as_filters(self):
        """get_value reads a dict name as filters: {"donor_email": "%"} must not match a real Donation."""
        from verenigingen.verenigingen_payments.utils.reference_ownership import _owner_email_on_file

        self.assertEqual(_owner_email_on_file("Donation", {"name": ["like", "%"]}), "")


class TestTrimMessageLog(EnhancedTestCase):
    """frappe.throw queues its text BEFORE raising, so catching the exception leaves it for the client."""

    def test_drops_what_was_queued_since_the_mark_and_keeps_what_came_before(self):
        from verenigingen.verenigingen_payments.utils.reference_ownership import trim_message_log

        frappe.msgprint("queued-before-the-call")
        mark = len(frappe.local.message_log)
        with self.assertRaises(frappe.ValidationError):
            frappe.throw("existence-hint-xyz")
        self.assertEqual(len(frappe.local.message_log), mark + 1)

        trim_message_log(mark)

        self.assertEqual(len(frappe.local.message_log), mark)
        self.assertIn("queued-before-the-call", frappe.local.message_log[-1]["message"])
