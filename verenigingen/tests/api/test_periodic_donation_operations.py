# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt
"""
Meaningful test suite for verenigingen/api/periodic_donation_operations.py

This module covers the ANBI periodic-donation-agreement API:
  - create_periodic_agreement   (high_security_api, FINANCIAL)
  - link_donation_to_agreement  (critical_api, FINANCIAL)  -- no production callers,
                                 but whitelisted/reachable, so still exercised here.
  - send_renewal_reminders      (critical_api, FINANCIAL)
  - generate_tax_receipts       (critical_api, FINANCIAL)
  - export_agreements           (standard_api, REPORTING)

Each function gets a happy path asserting the real returned data, plus error/edge
cases. The OperationResult contract (.success / .data / .errors / .message) is
asserted explicitly. ANBI-specific business rules (5-year minimum, end-date
calculation, payment-amount split, ANBI vs pledge classification) are asserted on
the actually-persisted agreement records, since the API delegates to the
controller for those calculations.
"""

import json
from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_years, flt, today

from verenigingen.api.periodic_donation_operations import (
    create_periodic_agreement,
    export_agreements,
    generate_agreement_pdf,
    generate_tax_receipts,
    link_donation_to_agreement,
    render_agreement_html,
    render_tax_receipt_html,
    send_renewal_reminders,
)
from verenigingen.tests.fixtures.dutch_validation_helpers import generate_valid_bsn
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.notification_state import own_notification_keys
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account
from verenigingen.tests.utils.clock_race import assert_written_today


