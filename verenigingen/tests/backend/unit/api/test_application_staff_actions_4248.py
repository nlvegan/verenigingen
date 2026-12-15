"""Staff actions on an Unconfirmed membership application (#4248), the configurable confirmation window and
purge age (#4249) and the review page's navigation (#4247).

Probe shortcuts, stated: `creation`, `modified` and `confirmation_sent_on` are backdated with
db.set_value(update_modified=False), standing in for the passage of time. A door that "changed after submit"
is changed with the same writes the door form makes (a plan row removed, a template un-flagged). Settings
values are written with set_single_value and restored by a cleanup. Everything else goes through the real
endpoints: the guest submit and confirm, and the staff endpoints as a logged-in user.
"""

import json
import quopri
import random

import frappe
from frappe.utils import add_days, now_datetime
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.api import membership_application_review as review_api, short_application as sa
from verenigingen.services.member.application import application_record, short_application_confirm as sac
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
from verenigingen.tests.utils.application_door_fixture import ApplicationDoorMixin
from verenigingen.tests.utils.base import VereningingenUnitTestCase
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account
from verenigingen.utils.security.guest_return_tokens import generate_guest_return_token

SUBMISSION = "Membership Application Submission"
SETTINGS = "Verenigingen Settings"
WINDOW_FIELD = "application_confirmation_days"
PURGE_FIELD = "application_purge_days"
# Deliberately unlike the defaults (7 and 30): a hardcoded constant cannot pass with these.
WINDOW_DAYS = 3
PURGE_DAYS = 11


