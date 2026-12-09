"""#3067: a Guest naming a dormant volunteer's email must prove they own it before anything is written.

Ruling (maintainer, 2026-12-04, option A): the application is parked, a one-time link goes to the volunteer's
STORED address, the record changes only when the link is followed, and the answer is identical whether or not
the email is known. The Guest endpoints are driven as Guest; the confirm POST is also driven through the real
WSGI app in test_volunteer_reapplication_wsgi_3067.
"""

import json
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.utils import add_days, now_datetime

from verenigingen.api.volunteer_application import submit_volunteer_application
from verenigingen.services.volunteer.volunteer_reapplication_service import purge_expired_requests
from verenigingen.tests.support.volunteer_reapplication_links import (
    confirm_as_guest,
    follow_link,
    links_mailed_to,
)
from verenigingen.tests.utils.base import VereningingenTestCase


class TestVolunteerReapplicationVerification3067(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self._uniq = frappe.generate_hash(length=8).lower()

    # -- helpers -------------------------------------------------------------------------------
    def _dormant(self, status="Inactive", email=None):
        email = email or f"dormant.{self._uniq}@example.com"
        # The factory's default member carries an @test.invalid address; the volunteer's account-creation
        # request then dies in frappe's User email validation (InvalidEmailAddressError, outside
        # frappe.in_test) and writes Error Log rows the unknown-email path never does. Give the member a
        # deliverable address so the oracle compares only what the endpoint itself does.
        member = self.create_test_member(
            first_name="Dor", last_name="Mant", email=f"m.{self._uniq}.{status.lower()}@example.com"
        )
        vol = self.create_test_volunteer(member_name=member.name)
        frappe.db.set_value("Volunteer", vol.name, {"email": email, "status": status})
        return email, frappe.get_doc("Volunteer", vol.name)

    def _payload(self, email, **overrides):
        data = {
            "first_name": "Riana",
            "last_name": "Returner",
            "email": email,
            "birth_date": "1990-05-01",
            "motivation": f"back-again-{self._uniq}",
            "time_commitment": "11-20",
        }
        data.update(overrides)
        return data

    def _guest_submit(self, payload):
        with self.as_user("Guest"):
            return submit_volunteer_application(**payload)

    def _links_mailed_to(self, address):
        return links_mailed_to(address)

    def _follow(self, link, method="POST"):
        return follow_link(link, method)

    def _confirm(self, request_name, token, method="POST"):
        return confirm_as_guest(request_name, token, method)

    def _row(self, name):
        return frappe.db.get_value(
            "Volunteer", name, ["status", "volunteer_name", "note", "commitment_level", "member"], as_dict=True
        )

    # -- the harm --------------------------------------------------------------------------------
    def test_a_guest_submission_does_not_touch_the_dormant_record_but_mails_the_stored_address(self):
        email, vol = self._dormant()
        before = self._row(vol.name)

        result = self._guest_submit(self._payload(email))

        self.assertTrue(result.get("success"), result)
        self.assertEqual(self._row(vol.name), before, "nothing may be written before the link is followed")
        self.assertEqual(len(self._links_mailed_to(email)), 1)

    def test_following_the_link_reactivates_with_the_submitted_fields_and_only_once(self):
        email, vol = self._dormant("Retired")
        self._guest_submit(self._payload(email))
        (link,) = self._links_mailed_to(email)

        first = self._follow(link)

        self.assertTrue(first.get("success"), first)
        row = self._row(vol.name)
        self.assertEqual(row.status, "New")
        self.assertEqual(row.volunteer_name, "Riana Returner")
        self.assertEqual(row.commitment_level, "Weekly")
        self.assertIn(f"back-again-{self._uniq}", row.note)
        frappe.db.set_value("Volunteer", vol.name, "status", "Inactive")
        replay = self._follow(link)
        self.assertFalse(replay.get("success"), "the link is single use")
        self.assertEqual(self._row(vol.name).status, "Inactive")

    def test_a_get_never_confirms(self):
        email, vol = self._dormant()
        self._guest_submit(self._payload(email))
        (link,) = self._links_mailed_to(email)

        self.assertFalse(self._follow(link, method="GET").get("success"))
        self.assertEqual(self._row(vol.name).status, "Inactive")

    def test_a_forged_or_unknown_link_writes_nothing_and_every_refusal_is_the_same(self):
        email, vol = self._dormant()
        self._guest_submit(self._payload(email))
        (link,) = self._links_mailed_to(email)
        query = parse_qs(urlparse(link).query)
        real_request, real_token = query["request"][0], query["token"][0]

        refusals = [
            self._confirm(real_request, "0" * 64),  # right request, wrong token
            self._confirm(real_request, ""),
            self._confirm("not-a-request", real_token),
            self._confirm(real_request + "x", real_token),
            self._confirm(None, None),
        ]

        self.assertEqual(self._row(vol.name).status, "Inactive")
        for refusal in refusals:
            self.assertFalse(refusal.get("success"))
        self.assertEqual(len({json.dumps(r, sort_keys=True) for r in refusals}), 1)

    def test_the_link_is_refused_once_the_volunteer_is_no_longer_dormant(self):
        email, vol = self._dormant()
        self._guest_submit(self._payload(email))
        (link,) = self._links_mailed_to(email)
        frappe.db.set_value("Volunteer", vol.name, "status", "Active")
        before = self._row(vol.name)

        self.assertFalse(self._follow(link).get("success"))
        self.assertEqual(self._row(vol.name), before)

    def test_the_3026_refusal_still_holds_when_the_link_is_followed(self):
        """Guest + become_member resolves the applicant's Member by email (B); the dormant volunteer
        carrying that email belongs to member A. The refusal moved to the link, it did not go away."""
        email = f"shared.{self._uniq}@example.com"
        owner = self.create_test_member(first_name="Own", last_name="Er", email=f"o.{self._uniq}@example.com")
        vol = self.create_test_volunteer(member_name=owner.name)
        frappe.db.set_value("Volunteer", vol.name, {"email": email, "status": "Inactive"})
        self.create_test_member(first_name="App", last_name="Licant", email=email)
        self._guest_submit(self._payload(email, become_member=1))
        (link,) = self._links_mailed_to(email)

        self.assertFalse(self._follow(link).get("success"))
        row = self._row(vol.name)
        self.assertEqual((row.member, row.status), (owner.name, "Inactive"))

    # -- existence oracle: known dormant email vs unknown email, every channel ----------------------
    def _observe(self, payload):
        messages_before = len(frappe.local.message_log)
        errors_before = frappe.db.count("Error Log")
        result = self._guest_submit(payload)
        return {
            "result": {key: value for key, value in result.items() if key != "timestamp"},
            "message_log": list(frappe.local.message_log[messages_before:]),
            "error_log_rows": frappe.db.count("Error Log") - errors_before,
        }

    def test_the_answer_is_identical_for_a_known_dormant_email_and_an_unknown_one(self):
        known, _vol = self._dormant()
        unknown = f"nobody.{self._uniq}@example.com"

        for status in ("Inactive", "Retired"):
            frappe.db.set_value("Volunteer", _vol.name, "status", status)
            seen_known = self._observe(self._payload(known))
            seen_unknown = self._observe(self._payload(unknown))
            for new in frappe.get_all("Volunteer", {"email": unknown}, pluck="name"):
                self.track_doc("Volunteer", new)

            self.assertEqual(seen_known["result"], seen_unknown["result"], status)
            self.assertEqual(seen_known["message_log"], seen_unknown["message_log"])
            self.assertEqual(seen_known["error_log_rows"], seen_unknown["error_log_rows"])
            frappe.db.delete("Volunteer", {"email": unknown})

    def test_the_answer_is_identical_with_become_member_and_a_bad_address(self):
        """The membership step runs for both, so its failure text cannot tell the two apart."""
        known, _vol = self._dormant()
        unknown = f"nobody2.{self._uniq}@example.com"

        seen_known = self._observe(self._payload(known, become_member=1))
        seen_unknown = self._observe(self._payload(unknown, become_member=1))
        for new in frappe.get_all("Volunteer", {"email": unknown}, pluck="name"):
            self.track_doc("Volunteer", new)

        self.assertEqual(seen_known["result"], seen_unknown["result"])
        self.assertEqual(seen_known["message_log"], seen_unknown["message_log"])

    # -- what must still work ---------------------------------------------------------------------
    def test_the_response_to_a_guest_carries_no_record_name(self):
        email = f"fresh.{self._uniq}@example.com"
        result = self._guest_submit(self._payload(email))
        for new in frappe.get_all("Volunteer", {"email": email}, pluck="name"):
            self.track_doc("Volunteer", new)

        self.assertEqual(result["data"]["volunteer_name"], None)
        self.assertEqual(result["data"]["application_id"], None)
        self.assertEqual(frappe.db.count("Volunteer", {"email": email}), 1)

    def test_active_and_pending_volunteers_keep_their_distinct_refusals(self):
        """Unchanged by this fix (an existing, separate oracle: reported, not widened)."""
        active, _a = self._dormant("Active", f"act.{self._uniq}@example.com")
        pending, _p = self._dormant("New", f"pen.{self._uniq}@example.com")

        self.assertEqual(self._guest_submit(self._payload(active))["error"]["code"], "VOLUNTEER_ALREADY_EXISTS")
        self.assertEqual(
            self._guest_submit(self._payload(pending))["error"]["code"], "APPLICATION_ALREADY_SUBMITTED"
        )
        self.assertEqual(self._links_mailed_to(active) + self._links_mailed_to(pending), [])

    def test_a_logged_in_applicant_is_not_deferred(self):
        """Ruling scope is the Guest path; a logged-in applicant's own flow (#3026 guard) is unchanged."""
        email = f"own.{self._uniq}@example.com"
        user_email = f"applicant.{self._uniq}@example.com"
        self.create_test_user(user_email, roles=["Verenigingen Member"])
        member = self.create_test_member(
            first_name="Log", last_name="Ged", email=f"l.{self._uniq}@example.com", user=user_email
        )
        vol = self.create_test_volunteer(member_name=member.name)
        frappe.db.set_value("Volunteer", vol.name, {"email": email, "status": "Inactive"})

        with self.as_user(user_email):
            result = submit_volunteer_application(**self._payload(email))

        self.assertTrue(result.get("success"), result)
        self.assertEqual(self._row(vol.name).status, "New")
        self.assertEqual(self._links_mailed_to(email), [])

    # -- lifetime and housekeeping ---------------------------------------------------------------
    def _backdate_parked_request(self, email, days):
        (name,) = frappe.get_all("Volunteer Reapplication Request", {"email": email}, pluck="name")
        frappe.db.set_value(
            "Volunteer Reapplication Request", name, "creation", add_days(now_datetime(), -days), update_modified=False
        )
        return name

    def test_a_link_older_than_seven_days_is_refused_and_writes_nothing(self):
        email, vol = self._dormant()
        self._guest_submit(self._payload(email))
        (link,) = self._links_mailed_to(email)
        self._backdate_parked_request(email, 8)

        self.assertFalse(self._follow(link).get("success"))
        self.assertEqual(self._row(vol.name).status, "Inactive")

    def test_the_link_still_works_on_day_six(self):
        email, vol = self._dormant()
        self._guest_submit(self._payload(email))
        (link,) = self._links_mailed_to(email)
        self._backdate_parked_request(email, 6)

        self.assertTrue(self._follow(link).get("success"))
        self.assertEqual(self._row(vol.name).status, "New")

    def test_the_daily_job_purges_only_expired_parked_requests(self):
        stale_email, _stale = self._dormant(email=f"stale.{self._uniq}@example.com")
        fresh_email, _fresh = self._dormant(email=f"fresh.{self._uniq}@example.com")
        self._guest_submit(self._payload(stale_email))
        self._guest_submit(self._payload(fresh_email))
        stale = self._backdate_parked_request(stale_email, 8)

        purge_expired_requests()

        self.assertFalse(frappe.db.exists("Volunteer Reapplication Request", stale))
        self.assertEqual(frappe.db.count("Volunteer Reapplication Request", {"email": fresh_email}), 1)

    def test_a_followed_link_leaves_no_parked_text_behind(self):
        """The guest's free text must not linger: the row is gone, and no Deleted Document copy exists."""
        email, _vol = self._dormant()
        self._guest_submit(self._payload(email))
        (link,) = self._links_mailed_to(email)
        (name,) = frappe.get_all("Volunteer Reapplication Request", {"email": email}, pluck="name")
        self._follow(link)

        self.assertFalse(frappe.db.exists("Volunteer Reapplication Request", name))
        self.assertFalse(
            frappe.db.exists(
                "Deleted Document", {"deleted_doctype": "Volunteer Reapplication Request", "deleted_name": name}
            )
        )

    # -- F1: the applicant's Member, never the clicker's --------------------------------------------
    def _logged_in_member_user(self):
        user_email = f"clicker.{self._uniq}@example.com"
        self.create_test_user(user_email, roles=["Verenigingen Member"])
        member = self.create_test_member(
            first_name="Clic", last_name="Ker", email=f"clicker.m.{self._uniq}@example.com", user=user_email
        )
        return user_email, member

    def test_following_the_reactivation_link_logged_in_as_another_member_attaches_nothing_of_theirs(self):
        """The applicant has NO Member under the typed email; the person who follows the link is logged
        in as a Member-owning user. Resolving the Member from the session would attach theirs."""
        email, vol = self._dormant()
        frappe.db.set_value("Volunteer", vol.name, "member", None)
        clicker, clicker_member = self._logged_in_member_user()
        self._guest_submit(self._payload(email, become_member=1))
        (link,) = links_mailed_to(email)

        self.assertTrue(follow_link(link, user=clicker).get("success"))

        self.assertIsNone(frappe.db.get_value("Volunteer", vol.name, "member"))
        self.assertNotEqual(frappe.db.get_value("Volunteer", vol.name, "member"), clicker_member.name)

    def test_following_the_reactivation_link_logged_in_adopts_the_typed_emails_member(self):
        """Control: the applicant HAS a Member under the typed email; that one is adopted, not the clicker's."""
        email, vol = self._dormant()
        frappe.db.set_value("Volunteer", vol.name, "member", None)
        applicant = self.create_test_member(first_name="App", last_name="Licant", email=email)
        clicker, _clicker_member = self._logged_in_member_user()
        self._guest_submit(self._payload(email, become_member=1))
        (link,) = links_mailed_to(email)

        self.assertTrue(follow_link(link, user=clicker).get("success"))

        self.assertEqual(frappe.db.get_value("Volunteer", vol.name, "member"), applicant.name)

    # -- ruling: a NEW volunteer is linked to a Member-by-email only after the email is proven ------
    def _new_applicant_with_member(self):
        email = f"newvol.{self._uniq}@example.com"
        member = self.create_test_member(first_name="Joris", last_name="Bakker", email=email)
        return email, member

    def _submit_new(self, email, **overrides):
        result = self._guest_submit(self._payload(email, become_member=1, **overrides))
        vols = frappe.get_all("Volunteer", {"email": email}, pluck="name")
        for name in vols:
            self.track_doc("Volunteer", name)
        return result, (vols[0] if vols else None)

    def test_a_new_volunteer_is_not_linked_to_the_member_by_email_until_the_link_is_followed(self):
        email, member = self._new_applicant_with_member()

        result, vol = self._submit_new(email)

        self.assertTrue(result.get("success"), result)
        self.assertIsNone(frappe.db.get_value("Volunteer", vol, "member"), "no link before proof")
        self.assertEqual(len(links_mailed_to(email)), 1)
        (link,) = links_mailed_to(email)
        self.assertTrue(follow_link(link).get("success"))
        self.assertEqual(frappe.db.get_value("Volunteer", vol, "member"), member.name)
        self.assertFalse(follow_link(link).get("success"), "single use")

    def test_the_member_link_is_the_typed_emails_member_even_when_a_stranger_follows_it_logged_in(self):
        email, member = self._new_applicant_with_member()
        clicker, _clicker_member = self._logged_in_member_user()
        _result, vol = self._submit_new(email)
        (link,) = links_mailed_to(email)

        self.assertTrue(follow_link(link, user=clicker).get("success"))

        self.assertEqual(frappe.db.get_value("Volunteer", vol, "member"), member.name)

    def test_the_member_link_is_refused_when_the_volunteer_was_linked_elsewhere_meanwhile(self):
        email, member = self._new_applicant_with_member()
        other = self.create_test_member(first_name="Oth", last_name="Er", email=f"o2.{self._uniq}@example.com")
        _result, vol = self._submit_new(email)
        (link,) = links_mailed_to(email)
        frappe.db.set_value("Volunteer", vol, "member", other.name)

        self.assertFalse(follow_link(link).get("success"))
        self.assertEqual(frappe.db.get_value("Volunteer", vol, "member"), other.name)

    def test_no_member_under_the_email_parks_and_mails_nothing(self):
        email = f"nomember.{self._uniq}@example.com"
        _result, vol = self._submit_new(email)
        self.assertEqual(links_mailed_to(email), [])
        self.assertIsNone(frappe.db.get_value("Volunteer", vol, "member"))

    def test_a_new_application_answers_alike_whether_or_not_a_member_has_the_email(self):
        known, _member = self._new_applicant_with_member()
        unknown = f"nomember2.{self._uniq}@example.com"
        address = {"address_line1": "Straat 1", "city": "Utrecht", "postal_code": "3511AB"}
        for extra in ({}, address):
            seen_known = self._observe(self._payload(known, become_member=1, **extra))
            seen_unknown = self._observe(self._payload(unknown, become_member=1, **extra))
            for email in (known, unknown):
                for name in frappe.get_all("Volunteer", {"email": email}, pluck="name"):
                    self.track_doc("Volunteer", name)
                    frappe.db.delete("Volunteer", {"name": name})
            self.assertEqual(seen_known["result"], seen_unknown["result"], extra)
            self.assertEqual(seen_known["message_log"], seen_unknown["message_log"])
            self.assertEqual(seen_known["error_log_rows"], seen_unknown["error_log_rows"])

    # -- confirmation messages and Dutch copy (round 3) -----------------------------------------
    def test_the_link_member_confirmation_says_it_linked_and_the_reactivation_keeps_welcome_back(self):
        email, _member = self._new_applicant_with_member()
        _result, _vol = self._submit_new(email)
        (link,) = links_mailed_to(email)
        linked = follow_link(link)["message"]

        react_email, _dormant = self._dormant("Retired")
        self._guest_submit(self._payload(react_email))
        (react_link,) = links_mailed_to(react_email)
        welcome = follow_link(react_link)["message"]

        self.assertIn("linked to your membership", linked)
        self.assertNotIn("Welcome back", linked)
        self.assertIn("Welcome back", welcome)

    def test_every_new_string_has_a_dutch_row_that_matches_its_source_exactly(self):
        email, _member = self._new_applicant_with_member()
        original_lang = frappe.local.lang
        frappe.local.lang = "nl"
        try:
            self._submit_new(email)
            (link,) = links_mailed_to(email)
            body = self._queued_body(email)
            linked = follow_link(link)["message"]
            from frappe import _

            notice = _(
                "If you have volunteered with us before, or are already a member, we may have emailed you a "
                "link to confirm your application. Nothing changes until you follow it."
            )
        finally:
            frappe.local.lang = original_lang
        self.assertIn("Koppel mijn vrijwilligersaanmelding aan mijn lidmaatschap", body)
        self.assertIn("gekoppeld aan je lidmaatschap", linked)
        self.assertIn("of ben je al lid", notice)

    def _queued_body(self, address):
        from email import message_from_string

        queues = frappe.get_all("Email Queue Recipient", {"recipient": address}, pluck="parent")
        raw = frappe.get_all("Email Queue", {"name": ["in", queues]}, pluck="message")[0]
        text = ""
        for part in message_from_string(raw).walk():
            payload = None if part.is_multipart() else part.get_payload(decode=True)
            text += payload.decode("utf-8", "replace") if payload else ""
        return text

    def test_the_apply_page_notice_covers_new_applicants_who_may_become_members(self):
        with open(frappe.get_app_path("verenigingen", "templates/pages/volunteer/apply.html")) as page:
            html = page.read()
        self.assertIn("or are already a member", html)
