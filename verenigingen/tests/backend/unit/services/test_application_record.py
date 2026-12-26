"""#1765 / #1740: submitting or confirming a membership application touches no Member.

Both forms stage an application as a Membership Application Submission. Everything is driven
through the real endpoints as Guest; the confirm step runs as a POST like the emailed link does.
"""

import json
import random
import re
from unittest.mock import patch

import frappe
from frappe.utils import today
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.api import short_application as sa
from verenigingen.api.membership_application import (
    check_application_eligibility_endpoint,
    submit_application,
    validate_email,
)
from verenigingen.services.member.application.short_application_confirm import CONFIRM_TOKEN_PURPOSE
from verenigingen.tests.support.termination_request import execute_real_termination
from verenigingen.tests.utils.application_door_fixture import ApplicationDoorMixin
from verenigingen.tests.utils.base import VereningingenUnitTestCase
from verenigingen.utils.security.guest_return_tokens import generate_guest_return_token

IBAN = "NL91ABNA0417164300"
OTHER_IBAN = "NL02ABNA0123456789"
SUBMISSION = "Membership Application Submission"


class ApplicationRecordCase(ApplicationDoorMixin, VereningingenUnitTestCase):
    def setUp(self):
        super().setUp()
        self.membership_type = self.create_test_membership_type()
        template = frappe.db.get_value(
            "Membership Dues Schedule",
            {"is_template": 1, "membership_type": self.membership_type.name},
            "name",
        )
        frappe.db.set_value(
            "Membership Dues Schedule", template, {"minimum_amount": 2.5, "billing_frequency": "Monthly"}
        )
        self.door = self._door(monthly_dues_template=template)
        self.email = self._unused_email()
        self._previous_user = frappe.session.user
        self._previous_request = getattr(frappe.local, "request", None)
        self._previous_ip = getattr(frappe.local, "request_ip", None)

    def tearDown(self):
        frappe.local.request = self._previous_request
        frappe.local.request_ip = self._previous_ip
        frappe.set_user(self._previous_user)
        super().tearDown()

    def _unused_email(self):
        return f"rec.{frappe.generate_hash(length=8).lower()}@example.org"

    # -- helpers ---------------------------------------------------------------------------------

    def _short_data(self, **overrides):
        data = {
            "first_name": "Anna",
            "tussenvoegsel": "van",
            "last_name": "Berg",
            "email": self.email,
            "address_line1": "Kerkstraat",
            "postal_code": "1234AB",
            "house_number": "12",
            "city": "Utrecht",
            "country": "Netherlands",
            "frequency": "Monthly",
            "amount": "7.50",
            "magazine_delivery": "Geen",  # a Regular form must answer both (#1968)
            "starter_guide_delivery": "Geen",
            "iban": IBAN,
            "bank_account_name": "A. Berg",
            "consent": "1",
            "leave_this_empty": "",
        }
        data.update(overrides)
        return data

    def _full_data(self, **overrides):
        data = {
            "first_name": "Guest",
            "last_name": "Applicant",
            "email": self.email,
            "birth_date": "1990-01-01",
            "address_line1": "123 Test Street",
            "city": "Amsterdam",
            "postal_code": "1234AB",
            "country": "Netherlands",
            "selected_membership_type": self.membership_type.name,
            "custom_contribution_fee": 15,  # the door made the plan Flexible, so an amount is required (#4961)
        }
        data.update(overrides)
        return data

    def _as_guest(self, fn, *args, **kwargs):
        """Call as Guest; return (response, new message_log entries, new Error Log rows)."""
        logs = frappe.db.count("Error Log")
        frappe.local.message_log = []
        frappe.set_user("Guest")
        try:
            response = fn(*args, **kwargs)
        finally:
            frappe.set_user(self._previous_user)
        if isinstance(response, dict):
            response = {key: value for key, value in response.items() if key != "timestamp"}  # a clock reading
        return response, list(frappe.local.message_log), frappe.db.count("Error Log") - logs

    def _submit_short(self, **overrides):
        response, _log, _errors = self._as_guest(
            sa.submit_short_application, self.door.name, **self._short_data(**overrides)
        )
        self.assertTrue(response["success"], response)
        return self._latest_submission(overrides.get("email", self.email))

    def _submit_full(self, **overrides):
        response, log, errors = self._as_guest(submit_application, **self._full_data(**overrides))
        self.assertTrue(response["success"], response)
        return response, log, errors

    def _latest_submission(self, email):
        names = frappe.get_all(SUBMISSION, {"email": email.strip().lower()}, pluck="name", order_by="creation desc, name desc")
        self.assertTrue(names, f"no submission for {email}")
        for name in names:
            self.track_doc(SUBMISSION, name)
        return names[0]

    def _confirm_link(self, name):
        response, log, _errors = self._confirm_link_with_errors(name)
        return response, log

    def _confirm_link_with_errors(self, name):
        """As _confirm_link, plus the Error Log delta (an operator-side channel)."""
        token = generate_guest_return_token(CONFIRM_TOKEN_PURPOSE, name)
        frappe.local.request = Request(EnvironBuilder(method="POST").get_environ())
        frappe.local.request_ip = f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}"
        return self._as_guest(sa.confirm_short_application, name, token)

    def _footprint(self, email):
        """Everything a Member would leave behind for this email."""
        member = frappe.db.get_value("Member", {"email": email})
        return {
            "members": frappe.db.count("Member", {"email": email}),
            "addresses": frappe.db.count("Address", {"email_id": email}),
            "chapter_members": frappe.db.count("Chapter Member", {"member": member}) if member else 0,
            "volunteers": frappe.db.count("Volunteer", {"email": email}),
            "customers": frappe.db.count("Customer", {"email_id": email}),
        }

    def _voluntarily_quit_member(self, **fields):
        """A voluntarily-Quit member through the real termination service (not a hand-set status)."""
        member = self.create_test_member(email=self.email, iban=IBAN, **fields)
        request = execute_real_termination(self, member.name, today())
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Quit")
        self.assertEqual((request.status, request.termination_type), ("Executed", "Voluntary"))
        return member