class TestApplicationStaffActions4248(ApplicationDoorMixin, VereningingenUnitTestCase):
    def setUp(self):
        super().setUp()
        ensure_outgoing_email_account(self)
        self.membership_type = self.create_test_membership_type()
        type_template = frappe.db.get_value(
            "Membership Type", self.membership_type.name, "dues_schedule_template"
        )
        self.template = self._plan_template("Monthly", mode="Flexible")
        self.assertTrue(type_template)
        self.door = self._door(plans=[{"dues_template": self.template, "is_default": 1}])
        self._previous_user = frappe.session.user
        self._previous_request = getattr(frappe.local, "request", None)
        self._previous_ip = getattr(frappe.local, "request_ip", None)

    def tearDown(self):
        frappe.local.request = self._previous_request
        frappe.local.request_ip = self._previous_ip
        frappe.set_user(self._previous_user)
        super().tearDown()

    # ---- fixtures --------------------------------------------------------------------------------

    def _staff4248_email(self):
        return f"staff4248.{frappe.generate_hash(length=8).lower()}@example.org"

    def _staff4248_submit(self, email=None):
        """Guest submit through the real endpoint; returns the Unconfirmed submission's name."""
        email = email or self._staff4248_email()
        data = {
            "first_name": "Anna",
            "last_name": "Berg",
            "email": email,
            "mobile_no": "0612345678",
            "address_line1": "Kerkstraat",
            "postal_code": "1234AB",
            "house_number": "12",
            "city": "Utrecht",
            "country": "Netherlands",
            "frequency": "Monthly",
            "amount": "7.5",
            "iban": "NL91ABNA0417164300",
            "bank_account_name": "A. Berg",
            "magazine_delivery": "Digitaal",
            "starter_guide_delivery": "Geen",
            "birth_year": "1990",
            "consent": "1",
            "website": "",
        }
        frappe.set_user("Guest")
        try:
            response = sa.submit_short_application(self.door.name, **data)
        finally:
            frappe.set_user(self._previous_user)
        self.assertTrue(response["success"], response)
        name = frappe.get_all(SUBMISSION, {"email": email}, pluck="name", order_by="creation desc")[0]
        self.track_doc(SUBMISSION, name)
        return name

    def _staff4248_user(self, role, profile=None):
        slug = role.replace(" ", "").lower()
        email = f"staff4248-{slug}-{frappe.generate_hash(length=6).lower()}@example.com"
        self.create_test_user(email, roles=[role])
        grant_matching_role_profiles(email, profile or role)  # the security tier reads role PROFILES, not bare roles
        self.assertIn(role, frappe.get_roles(email))
        return email

    def _staff4248_as(self, user, fn, *args, **kwargs):
        frappe.set_user(user)
        try:
            return fn(*args, **kwargs)
        finally:
            frappe.set_user(self._previous_user)

    def _staff4248_guest_confirm(self, name):
        token = generate_guest_return_token(sac.CONFIRM_TOKEN_PURPOSE, name)
        frappe.local.request = Request(EnvironBuilder(method="POST").get_environ())
        frappe.local.request_ip = f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}"
        frappe.set_user("Guest")
        try:
            return sa.confirm_short_application(name, token)
        finally:
            frappe.set_user(self._previous_user)

    def _staff4248_age(self, name, days, **extra):
        """Make the application `days` old (creation and modified)."""
        when = add_days(now_datetime(), -days)
        frappe.db.set_value(
            SUBMISSION, name, {"creation": when, "modified": when, **extra}, update_modified=False
        )

    def _staff4248_status(self, name):
        return frappe.db.get_value(SUBMISSION, name, "status")

    def _staff4248_mails(self, address):
        names = frappe.get_all("Email Queue Recipient", {"recipient": address}, pluck="parent")
        rows = frappe.get_all("Email Queue", {"name": ["in", names or [""]]}, ["name", "message"])
        for row in rows:
            row.message = quopri.decodestring(row.message.encode()).decode("utf-8", "replace")
        return rows

    def _staff4248_setting(self, field, value):
        previous = frappe.db.get_single_value(SETTINGS, field)
        frappe.db.set_single_value(SETTINGS, field, value)
        self.addCleanup(frappe.db.set_single_value, SETTINGS, field, previous)

    # ---- #4249: the window and the purge age are settings ----------------------------------------

    def test_settings_default_to_seven_and_thirty(self):
        self.assertEqual(frappe.get_meta(SETTINGS).get_field(WINDOW_FIELD).default, "7")
        self.assertEqual(frappe.get_meta(SETTINGS).get_field(PURGE_FIELD).default, "30")
        for field, default in ((WINDOW_FIELD, 7), (PURGE_FIELD, 30)):
            self._staff4248_setting(field, 0)  # a blank (never saved) value reads as the default
        self.assertEqual((sac.confirmation_days(), sac.purge_days()), (7, 30))

    def test_confirm_link_honours_a_shorter_window(self):
        self._staff4248_setting(WINDOW_FIELD, WINDOW_DAYS)
        inside = self._staff4248_submit()
        past = self._staff4248_submit()
        self._staff4248_age(inside, WINDOW_DAYS - 1)
        self._staff4248_age(past, WINDOW_DAYS + 1)  # inside the default 7: only the setting refuses it

        self.assertTrue(self._staff4248_guest_confirm(inside)["success"])
        self.assertFalse(self._staff4248_guest_confirm(past)["success"])
        self.assertEqual(self._staff4248_status(past), "Expired")

    def test_confirm_link_honours_a_longer_window(self):
        self._staff4248_setting(WINDOW_FIELD, PURGE_DAYS)
        name = self._staff4248_submit()
        self._staff4248_age(name, 9)  # past the default 7, inside the set 11

        self.assertTrue(self._staff4248_guest_confirm(name)["success"])

    def test_daily_job_expires_on_the_set_window_and_purges_on_the_set_age(self):
        self._staff4248_setting(WINDOW_FIELD, WINDOW_DAYS)
        self._staff4248_setting(PURGE_FIELD, PURGE_DAYS)
        lapsed = self._staff4248_submit()
        fresh = self._staff4248_submit()
        old_rejected = self._staff4248_submit()
        newer_rejected = self._staff4248_submit()
        self._staff4248_age(lapsed, WINDOW_DAYS + 1)
        self._staff4248_age(fresh, WINDOW_DAYS - 1)
        self._staff4248_age(old_rejected, PURGE_DAYS + 1, status="Rejected")  # inside the default 30
        self._staff4248_age(newer_rejected, PURGE_DAYS - 1, status="Rejected")

        result = application_record.expire_and_purge_applications()

        self.assertEqual(self._staff4248_status(lapsed), "Expired")
        self.assertEqual(self._staff4248_status(fresh), "Unconfirmed")
        self.assertFalse(frappe.db.exists(SUBMISSION, old_rejected))
        self.assertTrue(frappe.db.exists(SUBMISSION, newer_rejected))
        self.assertGreaterEqual(result["expired"], 1)
        self.assertGreaterEqual(result["deleted"], 1)

    def test_confirmation_email_states_the_enforced_window(self):
        self._staff4248_setting(WINDOW_FIELD, WINDOW_DAYS)
        email = self._staff4248_email()
        self._staff4248_submit(email)

        message = self._staff4248_mails(email)[0].message

        self.assertIn(f"{WINDOW_DAYS} dagen", message)
        self.assertNotIn("7 dagen", message)

    def test_settings_refuse_values_out_of_bounds(self):
        settings = frappe.get_doc(SETTINGS)
        for field, bad in ((WINDOW_FIELD, -1), (WINDOW_FIELD, 31), (PURGE_FIELD, -1), (PURGE_FIELD, 91)):
            with self.subTest(field=field, value=bad):
                settings.update({WINDOW_FIELD: 0, PURGE_FIELD: 0})
                settings.set(field, bad)
                with self.assertRaises(frappe.ValidationError):
                    settings.validate_application_retention_days()
        for field, good in ((WINDOW_FIELD, 1), (WINDOW_FIELD, 30), (PURGE_FIELD, 1), (PURGE_FIELD, 90), (WINDOW_FIELD, 0)):
            with self.subTest(field=field, value=good):
                settings.update({WINDOW_FIELD: 0, PURGE_FIELD: 0})
                settings.set(field, good)
                settings.validate_application_retention_days()  # no raise

    # ---- #4248: resend the confirmation link ------------------------------------------------------

    def test_resend_gives_a_full_window_from_the_resend(self):
        name = self._staff4248_submit()
        email = frappe.db.get_value(SUBMISSION, name, "email")
        self._staff4248_age(name, 10)  # older than the window, job not yet run
        staff = self._staff4248_user("Verenigingen Staff")

        result = self._staff4248_as(staff, review_api.resend_application_confirmation, name)

        self.assertTrue(result["success"], result)
        self.assertTrue(frappe.db.get_value(SUBMISSION, name, "confirmation_sent_on"))
        self.assertEqual(len(self._staff4248_mails(email)), 2)  # the original and the resend
        self.assertIn(
            application_record.build_confirm_url(name).replace("&", "&amp;"),
            self._staff4248_mails(email)[-1].message.replace("&amp;", "&").replace("&", "&amp;"),
        )
        self.assertTrue(self._staff4248_guest_confirm(name)["success"])  # not refused: creation is 10 days old
        self.assertEqual(self._staff4248_status(name), "Pending Review")

    def test_the_window_counts_from_the_resend_not_from_creation(self):
        self._staff4248_setting(WINDOW_FIELD, WINDOW_DAYS)
        resent_long_ago = self._staff4248_submit()
        resent_recently = self._staff4248_submit()
        for name, resent_days_ago in ((resent_long_ago, WINDOW_DAYS + 1), (resent_recently, WINDOW_DAYS - 1)):
            self._staff4248_age(name, 20, confirmation_sent_on=add_days(now_datetime(), -resent_days_ago))

        application_record.expire_and_purge_applications()

        self.assertEqual(self._staff4248_status(resent_long_ago), "Expired")
        self.assertEqual(self._staff4248_status(resent_recently), "Unconfirmed")
        self.assertTrue(self._staff4248_guest_confirm(resent_recently)["success"])

    def test_a_capped_resend_tells_the_staff_member_and_sends_nothing(self):
        name = self._staff4248_submit()
        email = frappe.db.get_value(SUBMISSION, name, "email")
        for _ in range(application_record.MAX_MAILS_PER_ADDRESS_PER_DAY - 1):  # the submit used the first
            application_record._within_daily_mail_cap(email)
        staff = self._staff4248_user("Verenigingen Staff")

        result = self._staff4248_as(staff, review_api.resend_application_confirmation, name)

        self.assertFalse(result["success"])
        self.assertIn("limit", result["message"].lower())
        self.assertEqual(len(self._staff4248_mails(email)), 1)  # only the original mail
        self.assertFalse(frappe.db.get_value(SUBMISSION, name, "confirmation_sent_on"))

    def test_a_resend_counts_toward_the_daily_cap(self):
        name = self._staff4248_submit()
        email = frappe.db.get_value(SUBMISSION, name, "email")
        staff = self._staff4248_user("Verenigingen Staff")
        for _ in range(application_record.MAX_MAILS_PER_ADDRESS_PER_DAY - 1):
            self.assertTrue(self._staff4248_as(staff, review_api.resend_application_confirmation, name)["success"])

        self.assertFalse(self._staff4248_as(staff, review_api.resend_application_confirmation, name)["success"])
        # the capped resend sends nothing: the original mail plus the allowed resends, no more
        self.assertEqual(len(self._staff4248_mails(email)), application_record.MAX_MAILS_PER_ADDRESS_PER_DAY)

    def test_only_an_unconfirmed_application_can_be_resent(self):
        staff = self._staff4248_user("Verenigingen Staff")
        for status in ("Pending Review", "Expired", "Rejected", "Approved"):
            with self.subTest(status=status):
                name = self._staff4248_submit()
                frappe.db.set_value(SUBMISSION, name, "status", status)  # probe shortcut: stands in for the flow
                email = frappe.db.get_value(SUBMISSION, name, "email")

                result = self._staff4248_as(staff, review_api.resend_application_confirmation, name)

                self.assertFalse(result["success"])
                self.assertEqual(len(self._staff4248_mails(email)), 1)
                self.assertFalse(frappe.db.get_value(SUBMISSION, name, "confirmation_sent_on"))

    # ---- #4248: confirm manually -------------------------------------------------------------------

    def test_manual_confirm_goes_through_the_confirmation_path_and_records_who_and_why(self):
        name = self._staff4248_submit()
        staff = self._staff4248_user("Verenigingen Staff")
        reason = "Rang me at the stand <b>&</b>"

        result = self._staff4248_as(staff, review_api.confirm_application_manually, name, reason)

        self.assertTrue(result["success"], result)
        row = frappe.db.get_value(
            SUBMISSION,
            name,
            ["status", "confirmed_on", "application_id", "applicant_name", "manually_confirmed_by", "manual_confirmation_reason"],
            as_dict=True,
        )
        self.assertEqual(row.status, "Pending Review")
        self.assertTrue(row.confirmed_on)
        self.assertTrue(row.application_id)
        self.assertEqual(row.applicant_name, "Anna Berg")
        self.assertEqual(row.manually_confirmed_by, staff)
        self.assertEqual(row.manual_confirmation_reason, reason)  # stored raw; escaped where rendered
        self.assertEqual(frappe.get_all("Member", {"email": frappe.db.get_value(SUBMISSION, name, "email")}), [])

    def test_manual_confirm_supersedes_an_older_pending_review_of_the_same_email(self):
        email = self._staff4248_email()
        older = self._staff4248_submit(email)
        self.assertTrue(self._staff4248_guest_confirm(older)["success"])
        newer = self._staff4248_submit(email)
        staff = self._staff4248_user("Verenigingen Staff")

        self._staff4248_as(staff, review_api.confirm_application_manually, newer, "by phone")

        self.assertEqual(self._staff4248_status(newer), "Pending Review")
        self.assertEqual(self._staff4248_status(older), "Superseded")
        self.assertEqual(frappe.db.get_value(SUBMISSION, older, "superseded_by"), newer)

    def test_manual_confirm_needs_a_reason(self):
        name = self._staff4248_submit()
        staff = self._staff4248_user("Verenigingen Staff")
        for reason in ("", "   ", None):
            with self.subTest(reason=reason):
                with self.assertRaises(frappe.ValidationError):
                    self._staff4248_as(staff, review_api.confirm_application_manually, name, reason)
                self.assertEqual(self._staff4248_status(name), "Unconfirmed")

    def test_manual_confirm_refuses_when_the_chosen_plan_is_gone(self):
        annual = self._plan_template("Annual", mode="Flexible")
        door = self._door(
            plans=[{"dues_template": self.template, "is_default": 1}, {"dues_template": annual, "is_default": 0}]
        )
        row = next(r.name for r in door.plans if r.dues_template == self.template)
        self.door = door
        name = self._staff4248_submit()
        self.assertEqual(json.loads(frappe.db.get_value(SUBMISSION, name, "payload"))["plan"], row)
        door = frappe.get_doc("Membership Application Door", door.name)
        door.plans = [r for r in door.plans if r.name != row]
        door.plans[0].is_default = 1
        door.save()
        staff = self._staff4248_user("Verenigingen Staff")

        result = self._staff4248_as(staff, review_api.confirm_application_manually, name, "by phone")

        self.assertFalse(result["success"])
        self.assertIn("no longer offered", result["message"])
        self.assertEqual(self._staff4248_status(name), "Expired")  # exactly what the guest path does

    def test_manual_confirm_refuses_when_the_template_is_gone(self):
        name = self._staff4248_submit()
        frappe.db.set_value("Membership Dues Schedule", self.template, "is_template", 0)
        staff = self._staff4248_user("Verenigingen Staff")

        result = self._staff4248_as(staff, review_api.confirm_application_manually, name, "by phone")

        self.assertFalse(result["success"])
        self.assertEqual(self._staff4248_status(name), "Expired")
        self.assertFalse(frappe.db.get_value(SUBMISSION, name, "manually_confirmed_by"))

    def test_manual_confirm_refuses_an_email_that_became_an_active_member(self):
        email = self._staff4248_email()
        name = self._staff4248_submit(email)
        member = self.create_test_member(email=email)
        frappe.db.set_value("Member", member.name, {"status": "Active", "application_status": "Approved"})
        staff = self._staff4248_user("Verenigingen Staff")

        result = self._staff4248_as(staff, review_api.confirm_application_manually, name, "by phone")

        self.assertFalse(result["success"])
        self.assertEqual(self._staff4248_status(name), "Expired")

    def test_manual_confirm_only_moves_an_unconfirmed_application(self):
        staff = self._staff4248_user("Verenigingen Staff")
        for status in ("Pending Review", "Expired", "Rejected", "Approved", "Superseded"):
            with self.subTest(status=status):
                name = self._staff4248_submit()
                frappe.db.set_value(SUBMISSION, name, "status", status)  # probe shortcut
                result = self._staff4248_as(staff, review_api.confirm_application_manually, name, "by phone")
                self.assertFalse(result["success"])
                self.assertEqual(self._staff4248_status(name), status)
                self.assertFalse(frappe.db.get_value(SUBMISSION, name, "manually_confirmed_by"))

    # ---- #4248: who may act ----------------------------------------------------------------------

    def test_staff_administrator_and_system_manager_may_act(self):
        # A bare System Manager role does not clear the HIGH tier here (as for reject_application); the real
        # System Manager carries the "Verenigingen System Administrator" role profile.
        for role, profile in (
            ("Verenigingen Staff", None),
            ("Verenigingen Administrator", None),
            ("System Manager", "Verenigingen System Administrator"),
        ):
            with self.subTest(role=role):
                user = self._staff4248_user(role, profile)
                resend = self._staff4248_submit()
                confirm = self._staff4248_submit()
                self.assertTrue(self._staff4248_as(user, review_api.resend_application_confirmation, resend)["success"])
                self.assertTrue(
                    self._staff4248_as(user, review_api.confirm_application_manually, confirm, "by phone")["success"]
                )

    def test_both_endpoints_are_whitelisted(self):
        for endpoint in (review_api.resend_application_confirmation, review_api.confirm_application_manually):
            self.assertIn(endpoint, frappe.whitelisted, endpoint.__name__)