class TestPeriodicDonationOperations(VereningingenTestCase):
    """The @critical_api / @high_security_api / @standard_api decorators
    serialize the returned OperationResult into the *nested* dict schema, so
    callers see a plain dict, not an OperationResult object:

        success: {"success": True,  "data": {...}, "meta": {"message": "..."}}
        failure: {"success": False, "error": {"message": "...", "errors": [...]}}

    The accessor helpers below normalize that contract for the assertions.
    """

    # ------------------------------------------------------------------ #
    # OperationResult-dict accessors
    # ------------------------------------------------------------------ #
    @staticmethod
    def _ok(result):
        return result["success"] is True

    @staticmethod
    def _data(result):
        return result.get("data") or {}

    @staticmethod
    def _errors(result):
        err = result.get("error") or {}
        return err.get("errors") or ([err["message"]] if err.get("message") else [])

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _make_donor(self, **kwargs):
        """Persist a donor via the base-class factory (tracked for cleanup).

        When the donor gives ANBI consent (anbi_consent=1) we also attach a
        valid (eleven-proof) BSN, because the ANBI validation service requires
        Individual donors to carry a tax identifier for ANBI-eligible
        agreements. Without consent we leave BSN unset to exercise the
        non-ANBI / warning paths.
        """
        if kwargs.get("anbi_consent") and "bsn_citizen_service_number" not in kwargs:
            kwargs["bsn_citizen_service_number"] = generate_valid_bsn()
        return self.create_test_donor(**kwargs)

    def _make_paid_donation(self, donor_name, amount=100.0, **kwargs):
        """Persist a paid donation linked to a donor (tracked for cleanup)."""
        kwargs.setdefault("paid", 1)
        return self.create_test_donation(donor=donor_name, amount=amount, **kwargs)

    # ================================================================== #
    # create_periodic_agreement
    # ================================================================== #
    def test_create_agreement_happy_path_returns_real_agreement(self):
        donor = self._make_donor(anbi_consent=1)

        result = create_periodic_agreement(
            donor=donor.name,
            annual_amount=1200,
            payment_frequency="Monthly",
            payment_method="Bank Transfer",
            agreement_type="Private Written",
        )

        self.assertTrue(self._ok(result), f"creation failed: {self._errors(result)}")
        agreement_name = self._data(result)["agreement"]
        self.assertTrue(agreement_name)
        self.track_doc("Periodic Donation Agreement", agreement_name)

        agreement = frappe.get_doc("Periodic Donation Agreement", agreement_name)
        # Returned agreement_number must match what was persisted.
        self.assertEqual(self._data(result)["agreement_number"], agreement.agreement_number)
        self.assertTrue(agreement.agreement_number.startswith("PDA-"))

        # Real field values persisted by the API.
        self.assertEqual(agreement.donor, donor.name)
        self.assertEqual(flt(agreement.annual_amount), 1200.0)
        self.assertEqual(agreement.payment_frequency, "Monthly")
        self.assertEqual(agreement.payment_method, "Bank Transfer")
        self.assertEqual(agreement.agreement_type, "Private Written")
        # The API explicitly sets status="Draft".
        self.assertEqual(agreement.status, "Draft")
        # start_date defaulted to today().
        assert_written_today(self, agreement.start_date)

    def test_create_agreement_computes_monthly_payment_amount(self):
        donor = self._make_donor(anbi_consent=1)
        result = create_periodic_agreement(
            donor=donor.name,
            annual_amount=1200,
            payment_frequency="Monthly",
            payment_method="Bank Transfer",
        )
        self.assertTrue(self._ok(result), self._errors(result))
        self.track_doc("Periodic Donation Agreement", self._data(result)["agreement"])

        agreement = frappe.get_doc("Periodic Donation Agreement", self._data(result)["agreement"])
        # 1200 / 12 == 100 monthly.
        self.assertEqual(flt(agreement.payment_amount), 100.0)

    def test_create_agreement_computes_quarterly_payment_amount(self):
        donor = self._make_donor(anbi_consent=1)
        result = create_periodic_agreement(
            donor=donor.name,
            annual_amount=1200,
            payment_frequency="Quarterly",
            payment_method="Bank Transfer",
        )
        self.assertTrue(self._ok(result), self._errors(result))
        self.track_doc("Periodic Donation Agreement", self._data(result)["agreement"])

        agreement = frappe.get_doc("Periodic Donation Agreement", self._data(result)["agreement"])
        # 1200 / 4 == 300 quarterly.
        self.assertEqual(flt(agreement.payment_amount), 300.0)

    def test_create_agreement_computes_anbi_5year_end_date(self):
        donor = self._make_donor(anbi_consent=1)
        start = today()
        result = create_periodic_agreement(
            donor=donor.name,
            annual_amount=1200,
            payment_frequency="Annually",
            payment_method="Bank Transfer",
            start_date=start,
        )
        self.assertTrue(self._ok(result), self._errors(result))
        self.track_doc("Periodic Donation Agreement", self._data(result)["agreement"])

        agreement = frappe.get_doc("Periodic Donation Agreement", self._data(result)["agreement"])
        # Default duration for an ANBI-eligible agreement is the 5-year minimum,
        # so end_date should be start + 5 years.
        self.assertEqual(str(agreement.end_date), str(add_years(start, 5)))
        # An ANBI-eligible 5-year agreement is classified as an ANBI periodic
        # donation agreement (Dutch tax compliance rule).
        self.assertEqual(agreement.anbi_eligible, 1)
        self.assertEqual(agreement.commitment_type, "ANBI Periodic Donation Agreement")

    def test_create_agreement_without_anbi_consent_is_rejected_for_anbi_default(self):
        """An ANBI-eligible agreement (the default) requires donor ANBI consent.

        The API only msgprint-warns about missing consent, but the controller's
        validate()->validate_anbi_eligibility() enforces it as a hard, fail-closed
        rule (consent is mandatory before reporting to the Belastingdienst). So a
        no-consent donor with the default ANBI-eligible agreement is rejected.
        """
        donor = self._make_donor(anbi_consent=0)
        result = create_periodic_agreement(
            donor=donor.name,
            annual_amount=600,
            payment_frequency="Monthly",
            payment_method="Bank Transfer",
        )
        self.assertFalse(self._ok(result))
        joined = " ".join(self._errors(result))
        self.assertIn("ANBI consent", joined)
        # Nothing should have been persisted.
        self.assertFalse(frappe.db.exists("Periodic Donation Agreement", {"donor": donor.name}))

    def test_create_agreement_invalid_amount_fails_gracefully(self):
        """Zero annual amount violates validate_annual_amount; API returns failure."""
        donor = self._make_donor(anbi_consent=1)
        result = create_periodic_agreement(
            donor=donor.name,
            annual_amount=0,
            payment_frequency="Monthly",
            payment_method="Bank Transfer",
        )
        self.assertFalse(self._ok(result))
        self.assertTrue(self._errors(result))
        # No agreement should have been persisted for this donor.
        self.assertFalse(
            frappe.db.exists("Periodic Donation Agreement", {"donor": donor.name}),
            "A failed creation must not leave an agreement behind",
        )

    def test_create_agreement_missing_donor_fails_gracefully(self):
        result = create_periodic_agreement(
            donor="Nonexistent-Donor-XYZ",
            annual_amount=1200,
            payment_frequency="Monthly",
            payment_method="Bank Transfer",
        )
        self.assertFalse(self._ok(result))
        self.assertTrue(self._errors(result))

    def test_create_agreement_sepa_without_mandate_is_refused(self):
        """#781: SEPA Direct Debit with no sepa_mandate must not mint an inert
        agreement. The collection pipeline resolves mandates by Member only, and
        this API has no way to create a usable one for a Donor (#762) — an
        agreement created this way would carry the SEPA payment method forever
        with nothing that could ever collect it.
        """
        donor = self._make_donor(anbi_consent=1)

        result = create_periodic_agreement(
            donor=donor.name,
            annual_amount=1200,
            payment_frequency="Monthly",
            payment_method="SEPA Direct Debit",
            agreement_type="Private Written",
        )

        self.assertFalse(self._ok(result), "SEPA Direct Debit without a mandate must be refused")
        self.assertTrue(self._errors(result))
        self.assertIn("SEPA", " ".join(self._errors(result)))
        self.assertFalse(
            frappe.db.exists("Periodic Donation Agreement", {"donor": donor.name}),
            "A refused SEPA creation must not leave an inert agreement behind",
        )

    def test_create_agreement_sepa_with_existing_mandate_still_works(self):
        """The sepa_mandate parameter remains usable for a caller that already
        holds a valid mandate — the guard added for #781 must refuse only the
        mandate-less case, not SEPA Direct Debit outright.
        """
        donor = self._make_donor(anbi_consent=1)
        mandate = self.create_test_sepa_mandate()

        result = create_periodic_agreement(
            donor=donor.name,
            annual_amount=1200,
            payment_frequency="Monthly",
            payment_method="SEPA Direct Debit",
            agreement_type="Private Written",
            sepa_mandate=mandate.name,
        )

        self.assertTrue(self._ok(result), f"creation failed: {self._errors(result)}")
        agreement_name = self._data(result)["agreement"]
        self.track_doc("Periodic Donation Agreement", agreement_name)

        agreement = frappe.get_doc("Periodic Donation Agreement", agreement_name)
        self.assertEqual(agreement.payment_method, "SEPA Direct Debit")
        self.assertEqual(agreement.sepa_mandate, mandate.name)

    # ------------------------------------------------------------------ #
    # payment_method mapping (#744)
    #
    # Periodic Donation Agreement.payment_method is a Select with exactly
    # three options: "SEPA Direct Debit", "Bank Transfer", "Other". Before
    # the fix, create_periodic_agreement assigned the caller-supplied string
    # straight into that field with no check -- Frappe's _validate_selects()
    # then rejects it at insert() time.
    #
    # The path that used to forward the Donation Form's own payment_method value
    # (options: Bank Transfer, SEPA Direct Debit, Mollie, Cash, Check) was the
    # web_form donation_form's create_periodic_agreement_from_donation, removed
    # in #813. Three of those five have no equivalent Select option here.
    # ------------------------------------------------------------------ #
    def test_create_agreement_accepts_exact_select_options_unchanged(self):
        """The three exact Select options must pass through unmapped.

        "SEPA Direct Debit" additionally needs a mandate: #781 (merged to develop
        after this test was written) refuses that method without one, because the
        collection pipeline resolves mandates by Member and an agreement created
        without one could never be collected. This test predates that guard and
        asserted the method was accepted bare, which was true when written and is
        not any more. Supplying a mandate keeps the assertion about what this test
        is actually for -- that the value is stored unmapped -- instead of
        re-asserting #781's refusal, which its own tests already cover.
        """
        donor = self._make_donor(anbi_consent=1)
        mandate = self.create_test_sepa_mandate()
        for value in ("SEPA Direct Debit", "Bank Transfer", "Other"):
            extra = {"sepa_mandate": mandate.name} if value == "SEPA Direct Debit" else {}
            result = create_periodic_agreement(
                donor=donor.name,
                annual_amount=1200,
                payment_frequency="Monthly",
                payment_method=value,
                **extra,
            )
            self.assertTrue(self._ok(result), f"{value} should be accepted as-is: {self._errors(result)}")
            agreement_name = self._data(result)["agreement"]
            self.track_doc("Periodic Donation Agreement", agreement_name)
            agreement = frappe.get_doc("Periodic Donation Agreement", agreement_name)
            self.assertEqual(agreement.payment_method, value)

    def test_create_agreement_maps_donation_form_only_methods_to_other(self):
        """Mollie, Cash and Check are valid Donation Form payment methods with no
        direct equivalent on the agreement's 3-option Select. They must map to
        the genuine catch-all "Other" bucket instead of raising ValidationError
        (this is not the #427 anti-pattern: "Other" is the correct bucket for
        exactly this class of value, unlike silently defaulting to a specific,
        wrong option such as "Bank Transfer")."""
        donor = self._make_donor(anbi_consent=1)
        for value in ("Mollie", "Cash", "Check"):
            result = create_periodic_agreement(
                donor=donor.name,
                annual_amount=1200,
                payment_frequency="Monthly",
                payment_method=value,
            )
            self.assertTrue(self._ok(result), f"{value} should map to Other: {self._errors(result)}")
            agreement_name = self._data(result)["agreement"]
            self.track_doc("Periodic Donation Agreement", agreement_name)
            agreement = frappe.get_doc("Periodic Donation Agreement", agreement_name)
            self.assertEqual(agreement.payment_method, "Other")

    def test_create_agreement_rejects_unrecognized_payment_method(self):
        """An unrecognized value (typo, forged request, future donation-form
        option this map hasn't been taught yet) must fail loudly with a clear
        message -- not be silently coerced into any bucket (#427)."""
        donor = self._make_donor(anbi_consent=1)
        result = create_periodic_agreement(
            donor=donor.name,
            annual_amount=1200,
            payment_frequency="Monthly",
            payment_method="Bitcoin",
        )
        self.assertFalse(self._ok(result))
        joined = " ".join(self._errors(result))
        self.assertIn("Bitcoin", joined)
        self.assertFalse(frappe.db.exists("Periodic Donation Agreement", {"donor": donor.name}))

    # ================================================================== #
    # link_donation_to_agreement
    #   NOTE: this whitelisted API has NO production callers (verified via
    #   grep). It is reachable as a whitelisted endpoint, so it is still
    #   tested here.
    # ================================================================== #
    def test_link_donation_happy_path_links_both_sides(self):
        donor = self._make_donor(anbi_consent=1)
        agreement = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")
        donation = self._make_paid_donation(donor.name, amount=150.0)

        result = link_donation_to_agreement(donation=donation.name, agreement=agreement.name)
        self.assertTrue(self._ok(result), f"link failed: {self._errors(result)}")

        # Donation side: link persisted on the donation record.
        self.assertEqual(
            frappe.db.get_value("Donation", donation.name, "periodic_donation_agreement"),
            agreement.name,
        )

        # Agreement side: donation appears in the agreement's child table with the
        # correct amount and Paid status (donation.paid == 1).
        agreement.reload()
        linked = [d for d in agreement.donations if d.donation == donation.name]
        self.assertEqual(len(linked), 1, "donation should appear exactly once in agreement table")
        self.assertEqual(flt(linked[0].amount), 150.0)
        self.assertEqual(linked[0].status, "Paid")

    def test_link_donation_donor_mismatch_rejected(self):
        donor_a = self._make_donor(anbi_consent=1)
        donor_b = self._make_donor(anbi_consent=1)
        agreement = self.create_anbi_compliant_agreement(donor=donor_a.name, status="Active")
        # Donation belongs to a DIFFERENT donor.
        donation = self._make_paid_donation(donor_b.name, amount=100.0)

        result = link_donation_to_agreement(donation=donation.name, agreement=agreement.name)
        self.assertFalse(self._ok(result))
        self.assertTrue(self._errors(result))
        # No cross-donor link must be persisted.
        self.assertFalse(frappe.db.get_value("Donation", donation.name, "periodic_donation_agreement"))

    def test_link_donation_already_linked_rejected(self):
        donor = self._make_donor(anbi_consent=1)
        agreement = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")
        donation = self._make_paid_donation(donor.name, amount=100.0)

        first = link_donation_to_agreement(donation=donation.name, agreement=agreement.name)
        self.assertTrue(self._ok(first), self._errors(first))

        # Re-linking the same donation must be rejected.
        second = link_donation_to_agreement(donation=donation.name, agreement=agreement.name)
        self.assertFalse(self._ok(second))
        self.assertTrue(self._errors(second))

    def _interactive_buckets_for(self, name_fragment):
        """Live rate-limit counters (key -> count) whose operation key contains name_fragment."""
        import redis

        r = redis.from_url(frappe.conf.redis_cache)
        keys = r.keys(f"cor_rate_limit:{frappe.local.site}:*:*{name_fragment}*")
        return {k.decode(): int(r.get(k)) for k in keys}

    def _clear_buckets_for(self, name_fragment):
        import redis

        r = redis.from_url(frappe.conf.redis_cache)
        for k in r.keys(f"cor_rate_limit:{frappe.local.site}:*:*{name_fragment}*"):
            r.delete(k)

    def test_link_donation_to_agreement_consumes_one_rate_limit_bucket(self):
        """#352: one user action must tick ONE counter (link_donation_to_agreement's), not also
        the interactive ``link_donation`` counter of the controller method it calls.

        Drives the REAL limiter: the in_test bypass is lifted for the call,
        and the live redis counters of the WHOLE site are read back (any second counter fails it, whichever decorated method ticked it).
        """
        from unittest.mock import MagicMock

        donor = self._make_donor(anbi_consent=1)
        agreement = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")
        donation = self._make_paid_donation(donor.name, amount=150.0)

        self._cleanup_test_mocks()  # drops the harness's validate_rate_limits stub (idempotent)
        saved = (frappe.flags.in_test, getattr(frappe.local, "request", None))
        self.addCleanup(self._restore_request_and_flags, saved)
        self.addCleanup(self._clear_buckets_for, "")
        self._clear_buckets_for("")
        # Mock justified: Infrastructure - the limiter skips itself under in_test and needs a request
        frappe.flags.in_test = False
        frappe.local.request = MagicMock(method="POST", environ={"REMOTE_ADDR": "203.0.113.9"})

        result = link_donation_to_agreement(donation=donation.name, agreement=agreement.name)
        buckets = self._interactive_buckets_for("")
        operations = sorted(k.split(":")[3] for k in buckets)
        frappe.flags.in_test, frappe.local.request = saved  # Mock justified: Infrastructure

        self.assertTrue(self._ok(result), f"link failed: {self._errors(result)}")
        self.assertEqual(
            operations,
            ["verenigingen.api.periodic_donation_operations.link_donation_to_agreement"],
            f"one action ticked more than the endpoint's own bucket: {buckets}",
        )
        self.assertEqual(list(buckets.values()), [1])

    @staticmethod
    def _restore_request_and_flags(saved):
        frappe.flags.in_test, frappe.local.request = saved  # Mock justified: Infrastructure

    def test_link_donation_refuses_a_caller_without_donation_write(self):
        """The swap from ``link_donation`` to ``add_donation_link`` must not open a way in: a
        caller who cannot write a Donation is refused and nothing is linked on either side."""
        donor = self._make_donor(anbi_consent=1)
        agreement = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")
        donation = self._make_paid_donation(donor.name, amount=150.0)
        self.expectErrorLog("Donation Linking Error")  # the refusal is logged by the endpoint
        # National Board Member: its profile clears the endpoint's CRITICAL security gate (and the
        # callee's HIGH one), so the refusal under test is the doctype permission, not the decorator.
        # Its roles carry no write on Donation. They do on Periodic Donation Agreement (the Staff role), so the
        # Donation side alone must refuse.
        attacker = self.create_test_user(f"nolink-{frappe.generate_hash(length=6)}@example.com")
        attacker.append("role_profiles", {"role_profile": "Verenigingen National Board Member"})
        attacker.save(ignore_permissions=True)
        frappe.set_user(attacker.name)
        self.addCleanup(frappe.set_user, "Administrator")
        # Precondition: the attacker really lacks the permission the API relies on
        self.assertFalse(frappe.has_permission("Donation", "write", doc=donation.name))
        self.assertTrue(frappe.has_permission("Periodic Donation Agreement", "write", doc=agreement.name))

        result = link_donation_to_agreement(donation=donation.name, agreement=agreement.name)

        frappe.set_user("Administrator")
        self.assertFalse(self._ok(result), "an unauthorised caller was allowed to link")
        # Agreement side only. The Donation side is NOT asserted: an unauthorised refusal today still
        # leaves the donation's own link written (a separate, pre-existing partial write, issue 2281; see the
        # tracker). Do not read this test as covering it.
        agreement.reload()
        self.assertEqual([d for d in agreement.donations if d.donation == donation.name], [])

    def _failed_link_audit_rows(self, since):
        """Real API Audit Log rows: api_call_failed events for the link endpoint after ``since``."""
        rows = frappe.get_all(
            "API Audit Log",
            filters={"event_type": "api_call_failed", "creation": [">=", since]},
            fields=["name", "details"],
        )
        return [r for r in rows if "link_donation_to_agreement" in (r.details or "")]

    def test_refused_link_is_audited_as_failed_and_a_successful_link_is_not(self):
        """#352 review N1: with the inner ``link_donation`` decorator gone, a refused link
        reached the audit trail only as the OUTER ``api_call_success`` (the endpoint catches
        the error and returns a failure result). The endpoint now records the failure itself.
        Asserted on real API Audit Log rows."""
        from frappe.utils import now_datetime

        donor = self._make_donor(anbi_consent=1)
        agreement = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")
        ok_donation = self._make_paid_donation(donor.name, amount=150.0)
        refused_donation = self._make_paid_donation(donor.name, amount=75.0)
        self.expectErrorLog("Donation Linking Error")

        since = now_datetime()
        self.assertTrue(self._ok(link_donation_to_agreement(donation=ok_donation.name, agreement=agreement.name)))
        self.assertEqual(self._failed_link_audit_rows(since), [], "a successful link must record no failure")

        attacker = self.create_test_user(f"nolink-{frappe.generate_hash(length=6)}@example.com")
        attacker.append("role_profiles", {"role_profile": "Verenigingen National Board Member"})
        attacker.save(ignore_permissions=True)
        frappe.set_user(attacker.name)
        self.addCleanup(frappe.set_user, "Administrator")
        result = link_donation_to_agreement(donation=refused_donation.name, agreement=agreement.name)
        frappe.set_user("Administrator")

        self.assertFalse(self._ok(result))
        rows = self._failed_link_audit_rows(since)
        self.assertEqual(len(rows), 1, f"a refused link must record exactly one api_call_failed: {rows}")
        details = json.loads(rows[0].details)
        self.assertEqual(details["function"], "link_donation_to_agreement")
        self.assertEqual(details["security_level"], "critical")
        self.assertEqual(details["user"], attacker.name)
        self.assertEqual(frappe.db.get_value("API Audit Log", rows[0].name, "user"), attacker.name)

    # ================================================================== #
    # send_renewal_reminders
    #
    # An expiring Active agreement whose donor has a donor_email must be
    # reminded: the per-agreement body sends the email and then records a
    # "Renewal reminder sent" audit comment via
    # ``frappe.get_doc(...).add_comment("Comment", ...)``. So such an agreement
    # bumps ``sent_count`` and gains a reminder comment, while far-future
    # agreements (outside the window) are never touched.
    # ================================================================== #
    def test_send_renewal_reminders_query_selects_only_expiring_active_agreements(self):
        # The reminder counts only a mail really queued (#2044): with the key disabled or in
        # cooldown this test used to pass on a skipped send, so put the key in a sending state.
        ensure_outgoing_email_account(self)
        own_notification_keys(self, "periodic_donation_expiry")
        # Expiring soon (end_date within the window) and Active.
        donor_soon = self._make_donor(anbi_consent=1)
        expiring = self.create_anbi_compliant_agreement(donor=donor_soon.name, status="Active")
        near_end = add_days(today(), 30)
        frappe.db.set_value("Periodic Donation Agreement", expiring.name, "end_date", near_end)
        self.assertTrue(frappe.db.get_value("Donor", donor_soon.name, "donor_email"))

        # Far-future end date -> outside a 90-day window.
        donor_far = self._make_donor(anbi_consent=1)
        far = self.create_anbi_compliant_agreement(donor=donor_far.name, status="Active")
        frappe.db.set_value("Periodic Donation Agreement", far.name, "end_date", add_days(today(), 400))

        # Mock justified: send_renewal_reminders commits; a commit here would make the seeded
        # notification row and master switch permanent for every later class (#2053). Everything
        # the test reads back is in the same transaction.
        with patch.object(frappe.db, "commit"):
            result = send_renewal_reminders(days_before_expiry=90)
        self.assertTrue(self._ok(result), self._errors(result))

        # The expiring Active agreement is reminded, so sent_count is at least 1.
        self.assertGreaterEqual(
            self._data(result)["sent_count"],
            1,
            "An expiring Active agreement with a donor email should be reminded.",
        )

        # And a "Renewal reminder sent" audit comment is recorded on it.
        expiring_comments = frappe.get_all(
            "Comment",
            filters={
                "reference_doctype": "Periodic Donation Agreement",
                "reference_name": expiring.name,
            },
            fields=["content"],
        )
        self.assertTrue(
            any("Renewal reminder sent" in (c.content or "") for c in expiring_comments),
            "A reminder comment must be recorded on the expiring agreement.",
        )

        # The far-future agreement must never be touched (outside the window).
        far_comments = frappe.get_all(
            "Comment",
            filters={
                "reference_doctype": "Periodic Donation Agreement",
                "reference_name": far.name,
            },
            fields=["content"],
        )
        self.assertFalse(
            any("Renewal reminder sent" in (c.content or "") for c in far_comments),
            "far-future agreement must not be reminded within a 90-day window",
        )

    def test_send_renewal_reminders_skips_draft_agreements(self):
        donor = self._make_donor(anbi_consent=1)
        # Draft (not Active) agreement, even though expiring.
        draft = self.create_anbi_compliant_agreement(donor=donor.name, status="Draft")
        frappe.db.set_value("Periodic Donation Agreement", draft.name, "end_date", add_days(today(), 10))

        result = send_renewal_reminders(days_before_expiry=90)
        self.assertTrue(self._ok(result), self._errors(result))

        # A Draft agreement is filtered out by status='Active' in the SQL, so it
        # is never even iterated -- this holds independently of the add_comment bug.
        comments = frappe.get_all(
            "Comment",
            filters={
                "reference_doctype": "Periodic Donation Agreement",
                "reference_name": draft.name,
            },
            fields=["content"],
        )
        self.assertFalse(
            any("Renewal reminder sent" in (c.content or "") for c in comments),
            "Draft agreements must be skipped (status filter = 'Active')",
        )

    # ================================================================== #
    # generate_tax_receipts
    #
    # Each Active + anbi_eligible agreement gets a real confirmation receipt:
    # the per-agreement body renders receipt HTML, converts it to a PDF, and
    # attaches it as a private File to the agreement (deterministically named
    # ``ANBI_Tax_Receipt_<agreement_number>.pdf``), then records a
    # "Tax receipt generated" audit comment ONLY after the File is saved, and
    # bumps ``generated_count``. Re-running replaces the existing receipt File
    # (exactly one per agreement).
    # ================================================================== #
    def _receipt_files(self, agreement_name):
        """All File records attached to an agreement whose name looks like a receipt."""
        return frappe.get_all(
            "File",
            filters={
                "attached_to_doctype": "Periodic Donation Agreement",
                "attached_to_name": agreement_name,
                "file_name": ["like", "ANBI_Tax_Receipt_%"],
            },
            fields=["name", "file_name", "is_private"],
        )

    def test_generate_tax_receipts_attaches_pdf_file_to_agreement(self):
        # Active + ANBI eligible -> should get a real receipt File.
        donor_anbi = self._make_donor(anbi_consent=1)
        anbi = self.create_anbi_compliant_agreement(donor=donor_anbi.name, status="Active")
        self.assertEqual(anbi.anbi_eligible, 1)
        self.assertEqual(anbi.status, "Active")

        result = generate_tax_receipts(filters={})
        self.assertTrue(self._ok(result), self._errors(result))
        self.assertGreaterEqual(
            self._data(result)["generated_count"],
            1,
            "An Active ANBI-eligible agreement should get a tax receipt.",
        )

        # A private receipt File is now attached to the agreement. Frappe's
        # save_file may insert a uniqueness hash before the extension, so the
        # deterministic part is the stem prefix.
        files = self._receipt_files(anbi.name)
        self.assertEqual(len(files), 1, "exactly one receipt File must be attached")
        self.assertTrue(
            files[0].file_name.startswith(f"ANBI_Tax_Receipt_{anbi.agreement_number}"),
            f"unexpected receipt file name: {files[0].file_name}",
        )
        self.assertTrue(files[0].file_name.endswith(".pdf"))
        self.assertEqual(files[0].is_private, 1, "the receipt must be a private File")
        self.track_doc("File", files[0].name)

        # The File holds real, non-empty PDF bytes (a %PDF header).
        content = frappe.get_doc("File", files[0].name).get_content()
        if isinstance(content, str):
            content = content.encode("latin-1", errors="ignore")
        self.assertTrue(content, "receipt File must have content")
        self.assertTrue(content.startswith(b"%PDF"), "receipt File must be a real PDF")

        # And a "Tax receipt generated" audit comment is recorded on the agreement.
        comments = frappe.get_all(
            "Comment",
            filters={
                "reference_doctype": "Periodic Donation Agreement",
                "reference_name": anbi.name,
            },
            fields=["content"],
        )
        self.assertTrue(
            any("Tax receipt generated" in (c.content or "") for c in comments),
            "A tax-receipt comment must be recorded on the ANBI agreement.",
        )

    def test_generate_tax_receipts_is_idempotent_replace(self):
        """Re-running must not pile up duplicate receipt Files."""
        donor = self._make_donor(anbi_consent=1)
        anbi = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")

        first = generate_tax_receipts(filters={})
        self.assertTrue(self._ok(first), self._errors(first))
        second = generate_tax_receipts(filters={})
        self.assertTrue(self._ok(second), self._errors(second))

        files = self._receipt_files(anbi.name)
        self.assertEqual(
            len(files),
            1,
            "re-running must replace, not duplicate, the receipt File",
        )
        for f in files:
            self.track_doc("File", f.name)

    def test_generate_tax_receipts_accepts_json_string_filters(self):
        """filters may arrive as a JSON string from the HTTP layer; must parse and succeed."""
        result = generate_tax_receipts(filters=json.dumps({"status": "Active"}))
        self.assertTrue(self._ok(result), self._errors(result))
        self.assertIn("generated_count", self._data(result))

    def test_generate_tax_receipts_skips_non_anbi_pledge_but_not_anbi(self):
        # A non-ANBI 1-year pledge is not eligible ...
        donor_pledge = self._make_donor(anbi_consent=0)
        pledge = self.create_non_anbi_pledge(donor=donor_pledge.name, status="Active")
        self.assertEqual(pledge.anbi_eligible, 0)
        # ... while an Active ANBI agreement in the SAME run is.
        donor_anbi = self._make_donor(anbi_consent=1)
        anbi = self.create_anbi_compliant_agreement(donor=donor_anbi.name, status="Active")

        result = generate_tax_receipts(filters={})
        self.assertTrue(self._ok(result), self._errors(result))

        # The skip is selective: the pledge gets nothing, the ANBI agreement gets
        # a receipt (proves the anbi_eligible filter, not a global no-op).
        self.assertEqual(
            len(self._receipt_files(pledge.name)),
            0,
            "Non-ANBI pledge must not receive a tax receipt (anbi_eligible filter)",
        )
        anbi_files = self._receipt_files(anbi.name)
        self.assertEqual(len(anbi_files), 1, "the ANBI agreement in the same run must get a receipt")
        self.track_doc("File", anbi_files[0].name)

    def test_render_tax_receipt_html_contains_agreement_and_donor(self):
        """The pure renderer must embed the real agreement + donor identity."""
        donor = self._make_donor(anbi_consent=1, donor_name="Renderer Test Donor Unique")
        anbi = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")

        html = render_tax_receipt_html(anbi.name)
        self.assertIn(anbi.agreement_number, html)
        self.assertIn("Renderer Test Donor Unique", html)
        # The deductibility statement is the whole point of the receipt -- assert
        # the actual sentence, not just the substring "ANBI" (which the static
        # template title always contains regardless of data).
        self.assertIn("full tax deductibility", html)

    def test_render_tax_receipt_html_escapes_donor_controlled_input(self):
        """Donor-controlled fields are HTML-escaped in the renderer (render_template
        does NOT autoescape, and the HTML is fed to wkhtmltopdf). Frappe strips
        full tags like <script> at storage, so this asserts on a metacharacter
        that survives storage -- '&' -- proving the renderer's escaping is live."""
        donor = self._make_donor(anbi_consent=1, donor_name="Acme & Co Foundation")
        anbi = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")

        html = render_tax_receipt_html(anbi.name)
        self.assertIn("Acme &amp; Co Foundation", html, "donor name must be HTML-escaped")
        self.assertNotIn("Acme & Co Foundation", html, "a raw, unescaped ampersand must not appear")

    # ================================================================== #
    # export_agreements  /  report get_data
    #
    # The anbi_periodic_agreements report selects with ``WHERE pda.docstatus < 2``.
    # Periodic Donation Agreement is NOT submittable (docstatus always 0), so an
    # Active agreement is returned by ``get_data``. The export, which delegates to
    # that report, therefore contains a data row for each matching agreement
    # (the doctype tracks lifecycle via its ``status`` Select field, not docstatus).
    # ================================================================== #
    def test_report_get_data_returns_active_agreement_row(self):
        from verenigingen.verenigingen.report.anbi_periodic_agreements.anbi_periodic_agreements import (
            get_data,
        )

        donor = self._make_donor(anbi_consent=1, donor_name="Report GetData Donor Unique")
        agreement = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")

        rows = get_data({})
        self.assertGreaterEqual(len(rows), 1, "report must return rows for Active agreements")
        matching = [r for r in rows if r["agreement_number"] == agreement.agreement_number]
        self.assertEqual(
            len(matching),
            1,
            "the Active agreement must appear exactly once in the report data",
        )
        self.assertEqual(matching[0]["donor"], donor.name)

    def test_export_agreements_produces_csv_with_data_row(self):
        donor = self._make_donor(anbi_consent=1, donor_name="Export Test Donor Unique")
        agreement = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")

        result = export_agreements(filters={})
        self.assertTrue(self._ok(result), f"export failed: {self._errors(result)}")
        self.assertTrue(self._data(result)["file_name"].endswith(".csv"))
        self.assertTrue(self._data(result)["file_url"])

        # The export creates a real File record with the report content.
        file_doc = frappe.get_all(
            "File",
            filters={"file_url": self._data(result)["file_url"]},
            fields=["name"],
            limit=1,
        )
        self.assertTrue(file_doc, "export must create a File record")
        self.track_doc("File", file_doc[0].name)

        content = frappe.get_doc("File", file_doc[0].name).get_content()
        if isinstance(content, bytes):
            content = content.decode("utf-8")
        # Header section is always present.
        self.assertIn("ANBI Periodic Agreements Report", content)
        self.assertIn("Agreement Number", content)  # column header row

        # The Active agreement now appears as a real data row in the CSV.
        self.assertIn(
            agreement.agreement_number,
            content,
            "the Active agreement must be exported as a data row",
        )

    def test_export_agreements_accepts_json_string_filters(self):
        result = export_agreements(filters=json.dumps({}))
        self.assertTrue(self._ok(result), self._errors(result))
        self.assertIn("file_url", self._data(result))
        file_doc = frappe.get_all(
            "File", filters={"file_url": self._data(result)["file_url"]}, fields=["name"], limit=1
        )
        if file_doc:
            self.track_doc("File", file_doc[0].name)

    # ================================================================== #
    # generate_agreement_pdf  (A1 -- per-agreement "Generate PDF" button)
    #
    # Renders the agreement DOCUMENT (terms + signature blocks), converts it
    # to a PDF, attaches it as a private File (deterministically named,
    # idempotent-replace), records an audit comment ONLY after the File is
    # saved, and returns the File's url. Distinct from generate_tax_receipts
    # (the ANBI confirmation receipt).
    # ================================================================== #
    def _agreement_files(self, agreement_name):
        """All File records attached to an agreement whose name looks like the agreement PDF."""
        return frappe.get_all(
            "File",
            filters={
                "attached_to_doctype": "Periodic Donation Agreement",
                "attached_to_name": agreement_name,
                "file_name": ["like", "Periodic_Donation_Agreement_%"],
            },
            fields=["name", "file_name", "is_private"],
        )

    def test_generate_agreement_pdf_attaches_pdf_file_and_returns_url(self):
        donor = self._make_donor(anbi_consent=1)
        anbi = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")

        result = generate_agreement_pdf(agreement=anbi.name)
        self.assertTrue(self._ok(result), self._errors(result))
        self.assertIn("file_url", self._data(result))

        # Exactly one private agreement PDF File is attached (stem prefix is the
        # deterministic part; save_file may append a uniqueness hash).
        files = self._agreement_files(anbi.name)
        self.assertEqual(len(files), 1, "exactly one agreement PDF File must be attached")
        self.assertTrue(
            files[0].file_name.startswith(f"Periodic_Donation_Agreement_{anbi.agreement_number}"),
            f"unexpected agreement file name: {files[0].file_name}",
        )
        self.assertTrue(files[0].file_name.endswith(".pdf"))
        self.assertEqual(files[0].is_private, 1, "the agreement PDF must be a private File")
        self.track_doc("File", files[0].name)

        # Returned url points at the File we just attached.
        self.assertEqual(
            frappe.db.get_value("File", files[0].name, "file_url"),
            self._data(result)["file_url"],
        )

        # Real, non-empty PDF bytes.
        content = frappe.get_doc("File", files[0].name).get_content()
        if isinstance(content, str):
            content = content.encode("latin-1", errors="ignore")
        self.assertTrue(content.startswith(b"%PDF"), "agreement File must be a real PDF")

        # Audit comment recorded on the agreement.
        comments = frappe.get_all(
            "Comment",
            filters={
                "reference_doctype": "Periodic Donation Agreement",
                "reference_name": anbi.name,
            },
            fields=["content"],
        )
        self.assertTrue(
            any("Agreement PDF generated" in (c.content or "") for c in comments),
            "An agreement-PDF comment must be recorded on the agreement.",
        )

    def test_generate_agreement_pdf_is_idempotent_replace(self):
        """Re-running must replace, not duplicate, the agreement PDF File."""
        donor = self._make_donor(anbi_consent=1)
        anbi = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")

        first = generate_agreement_pdf(agreement=anbi.name)
        self.assertTrue(self._ok(first), self._errors(first))
        second = generate_agreement_pdf(agreement=anbi.name)
        self.assertTrue(self._ok(second), self._errors(second))

        files = self._agreement_files(anbi.name)
        self.assertEqual(len(files), 1, "re-running must replace, not duplicate, the agreement PDF")
        for f in files:
            self.track_doc("File", f.name)

    def test_render_agreement_html_contains_terms_and_signatures(self):
        """The pure renderer embeds the real agreement/donor identity, the amount,
        and the signature section (the whole reason this is a document, not a receipt)."""
        donor = self._make_donor(anbi_consent=1, donor_name="Agreement Renderer Donor Unique")
        anbi = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")

        html = render_agreement_html(anbi.name)
        self.assertIn(anbi.agreement_number, html)
        self.assertIn("Agreement Renderer Donor Unique", html)
        self.assertIn("Periodic Donation Agreement", html)
        self.assertIn("Signatures", html)

    def test_render_agreement_html_escapes_donor_controlled_input(self):
        """Donor-controlled fields are HTML-escaped (render_template does NOT
        autoescape and the HTML feeds wkhtmltopdf). '&' survives storage, so it
        proves the renderer's escaping is live."""
        donor = self._make_donor(anbi_consent=1, donor_name="Acme & Co Foundation")
        anbi = self.create_anbi_compliant_agreement(donor=donor.name, status="Active")

        html = render_agreement_html(anbi.name)
        self.assertIn("Acme &amp; Co Foundation", html, "donor name must be HTML-escaped")
        self.assertNotIn("Acme & Co Foundation", html, "a raw, unescaped ampersand must not appear")
