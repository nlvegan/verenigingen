"""Three volunteer/donor reads answer only what the caller may already read.

1. ``Movement.suggest_potential_members`` suggests only volunteers the Volunteer list would show the caller.
2. ``search_volunteers_by_skill`` finds only volunteers the Volunteer list would show the caller.
3. ``PeriodicDonationAgreement.get_anbi_validation_status`` answers for the donor of the STORED agreement,
   and only to a caller who may read that donor; an unknown and a forbidden donor are refused identically.

Every call is a real ``frappe.handler.execute_cmd`` dispatch with test mode off. Personas are built with the
app's own provisioning (test factory, board seats, a Team with a leader role). Probe shortcut: ``Member.user``
is linked with a direct write (the link an account-creation request would write).
"""

import json
import re
from unittest.mock import patch

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.singleton_backup import SingletonSnapshotMixin

_NO_DEV_MODE_RS = object()
PKG = "verenigingen"
SKILL_CMD = f"{PKG}.verenigingen.doctype.volunteer.volunteer.search_volunteers_by_skill"
DOC_METHOD = "frappe.handler.run_doc_method"


class TestDirectoryReadScopes(SingletonSnapshotMixin, EnhancedTestCase):
    protected_singletons = ["Verenigingen Settings"]

    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self.suffix_rs = frappe.generate_hash(length=6)
        self.chapter_rs = self.create_test_chapter()

    # ------------------------------------------------------------------ dispatch

    def _dispatch_rs(self, user, cmd, args):
        """Real dispatch. Returns (kind, text, message_log, error log delta, http status, response message)."""
        env = EnvironBuilder(path=f"/api/method/{cmd}", data=args, method="POST").get_environ()
        original, in_test = frappe.session.user, frappe.flags.in_test
        dev_mode = frappe.conf.get("developer_mode", _NO_DEV_MODE_RS)
        frappe.conf["developer_mode"] = 0
        frappe.set_user(user)
        frappe.flags.in_test = False  # Mock justified: Infrastructure - real dispatch outside test mode
        frappe.local.request = Request(env)  # Mock justified: Infrastructure - request context
        frappe.local.form_dict = frappe._dict(args)  # Mock justified: Infrastructure - request-local form data
        frappe.local.response = frappe._dict(docs=[])  # Mock justified: Infrastructure - request-local response
        frappe.local.message_log = []  # Mock justified: Infrastructure - so the delta is this call's
        errors_before = frappe.db.count("Error Log")
        try:
            try:
                returned = frappe.handler.execute_cmd(cmd)
                kind, text = "ok", ""
            except Exception as exc:
                returned, kind, text = None, type(exc).__name__, str(exc)
            message = frappe.local.response.get("message", returned)
            return (
                kind,
                text,
                [re.sub(r"'__frappe_exc_id': '[0-9a-f]+'", "", str(m)) for m in frappe.local.message_log],
                frappe.db.count("Error Log") - errors_before,
                frappe.local.response.get("http_status_code"),
                message,
            )
        finally:
            frappe.flags.in_test = in_test  # Mock justified: Infrastructure - restore test-mode flag
            frappe.set_user(original)
            if dev_mode is _NO_DEV_MODE_RS:
                frappe.conf.pop("developer_mode", None)
            else:
                frappe.conf["developer_mode"] = dev_mode

    def _shown_rs(self, user):
        """The Volunteer names the list shows ``user``."""
        original = frappe.session.user
        frappe.set_user(user)
        try:
            return set(frappe.get_list("Volunteer", pluck="name", limit_page_length=0))
        finally:
            frappe.set_user(original)

    # ------------------------------------------------------------------ personas

    def _person_rs(self, label, user=True):
        email = f"{label}-rs-{self.suffix_rs}@example.org"
        member = self.create_test_member(first_name=label, last_name="Rs", email=email, status="Active")
        volunteer = self.create_test_volunteer(member=member.name)
        frappe.db.set_value("Volunteer", volunteer.name, "status", "Active")
        account = None
        if user:
            account = self._volunteer_user_rs(email)
            member.db_set("user", account, update_modified=False)
        return frappe._dict(user=account, member=member.name, volunteer=volunteer.name)

    def _volunteer_user_rs(self, email):
        """A user with the Volunteer role profile (the tier the skill search and the Movement form need)."""
        user = self.create_test_user(email, roles=["Verenigingen Member"])
        user.append("role_profiles", {"role_profile": "Verenigingen Volunteer"})
        user.save()
        return user.name

    def _add_skill_rs(self, volunteer, skill, level="4 - Advanced", category="Technical"):
        doc = frappe.get_doc("Volunteer", volunteer)
        doc.append(
            "skills_and_qualifications",
            {"skill_category": category, "volunteer_skill": skill, "proficiency_level": level},
        )
        doc.save()

    def _staffer_rs(self):
        from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile
        from verenigingen.setup import create_default_team_roles

        person = self._person_rs("staffer")
        create_default_team_roles()
        team = self._team_rs("Staff", [(person.volunteer, "Team Member")], default_role_profile="Verenigingen Staff")
        sync_user_role_profile(person.user)
        self.assertIn("Verenigingen Staff", frappe.get_roles(person.user), "fixture: staff via the Team")
        return person, team

    def _team_rs(self, label, members, **extra):
        team = frappe.get_doc(
            {
                "doctype": "Team",
                "team_name": f"Rs {label} {self.suffix_rs}",
                "status": "Active",
                "team_type": "Project Team",
                "start_date": frappe.utils.today(),
                **extra,
            }
        )
        team.insert()
        self.track_doc("Team", team.name)
        for volunteer, role in members:
            team.append(
                "team_members",
                {"volunteer": volunteer, "team_role": role, "from_date": frappe.utils.today(), "status": "Active"},
            )
        team.save()
        return team

    def _scenario_rs(self):
        """Volunteers: own (a member-only user), mate (in the board seat's chapter), lead + led (a team),
        other (nobody's), plus the board seat and a staffer."""
        from verenigingen.setup import create_default_team_roles

        create_default_team_roles()
        s = frappe._dict()
        s.own = self._person_rs("own")
        s.mate = self._person_rs("mate", user=False)
        s.other = self._person_rs("other", user=False)
        s.lead = self._person_rs("lead")
        s.led = self._person_rs("led", user=False)
        self.add_member_to_test_chapter(s.mate.member, self.chapter_rs.name)
        self._team_rs("Lead", [(s.lead.volunteer, "Team Leader"), (s.led.volunteer, "Team Member")])
        s.seat = self.create_test_board_member(self.chapter_rs.name, permissions_level="Admin").user
        s.staff, _team = self._staffer_rs()
        s.nobody = self._volunteer_user_rs(f"nobody-rs-{self.suffix_rs}@example.org")
        return s

    # ------------------------------------------------------------------ skill search

    def _skill_names_rs(self, user, **extra):
        result = self._dispatch_rs(user, SKILL_CMD, {"skill_name": f"Rsskill{self.suffix_rs}", **extra})
        self.assertEqual(result[0], "ok", f"{user}: {result}")
        return {row["name"] for row in result[5]}

    def test_skill_search_shows_only_volunteers_the_list_shows_the_caller(self):
        s = self._scenario_rs()
        everyone = [s.own, s.mate, s.other, s.lead, s.led]
        for person in everyone:
            self._add_skill_rs(person.volunteer, f"Rsskill{self.suffix_rs}")
        all_names = {p.volunteer for p in everyone}

        for label, user in (("member", s.own.user), ("seat", s.seat), ("lead", s.lead.user)):
            shown = self._shown_rs(user)
            with self.subTest(persona=label):
                self.assertEqual(self._skill_names_rs(user), shown & all_names)
        self.assertEqual(self._skill_names_rs(s.own.user), {s.own.volunteer}, "fixture: a volunteer finds their own row")
        self.assertEqual(self._skill_names_rs(s.seat) & all_names, {s.mate.volunteer}, "fixture: the seat's chapter")
        self.assertEqual(self._skill_names_rs(s.lead.user), {s.lead.volunteer, s.led.volunteer}, "fixture: the team")
        self.assertTrue(all_names <= self._skill_names_rs(s.staff.user), "staff find everyone")

    def test_skill_search_keeps_its_filters_and_is_empty_for_a_caller_who_sees_nobody(self):
        s = self._scenario_rs()
        skill = f"Rsskill{self.suffix_rs}"
        self._add_skill_rs(s.own.volunteer, skill, level="2 - Basic", category="Technical")
        self._add_skill_rs(s.led.volunteer, skill, level="5 - Expert", category="Leadership")
        self._add_skill_rs(s.lead.volunteer, skill, level="3 - Intermediate", category="Technical")
        self.assertEqual(self._skill_names_rs(s.staff.user), {s.own.volunteer, s.led.volunteer, s.lead.volunteer})
        self.assertEqual(self._skill_names_rs(s.staff.user, min_level=3), {s.led.volunteer, s.lead.volunteer})
        self.assertEqual(self._skill_names_rs(s.staff.user, category="Technical"), {s.own.volunteer, s.lead.volunteer})
        self.assertEqual(self._skill_names_rs(s.lead.user, min_level=4), {s.led.volunteer})
        self.assertEqual(self._skill_names_rs(s.nobody), set(), "no visible volunteers: an empty list")

    def test_skill_search_asks_the_same_number_of_queries_for_a_larger_result(self):
        s = self._scenario_rs()
        skill = f"Rsskill{self.suffix_rs}"
        self._add_skill_rs(s.own.volunteer, skill)
        counts = []
        for extra in (0, 4):
            for i in range(extra):
                person = self._person_rs(f"bulk{i}", user=False)
                self._add_skill_rs(person.volunteer, skill)
            self._skill_names_rs(s.staff.user)  # warm the caches, so the count is the steady state
            original = frappe.db.sql
            calls = []

            def counting(*args, _original=original, **kwargs):
                calls.append(1)
                return _original(*args, **kwargs)

            # Mock justified: Infrastructure - a call counter around the real query
            with patch.object(frappe.db, "sql", side_effect=counting):
                names = self._skill_names_rs(s.staff.user)
            counts.append((len(calls), len(names)))
        (small_queries, small), (large_queries, large) = counts
        self.assertGreater(large, small, "fixture: the second result is larger")
        self.assertEqual(large_queries, small_queries, "no query per volunteer")

    # ------------------------------------------------------------------ movement suggestions

    def _movement_rs(self, scenario):
        tag = f"rs-tag-{self.suffix_rs}"
        frappe.get_doc({"doctype": "Activity Tag", "tag_name": tag}).insert()
        self.track_doc("Activity Tag", tag)
        for person in (scenario.mate, scenario.other, scenario.led, scenario.own):
            for n in range(2):
                activity = frappe.get_doc(
                    {
                        "doctype": "Volunteer Activity",
                        "volunteer": person.volunteer,
                        "activity_type": "Project",
                        "role": f"Helper {n}",
                        "status": "Active",
                        "start_date": frappe.utils.today(),
                        "tags": [{"tag": tag}],
                    }
                )
                activity.insert()
                self.track_doc("Volunteer Activity", activity.name)
        movement = frappe.get_doc(
            {
                "doctype": "Movement",
                "movement_name": f"Rs Movement {self.suffix_rs}",
                "status": "Active",
                "related_tags": [{"tag": tag}],
            }
        )
        movement.insert()
        self.track_doc("Movement", movement.name)
        return movement

    def _suggested_rs(self, user, movement):
        result = self._dispatch_rs(
            user, DOC_METHOD, {"method": "suggest_potential_members", "dt": "Movement", "dn": movement.name}
        )
        self.assertEqual(result[0], "ok", f"{user}: {result}")
        return result[5] or []

    def test_movement_suggestions_hold_only_volunteers_the_caller_may_read(self):
        s = self._scenario_rs()
        movement = self._movement_rs(s)
        all_names = {s.mate.volunteer, s.other.volunteer, s.led.volunteer, s.own.volunteer}

        by_seat = {row["volunteer"] for row in self._suggested_rs(s.seat, movement)}
        self.assertEqual(by_seat, {s.mate.volunteer} & self._shown_rs(s.seat), "a board seat: its own scope")
        self.assertEqual(by_seat, {s.mate.volunteer}, "fixture: the seat does have a scope to find")
        rows = self._suggested_rs(s.staff.user, movement)
        self.assertEqual({row["volunteer"] for row in rows} & all_names, all_names, "staff: everyone")
        self.assertTrue(all("email" in row and "activity_count" in row for row in rows), "response shape kept")
        # A seat with no volunteer visible gets an empty list, not an error.
        empty_seat = self.create_test_board_member(self.create_test_chapter().name, permissions_level="Admin").user
        self.assertEqual(self._suggested_rs(empty_seat, movement), [], "nobody visible: an empty list")

    # ------------------------------------------------------------------ ANBI status

    def _anbi_enabled_rs(self):
        frappe.db.set_single_value("Verenigingen Settings", "enable_anbi_functionality", 1)

    def _donor_rs(self, consent):
        donor = self.create_test_donor(
            donor_name=f"Rs Donor {frappe.generate_hash(length=5)}",
            donor_type="Individual",
            anbi_consent=consent,
        )
        return donor

    def _agreement_rs(self, donor, consent_after=None):
        """An agreement can only be saved for a consenting donor; ``consent_after`` then sets the donor's consent."""
        agreement = frappe.get_doc(
            {
                "doctype": "Periodic Donation Agreement",
                "donor": donor,
                "agreement_type": "Private Written",
                "start_date": frappe.utils.today(),
                "agreement_duration_years": "5 Years (ANBI Minimum)",
                "annual_amount": 1000.00,
                "payment_frequency": "Monthly",
                "payment_method": "Bank Transfer",
                "anbi_eligible": 1,
                "status": "Draft",
            }
        )
        agreement.insert()
        self.track_doc("Periodic Donation Agreement", agreement.name)
        if consent_after is not None:
            frappe.db.set_value("Donor", donor, "anbi_consent", consent_after)
        return agreement

    def _anbi_user_rs(self, label, roles):
        return self.create_test_user(f"{label}-rs-{self.suffix_rs}@example.org", roles=roles).name

    def _status_rs(self, user, agreement, donor=None, name=None):
        """The status call as the form posts it: the whole document, here with a donor of the caller's choosing."""
        doc = agreement.as_dict()
        doc["donor"] = donor or agreement.donor
        if name:
            doc["name"] = name
        return self._dispatch_rs(
            user, DOC_METHOD, {"method": "get_anbi_validation_status", "docs": json.dumps(doc, default=str)}
        )

    def test_status_is_refused_alike_for_an_unknown_and_a_forbidden_donor(self):
        self._anbi_enabled_rs()
        mine = self._agreement_rs(self._donor_rs(consent=1).name)
        forbidden = self._donor_rs(consent=1).name
        frappe.db.set_value("Donor", forbidden, "anbi_consent", 0)
        clerk = self._anbi_user_rs("clerk", ["Accounts User"])
        self.assertTrue(frappe.has_permission("Periodic Donation Agreement", "read", mine.name, user=clerk))
        self.assertFalse(frappe.has_permission("Donor", "read", forbidden, user=clerk), "fixture: no donor read")

        unknown = f"no-such-donor-{self.suffix_rs}"
        known_result = self._status_rs(clerk, mine, donor=forbidden)
        unknown_result = self._status_rs(clerk, mine, donor=unknown)
        for result in (known_result, unknown_result):
            self.assertEqual(result[0], "PermissionError", result)
            self.assertIsNone(result[5], "no status in the response")
        self.assertEqual(known_result[:5], unknown_result[:5], "same exception, text, message_log, Error Log, status")
        self.assertNotIn(forbidden, known_result[1] + str(known_result[2]))
        self.assertNotIn(unknown, unknown_result[1] + str(unknown_result[2]))

    def test_status_is_computed_for_the_stored_agreements_donor(self):
        self._anbi_enabled_rs()
        stored_donor = self._donor_rs(consent=1)
        readable_other = self._donor_rs(consent=1)
        frappe.db.set_value("Donor", readable_other.name, "anbi_consent", 0)
        agreement = self._agreement_rs(stored_donor.name)
        admin = self._anbi_user_rs("anbiadmin", ["Verenigingen Administrator"])
        honest = self._status_rs(admin, agreement)
        self.assertEqual(honest[0], "ok", honest)
        posted = self._status_rs(admin, agreement, donor=readable_other.name)
        self.assertEqual(posted[0], "ok", posted)
        self.assertEqual(posted[5], honest[5], "the posted donor does not change the answer")
        control = self._status_rs(admin, self._agreement_rs(self._donor_rs(consent=1).name, consent_after=0))
        self.assertNotEqual(control[5]["errors"], honest[5]["errors"], "control: the two donors do differ")

    def test_status_still_answers_a_caller_who_may_read_the_donor(self):
        self._anbi_enabled_rs()
        agreement = self._agreement_rs(self._donor_rs(consent=1).name, consent_after=0)
        for label, roles in (("adm", ["Verenigingen Administrator"]), ("fin", ["Accounts User", "Verenigingen Staff"])):
            user = self._anbi_user_rs(label, roles)
            with self.subTest(persona=label):
                self.assertTrue(frappe.has_permission("Donor", "read", agreement.donor, user=user), "fixture")
                result = self._status_rs(user, agreement)
                self.assertEqual(result[0], "ok", result)
                self.assertFalse(result[5]["valid"], "the missing consent is reported to a caller who may see it")