class TestApplicationStaffActionsRefusal4248(EnhancedTestCase):
    """Callers who are not staff, without blanket doctype access: a chapter board member (an Admin-level
    seat, which clears chapter checks but is not a staff role), a plain member and a Guest."""

    def _unconfirmed_4248(self):
        doc = frappe.get_doc(
            {
                "doctype": SUBMISSION,
                "email": f"refuse4248.{frappe.generate_hash(length=8).lower()}@example.org",
                "source": "Short Form",
                "payload": "{}",
            }
        )
        doc.insert()
        self.track_doc(SUBMISSION, doc.name)
        return doc.name

    def _plain_member_4248(self):
        email = f"plain4248{frappe.generate_hash(length=6).lower()}0@example.com"
        self.create_test_user(email, roles=["Verenigingen Member"])
        return email

    def _call_4248(self, user, endpoint, *args):
        """(exception text, message_log) of one refused call; the log is what a client could also read."""
        frappe.local.message_log = []
        previous_user = frappe.session.user
        frappe.set_user(user)
        try:
            with self.assertRaises(frappe.PermissionError) as raised:
                endpoint(*args)
        finally:
            frappe.set_user(previous_user)
        # the exception id is random per raise, not something a client can compare
        log = [{k: v for k, v in dict(entry).items() if k != "__frappe_exc_id"} for entry in frappe.local.message_log]
        return str(raised.exception), log

    def test_board_member_member_and_guest_are_refused_alike_for_real_and_unknown_names(self):
        chapter = self.create_test_chapter()
        board = self.create_test_board_member(chapter.name).user
        staff_roles = {"Verenigingen Staff", "Verenigingen Administrator", "System Manager"}
        self.assertFalse(staff_roles & set(frappe.get_roles(board)))
        real, unknown = self._unconfirmed_4248(), "does-not-exist-4248"

        for who in (board, self._plain_member_4248(), "Guest"):
            for endpoint, extra in (
                (review_api.resend_application_confirmation, ()),
                (review_api.confirm_application_manually, ("by phone",)),
            ):
                with self.subTest(user=who, endpoint=endpoint.__name__):
                    self.assertEqual(
                        self._call_4248(who, endpoint, real, *extra),
                        self._call_4248(who, endpoint, unknown, *extra),
                    )
        self.assertEqual(frappe.db.get_value(SUBMISSION, real, "status"), "Unconfirmed")
        self.assertFalse(frappe.db.get_value(SUBMISSION, real, "manually_confirmed_by"))
        self.assertFalse(frappe.db.get_value(SUBMISSION, real, "confirmation_sent_on"))

    def test_the_role_check_itself_refuses_a_board_member(self):
        """The tier decorator may refuse first; this is the check under test, reached directly."""
        chapter = self.create_test_chapter()
        board = self.create_test_board_member(chapter.name).user
        message, _log = self._call_4248(board, review_api._require_staff_for_unconfirmed)
        self.assertIn("unconfirmed applications", message)


