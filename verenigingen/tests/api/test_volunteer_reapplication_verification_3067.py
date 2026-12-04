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
        vol = self.create_test_volunteer()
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