class TestApplicationRecord(ApplicationRecordCase):
    def test_full_form_submit_creates_no_member(self):
        customers = frappe.db.count("Customer")
        addresses = frappe.db.count("Address")
        response, _log, _errors = self._submit_full()

        self.assertEqual(response["data"], {"status": "confirmation_sent"}, response)
        self.assertEqual(
            self._footprint(self.email),
            {"members": 0, "addresses": 0, "chapter_members": 0, "volunteers": 0, "customers": 0},
        )
        self.assertEqual(frappe.db.count("Customer"), customers)
        self.assertEqual(frappe.db.count("Address"), addresses)
        rows = frappe.get_all(SUBMISSION, {"email": self.email}, ["name", "status", "source"])
        self.assertEqual([(r.status, r.source) for r in rows], [("Unconfirmed", "Full Form")])
        self.track_doc(SUBMISSION, rows[0].name)

    def test_full_form_response_identical_for_existing_member(self):
        """Compared on every channel a Guest or an operator could read; Active is an existing member."""
        unknown, unknown_log, unknown_errors = self._submit_full()
        self._latest_submission(self.email)
        known_email = self._unused_email()
        member = self.create_test_member(email=known_email)
        frappe.db.set_value("Member", member.name, {"status": "Active", "application_status": "Approved"})
        submissions = frappe.db.count(SUBMISSION)

        known, known_log, known_errors = self._submit_full(email=known_email)

        self.assertEqual(known, unknown)
        self.assertEqual(known_log, unknown_log)
        self.assertEqual(known_errors, unknown_errors)
        self.assertEqual(frappe.db.count(SUBMISSION), submissions, "no row staged for a member")

    def _writes_of_a_full_submit(self, email):
        """(response, message_log, Error Log delta, Email Queue delta, {(verb, table): n}) of one guest submit.

        Counts every write statement the real endpoint issues, so extra or different guest-visible work
        on either path shows up. Query counts and timing are the oracle #1961 asked about.
        """
        writes = {}
        original_sql = frappe.db.sql

        def spy(query, *args, **kwargs):
            match = re.match(r"\s*(insert\s+into|update|delete\s+from)\s+`?(tab[^`\s(]+(?: [^`\s(]+)*)`?", str(query), re.I)
            if match:
                key = (match.group(1).split()[0].lower(), match.group(2))
                writes[key] = writes.get(key, 0) + 1
            return original_sql(query, *args, **kwargs)

        queued = frappe.db.count("Email Queue")
        with patch.object(frappe.db, "sql", spy):
            response, log, errors = self._as_guest(submit_application, **self._full_data(email=email))
        self.assertTrue(response["success"], response)
        return response, log, errors, frappe.db.count("Email Queue") - queued, writes

    def test_existing_member_and_new_email_differ_by_exactly_the_staged_row(self):
        """#1961 (ruling: accept and pin): the one write a member's email skips is the staged row.

        Pins the WRITES and the guest-visible channels (response, message_log, Error Log,
        Email Queue). Read-only queries and wall-clock timing are NOT pinned: the timing
        evidence is the maintainer's measurement on the issue, not this test.
        """
        email = self._unused_email()
        member = self.create_test_member(email=email)
        frappe.db.set_value("Member", member.name, {"status": "Active", "application_status": "Approved"})
        warm_email, new_email = self._unused_email(), self._unused_email()
        self._writes_of_a_full_submit(warm_email)  # warm caches so the counts compare steady state
        unknown = self._writes_of_a_full_submit(new_email)
        known = self._writes_of_a_full_submit(email)
        self._latest_submission(warm_email)  # tracks the staged rows for teardown
        self._latest_submission(new_email)

        self.assertEqual(known[:4], unknown[:4], "response, message_log, Error Log delta, Email Queue delta")
        self.assertEqual(known[3], 1, "a mail is queued for the member too")
        staged = ("insert", f"tab{SUBMISSION}")
        self.assertEqual(unknown[4].get(staged), 1, unknown[4])
        self.assertNotIn(staged, known[4])
        self.assertEqual({k: v for k, v in unknown[4].items() if k != staged}, known[4])

    def test_full_form_involuntary_and_unclear_terminations_get_the_same_response(self):
        unknown, unknown_log, unknown_errors = self._submit_full()
        self._latest_submission(self.email)
        self.assertEqual(unknown_errors, 0)
        for label, status in (("Quit without a request", "Quit"), ("unknown status", "Suspended")):
            with self.subTest(label):
                email = self._unused_email()
                member = self.create_test_member(email=email)
                frappe.db.set_value("Member", member.name, {"status": status, "application_status": "Approved"})
                known, known_log, known_errors = self._submit_full(email=email)
                self.assertEqual((known, known_log), (unknown, unknown_log))
                self.assertEqual(known_errors, unknown_errors, "an Error Log row is an operator-side oracle")

    def test_email_lookups_do_not_reveal_an_existing_member(self):
        """The eligibility and email-validity endpoints answered 'a member with this email exists'."""
        known_email = self._unused_email()
        self.create_test_member(email=known_email)
        for fn, arg in (
            (validate_email, lambda e: {"email": e}),
            (
                check_application_eligibility_endpoint,
                lambda e: {"data": json.dumps(self._full_data(email=e))},
            ),
        ):
            with self.subTest(fn.__name__):
                unknown = self._as_guest(fn, **arg(self._unused_email()))
                known = self._as_guest(fn, **arg(known_email))
                self.assertEqual(known, unknown)

    def test_an_unknown_membership_type_is_refused_before_anything_is_staged(self):
        """Creating the Member used to fail on it; staging alone would accept any string."""
        for chosen in ("No such type " + frappe.generate_hash(length=6), {"name": "x"}):
            with self.subTest(repr(chosen)[:20]):
                response, _log, _errors = self._as_guest(
                    submit_application, **self._full_data(selected_membership_type=chosen)
                )
                self.assertFalse(response["success"], response)
                self.assertEqual(frappe.db.count(SUBMISSION, {"email": self.email}), 0)

    def test_confirm_creates_no_member(self):
        chapter = self.create_test_chapter(postal_codes="7701-7799", published=1)
        name = self._submit_short(postal_code="7745AB")

        response, log = self._confirm_link(name)

        self.assertTrue(response["success"], response)
        self.assertEqual(log, [])
        row = frappe.db.get_value(
            SUBMISSION, name, ["status", "chapter", "applicant_name", "membership_type", "application_id"], as_dict=True
        )
        self.assertEqual(row.status, "Pending Review")
        self.assertEqual(row.chapter, chapter.name)
        self.assertEqual(row.applicant_name, "Anna van Berg")
        self.assertEqual(row.membership_type, self.membership_type.name)
        self.assertTrue(row.application_id)
        self.assertEqual(
            self._footprint(self.email),
            {"members": 0, "addresses": 0, "chapter_members": 0, "volunteers": 0, "customers": 0},
        )
        self.assertEqual(frappe.db.count("Chapter Member", {"parent": chapter.name, "status": "Pending"}), 0)

    def test_full_form_confirm_creates_no_member_and_resolves_the_chapter(self):
        chapter = self.create_test_chapter(published=1)
        self._submit_full(selected_chapter=chapter.name)
        name = self._latest_submission(self.email)

        response, _log = self._confirm_link(name)

        self.assertTrue(response["success"], response)
        row = frappe.db.get_value(
            SUBMISSION, name, ["status", "chapter", "applicant_name", "membership_type"], as_dict=True
        )
        self.assertEqual(
            (row.status, row.chapter, row.applicant_name, row.membership_type),
            ("Pending Review", chapter.name, "Guest Applicant", self.membership_type.name),
        )
        self.assertEqual(self._footprint(self.email)["members"], 0)
        self.assertEqual(self._footprint(self.email)["chapter_members"], 0)

    def test_an_unselectable_chapter_is_dropped_at_confirm_for_both_forms(self):
        """#1731's published+Active check, which the short path never applied."""
        for label, status, published in (("unpublished", "Active", 0), ("inactive", "Inactive", 1)):
            chapter = self.create_test_chapter(published=published, status=status)
            with self.subTest(label + " full"):
                email = self._unused_email()
                self._submit_full(email=email, selected_chapter=chapter.name)
                name = self._latest_submission(email)
                self.assertTrue(self._confirm_link(name)[0]["success"])
                self.assertEqual(frappe.db.get_value(SUBMISSION, name, "chapter"), None)

    def test_a_short_form_postal_match_on_an_inactive_chapter_is_dropped(self):
        self.create_test_chapter(postal_codes="7801-7899", published=1, status="Inactive")
        name = self._submit_short(postal_code="7845AB", city="Nergenshuizen")
        self.assertTrue(self._confirm_link(name)[0]["success"])
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "chapter"), None)

    def test_reapplication_confirm_leaves_member_untouched(self):
        member = self._voluntarily_quit_member()
        before = frappe.db.get_value(
            "Member", member.name, ["iban", "last_name", "first_name", "status", "modified"], as_dict=True
        )
        self.assertEqual(before.iban.replace(" ", ""), IBAN, "control: the member carries its own IBAN")
        name = self._submit_short(iban=OTHER_IBAN, last_name="Anders", first_name="Nieuwe")

        response, _log = self._confirm_link(name)

        self.assertTrue(response["success"], response)
        after = frappe.db.get_value(
            "Member", member.name, ["iban", "last_name", "first_name", "status", "modified"], as_dict=True
        )
        self.assertEqual(after, before)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")
        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 1)

    def test_reapplication_via_the_full_form_leaves_member_untouched(self):
        member = self._voluntarily_quit_member()
        before = frappe.db.get_value(
            "Member", member.name, ["iban", "last_name", "status", "modified"], as_dict=True
        )
        self._submit_full(last_name="Anders", iban=OTHER_IBAN, bank_account_name="Nieuwe Rekening")
        name = self._latest_submission(self.email)
        self.assertTrue(self._confirm_link(name)[0]["success"])
        after = frappe.db.get_value(
            "Member", member.name, ["iban", "last_name", "status", "modified"], as_dict=True
        )
        self.assertEqual(after, before)

    def test_second_confirm_supersedes_first(self):
        first = self._submit_short()
        second = self._submit_short()
        self.assertNotEqual(first, second)
        self.assertTrue(self._confirm_link(first)[0]["success"])
        self.assertEqual(frappe.db.get_value(SUBMISSION, first, "status"), "Pending Review")

        self.assertTrue(self._confirm_link(second)[0]["success"])

        self.assertEqual(
            frappe.db.get_value(SUBMISSION, first, ["status", "superseded_by"], as_dict=True),
            {"status": "Superseded", "superseded_by": second},
        )
        self.assertEqual(frappe.db.get_value(SUBMISSION, second, "status"), "Pending Review")

    def test_supersede_touches_only_pending_rows_of_the_same_email(self):
        from verenigingen.services.member.application import application_record as ar

        other_email = self._unused_email()
        other = self._submit_short(email=other_email)
        self.assertTrue(self._confirm_link(other)[0]["success"])
        unconfirmed = self._submit_short()
        newer = self._submit_short()

        self.assertEqual(ar.supersede_older(self.email, keep=newer), 0, "an Unconfirmed row is not superseded")
        self.assertEqual(frappe.db.get_value(SUBMISSION, other, "status"), "Pending Review")
        self.assertEqual(frappe.db.get_value(SUBMISSION, unconfirmed, "status"), "Unconfirmed")

    def test_a_member_who_became_active_meanwhile_gets_the_refusal(self):
        name = self._submit_short()
        member = self.create_test_member(email=self.email)
        frappe.db.set_value("Member", member.name, {"status": "Active", "application_status": "Approved"})
        reference = self._confirm_link("does-not-exist")

        self.assertEqual(self._confirm_link(name), reference)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Expired")

    def _disable_type(self):
        """Untick the type's is_active the way an admin does (a real save, so hooks run)."""
        type_doc = frappe.get_doc("Membership Type", self.membership_type.name)
        type_doc.is_active = 0
        type_doc.save()
        self.assertEqual(frappe.db.get_value("Membership Type", type_doc.name, "is_active"), 0)

    def _confirm_after_disabling_the_type(self, name):
        self._disable_type()
        return self._confirm_link_with_errors(name)

    def _assert_refused_like_a_vanished_one(self, name, response, log, errors):
        """#2070: a type disabled after submit gets the same answer as an unknown link (R15), and the
        application is Expired rather than a Pending Review that approval would refuse."""
        reference = self._confirm_link_with_errors("does-not-exist")
        self.assertEqual((response, log, errors), reference)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Expired")
        self.assertEqual(self._footprint(self.email)["members"], 0)

    def test_full_form_confirm_refuses_a_type_disabled_after_submit(self):
        self._submit_full()
        name = self._latest_submission(self.email)

        response, log, errors = self._confirm_after_disabling_the_type(name)

        self._assert_refused_like_a_vanished_one(name, response, log, errors)

    def test_short_form_confirm_refuses_a_type_disabled_after_submit(self):
        name = self._submit_short()

        response, log, errors = self._confirm_after_disabling_the_type(name)

        self._assert_refused_like_a_vanished_one(name, response, log, errors)

    def _submit_housemate(self, email=None):
        """Stage a Housemate application (no template, no amount) and return its name."""
        email = email or self.email
        door = self._door(form_shape="Housemate", monthly_dues_template=None)
        housemate = self._short_data(
            email=email, amount="", iban="", bank_account_name="", housemate_of_name="Pat Payer", housemate_confirmed="1"
        )
        response, _log, _errors = self._as_guest(sa.submit_short_application, door.name, **housemate)
        self.assertTrue(response["success"], response)
        return self._latest_submission(email)

    def test_housemate_confirm_refuses_a_type_disabled_after_submit(self):
        """The Housemate door carries no template, so only the type's own state can refuse it."""
        name = self._submit_housemate()

        response, log, errors = self._confirm_after_disabling_the_type(name)

        self._assert_refused_like_a_vanished_one(name, response, log, errors)

    def test_a_door_whose_type_is_already_disabled_never_reaches_pending_review(self):
        """#2070 "not established" item, measured: the /word-lid door is configured with a type that is
        disabled BEFORE the applicant submits. Submit may stage it; confirm must not promote it."""
        self._disable_type()
        response, _log, _errors = self._as_guest(sa.submit_short_application, self.door.name, **self._short_data())
        self.assertTrue(response["success"], "measured: submit stages it; the refusal is at confirm")
        name = self._latest_submission(self.email)

        response, log, errors = self._confirm_link_with_errors(name)

        self._assert_refused_like_a_vanished_one(name, response, log, errors)
        self.assertEqual(frappe.db.count(SUBMISSION, {"email": self.email, "status": "Pending Review"}), 0)

    def test_confirm_still_accepts_an_active_type_for_every_form(self):
        """Control for the three refusals above: each is a real, confirmable row while the type is active."""
        self._submit_full()
        full = self._latest_submission(self.email)
        short = self._submit_short(email=self._unused_email())
        housemate = self._submit_housemate(email=self._unused_email())
        for label, name in (("full", full), ("short", short), ("housemate", housemate)):
            with self.subTest(label):
                self.assertTrue(self._confirm_link(name)[0]["success"])
                self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")

    def test_a_stored_payload_keeps_the_shape_the_form_produced(self):
        short = self._submit_short()
        self._submit_full(email=(full_email := self._unused_email()))
        full = self._latest_submission(full_email)
        short_row = frappe.db.get_value(SUBMISSION, short, ["source", "payload"], as_dict=True)
        full_row = frappe.db.get_value(SUBMISSION, full, ["source", "payload"], as_dict=True)
        self.assertEqual(short_row.source, "Short Form")
        self.assertIn("membership_type", json.loads(short_row.payload))
        self.assertEqual(full_row.source, "Full Form")
        self.assertEqual(json.loads(full_row.payload)["selected_membership_type"], self.membership_type.name)

    def _clock_that_makes_the_generator_pick(self, millis_mod):
        """Patch ONLY the clock the generator's first attempt reads, so the id it produces first is known.
        Everything else (the uniqueness check, the retries) is the real code."""
        from unittest.mock import MagicMock

        fake = MagicMock()
        fake.datetime.now.return_value.timestamp.return_value = millis_mod / 1000
        return patch("verenigingen.services.member.core.member_id_service.datetime", fake)

    def test_an_application_id_held_by_another_submission_is_not_reissued(self):
        """application_id is unique on the submission; the generator only looked at Members."""
        from verenigingen.services.member.core.member_id_service import generate_application_id

        with self._clock_that_makes_the_generator_pick(4321):
            first_choice = generate_application_id()
            held = self._submit_short()
            frappe.db.set_value(SUBMISSION, held, "application_id", first_choice)

            second_choice = generate_application_id()
            name = self._submit_short()
            response, _log = self._confirm_link(name)

        self.assertTrue(first_choice.endswith("-4321"), "control: the patched clock drives the first attempt")
        self.assertNotEqual(second_choice, first_choice)
        self.assertTrue(response["success"], response)
        confirmed = frappe.db.get_value(SUBMISSION, name, "application_id")
        self.assertTrue(confirmed)
        self.assertNotEqual(confirmed, first_choice)

    def test_a_pending_row_staff_approved_meanwhile_is_skipped_not_raised(self):
        """Staff approve the older row after the candidates were read and before it is superseded.

        Probe shortcut, declared: the approval is injected from a hook on the candidate read
        (`frappe.get_all` on the submissions), because a true second connection is not driven here. The
        approval itself is the real transition (`set_status` from Pending Review). The code that reads its
        candidates with a locking query never calls that hook, and then the assertions still hold."""
        older = self._submit_short()
        self.assertTrue(self._confirm_link(older)[0]["success"])
        newer = self._submit_short()
        real_get_all = frappe.get_all

        def get_all_then_staff_approve(doctype, *args, **kwargs):
            rows = real_get_all(doctype, *args, **kwargs)
            if doctype == SUBMISSION and "Pending Review" in json.dumps(args, default=str):
                frappe.get_doc(SUBMISSION, older, for_update=True).set_status("Approved")
            return rows

        with patch.object(frappe, "get_all", side_effect=get_all_then_staff_approve):
            response, _log = self._confirm_link(newer)

        self.assertTrue(response["success"], response)
        self.assertEqual(frappe.db.get_value(SUBMISSION, newer, "status"), "Pending Review")
        self.assertIn(frappe.db.get_value(SUBMISSION, older, "status"), ("Approved", "Superseded"))

    def test_an_approved_older_row_is_left_alone(self):
        older = self._submit_short()
        self.assertTrue(self._confirm_link(older)[0]["success"])
        frappe.get_doc(SUBMISSION, older, for_update=True).set_status("Approved")
        newer = self._submit_short()

        self.assertTrue(self._confirm_link(newer)[0]["success"])

        self.assertEqual(
            frappe.db.get_value(SUBMISSION, older, ["status", "superseded_by"], as_dict=True),
            {"status": "Approved", "superseded_by": None},
        )