class TestReviewPageNavigation4247(VereningingenUnitTestCase):
    """#4247: the review page is reachable from the workspace, its sidebar and the application form."""

    def _json(self, *parts):
        import os

        import verenigingen

        path = os.path.join(os.path.dirname(verenigingen.__file__), *parts)
        with open(path) as handle:
            return json.load(handle)

    def test_the_page_exists_and_takes_an_application_in_its_url(self):
        self.assertTrue(frappe.db.exists("Page", "membership-application-review"))
        import os

        import verenigingen

        js = os.path.join(
            os.path.dirname(verenigingen.__file__),
            "verenigingen",
            "page",
            "membership_application_review",
            "membership_application_review.js",
        )
        with open(js) as handle:
            self.assertIn("params.get('application')", handle.read())

    def test_workspace_links_to_the_review_page(self):
        workspace = self._json("verenigingen", "workspace", "verenigingen", "verenigingen.json")
        links = [link for link in workspace["links"] if link.get("link_to") == "membership-application-review"]
        self.assertEqual([(link["link_type"], link["type"]) for link in links], [("Page", "Link")])
        card = next(link for link in workspace["links"] if link.get("label") == "Applications & Requests")
        start = workspace["links"].index(card)
        members = []
        for link in workspace["links"][start + 1 :]:
            if link["type"] == "Card Break":
                break
            members.append(link)
        self.assertIn(links[0], members)
        self.assertEqual(card["link_count"], len(members))

    def test_sidebar_links_to_the_review_page(self):
        sidebar = self._json("workspace_sidebar", "verenigingen.json")
        links = [link for link in sidebar["items"] if link.get("link_to") == "membership-application-review"]
        self.assertEqual([(link["link_type"], link["type"]) for link in links], [("Page", "Link")])

    def test_the_application_form_offers_the_review_page_and_escapes_server_text(self):
        import os

        import verenigingen

        js = os.path.join(
            os.path.dirname(verenigingen.__file__),
            "verenigingen",
            "doctype",
            "membership_application_submission",
            "membership_application_submission.js",
        )
        with open(js) as handle:
            source = handle.read()
        self.assertIn("membership-application-review", source)
        self.assertIn("route_options", source)
        self.assertIn("resend_application_confirmation", source)
        self.assertIn("confirm_application_manually", source)
        self.assertNotIn(".html(", source)  # no raw HTML sinks
        self.assertIn("escape_html", source)  # every server message passes through it
