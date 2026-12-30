"""Volunteer and donor reads answer only what the caller may already read.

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
API_PKG = f"{PKG}.api.volunteer_skills"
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
                "is_national": 0,
                "chapter": self.chapter_rs.name,  # the seat holder below changes their own chapter's movement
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
        # A reader who sees none of the tagged volunteers gets an empty list, not an error. A seat on another
        # board reads this movement only by belonging to it, so it is given an active member row first.
        empty_seat = self.create_test_board_member(self.create_test_chapter().name, permissions_level="Admin")
        movement.append("members", {"volunteer": empty_seat.volunteer, "status": "Active"})
        movement.save()
        self.assertEqual(self._suggested_rs(empty_seat.user, movement), [], "nobody visible: an empty list")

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
        # A caller who may not read the donor gets one neutral answer, whatever donor is named.
        self.assertEqual(known_result[:5], unknown_result[:5], "same exception, text, message_log, Error Log, status")
        self.assertEqual(known_result[5], unknown_result[5], "same response")
        self.assertEqual(known_result[0], "ok", known_result)
        self.assertTrue(known_result[5]["unavailable"])
        self.assertEqual(known_result[5]["errors"], [], "no consent / tax-identifier state in the answer")
        self.assertNotIn(forbidden, str(known_result))
        self.assertNotIn(unknown, str(unknown_result))

    def test_an_unsaved_agreement_without_a_donor_still_gets_the_donor_required_answer(self):
        self._anbi_enabled_rs()
        clerk = self._anbi_user_rs("clerk2", ["Accounts User"])
        draft = frappe.get_doc(
            {
                "doctype": "Periodic Donation Agreement",
                "agreement_type": "Private Written",
                "start_date": frappe.utils.today(),
                "agreement_duration_years": "5 Years (ANBI Minimum)",
                "anbi_eligible": 1,
            }
        )
        doc = draft.as_dict()
        doc["__islocal"] = 1
        result = self._dispatch_rs(
            clerk, DOC_METHOD, {"method": "get_anbi_validation_status", "docs": json.dumps(doc, default=str)}
        )
        self.assertEqual(result[0], "ok", result)
        self.assertIn("Donor is required for ANBI agreements", result[5]["errors"])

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

    # ------------------------------------------------------------------ the tag discovery panel

    def _discovery_html_rs(self, user, movement):
        """What the panel says after ``user`` saved the Movement (it is computed in on_update)."""
        original = frappe.session.user
        frappe.set_user(user)
        try:
            doc = frappe.get_doc("Movement", movement.name)
            doc.save()
            return doc.get("tag_discovery_info") or ""
        finally:
            frappe.set_user(original)

    def _panel_computed_for_rs(self, user, movement, panel_before):
        """The panel ``user``'s save would compute over ``panel_before`` (a seatless user may no longer save a
        Movement; the panel is not stored, so the earlier version is put on the loaded document)."""
        original = frappe.session.user
        frappe.set_user(user)
        try:
            doc = frappe.get_doc("Movement", movement.name)
            doc.tag_discovery_info = panel_before
            doc.update_tag_discovery()
            return doc.get("tag_discovery_info") or ""
        finally:
            frappe.set_user(original)

    def test_tag_discovery_panel_lists_only_volunteers_the_saving_user_may_read(self):
        s = self._scenario_rs()
        movement = self._movement_rs(s)
        seat_html = self._discovery_html_rs(s.seat, movement)
        self.assertIn(s.mate.volunteer, seat_html)
        for hidden in (s.other, s.led, s.own):
            self.assertNotIn(hidden.volunteer, seat_html)
        manager = self._anbi_user_rs("movadmin", ["Verenigingen Administrator"])
        self.assertTrue({s.mate.volunteer, s.other.volunteer, s.led.volunteer, s.own.volunteer} <= self._shown_rs(manager))
        manager_html = self._discovery_html_rs(manager, movement)
        for person in (s.mate, s.other, s.led, s.own):
            self.assertIn(person.volunteer, manager_html, "an administrator: everyone")
        # A saver who can read no volunteer replaces a stale panel instead of leaving the staff version.
        clerk = self.create_test_user(
            f"boardonly-rs-{self.suffix_rs}@example.org", roles=["Verenigingen Chapter Board Member"]
        ).name
        self.assertEqual(self._shown_rs(clerk), set(), "fixture: this user reads no volunteer")
        stale = self._panel_computed_for_rs(clerk, movement, manager_html)
        self.assertIn("No additional volunteers found", stale)
        self.assertNotIn(s.mate.volunteer, stale)

    # ------------------------------------------------------------------ the skill API (api/volunteer_skills.py)

    def _api_names_rs(self, user, endpoint, args):
        """(kind, names) of the volunteers an endpoint returns to ``user``; kind is the refusal type or "ok"."""
        result = self._dispatch_rs(user, f"{API_PKG}.{endpoint}", args)
        if result[0] != "ok":
            return result[0], set()
        message = result[5]
        data = message.get("data") if isinstance(message, dict) else message.data
        if endpoint == "search_volunteers_advanced":
            return "ok", {row["name"] for row in data["volunteers"]}
        return "ok", {row["volunteer_id"] for row in data["data"]}

    def _api_personas_rs(self, s):
        """Callers whose reach differs: plain member, volunteer, team lead, Basic and Admin seats, a former
        seat, a lead named only on Team.team_lead, a User Permission user, staff and a System Manager."""
        from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile

        p = frappe._dict(member=self.create_test_user(f"plain-rs-{self.suffix_rs}@example.org", roles=["Verenigingen Member"]).name)
        p.volunteer, p.lead, p.admin_seat, p.staff = s.own.user, s.lead.user, s.seat, s.staff.user
        p.basic_seat = self.create_test_board_member(self.chapter_rs.name, permissions_level="Basic").user
        former = self.create_test_board_member(self.chapter_rs.name, permissions_level="Admin")
        row = frappe.db.get_value(
            "Chapter Board Member",
            {"parent": self.chapter_rs.name, "volunteer": frappe.db.get_value("Volunteer", {"member": former.member}, "name")},
            "name",
        )
        frappe.db.set_value("Chapter Board Member", row, "is_active", 0)  # Probe shortcut: the seat ended
        p.former_seat = former.user
        lead_only = self._person_rs("leadonly")
        sync_user_role_profile(lead_only.user)
        team = self._team_rs("LeadOnly", [(s.mate.volunteer, "Team Member")])
        frappe.db.set_value("Team", team.name, "team_lead", lead_only.user)  # Probe shortcut: only the field
        p.team_lead_field = lead_only.user
        scoped = self._person_rs("scoped")
        frappe.get_doc(
            {"doctype": "User Permission", "user": scoped.user, "allow": "Volunteer", "for_value": s.other.volunteer}
        ).insert()
        p.user_permission = scoped.user
        p.sysman = self.create_test_user(f"sysman-rs-{self.suffix_rs}@example.org", roles=["System Manager"]).name
        return p

    def test_the_skill_api_returns_only_volunteers_the_list_shows_the_caller(self):
        s = self._scenario_rs()
        skill = f"Rsapi{self.suffix_rs}"
        everyone = [s.own, s.mate, s.other, s.lead, s.led]
        for person in everyone:
            self._add_skill_rs(person.volunteer, skill)
        ours = {p.volunteer for p in everyone}
        personas = self._api_personas_rs(s)
        matrix = {}
        args = {
            "search_volunteers_advanced": {
                "filters": json.dumps({"skills": [skill], "max_results": 500})
            },
            "export_skills_data": {"format_type": "json"},
        }
        for label, user in personas.items():
            shown = self._shown_rs(user)
            for endpoint, call_args in args.items():
                kind, names = self._api_names_rs(user, endpoint, call_args)
                matrix[(label, endpoint)] = (kind, len(names & ours), len(names - shown))
                with self.subTest(persona=label, endpoint=endpoint):
                    self.assertLessEqual(names, shown, "nothing outside what the list shows")
                    if kind == "ok":
                        self.assertEqual(names & ours, shown & ours)
        print("SKILL-API-MATRIX", sorted(matrix.items()))
        for label in ("staff", "admin_seat", "basic_seat", "former_seat"):
            for endpoint in args:
                self.assertEqual(matrix[(label, endpoint)][0], "ok", f"{label} may call {endpoint}")
        for endpoint in args:
            kind, names = self._api_names_rs(personas.staff, endpoint, args[endpoint])
            self.assertEqual((kind, names & ours), ("ok", ours), f"{endpoint}: staff find everyone")

    def test_more_than_one_page_of_visible_volunteers_is_all_returned(self):
        s = self._scenario_rs()
        skill = f"Rsbulk{self.suffix_rs}"
        bulk = [self._person_rs(f"bulk{i}", user=False) for i in range(22)]
        for person in bulk:
            self._add_skill_rs(person.volunteer, skill)
        names = {p.volunteer for p in bulk}
        shown = self._shown_rs(s.staff.user)
        self.assertGreater(len(names & shown), 20, "fixture: staff see more than a default page")
        found = {row["name"] for row in self._dispatch_rs(s.staff.user, SKILL_CMD, {"skill_name": skill})[5]}
        self.assertEqual(found & names, names)
        advanced = {"filters": json.dumps({"skills": [skill], "max_results": 500})}
        self.assertEqual(self._api_names_rs(s.staff.user, "search_volunteers_advanced", advanced)[1] & names, names)
        self.assertEqual(self._api_names_rs(s.staff.user, "export_skills_data", {})[1] & names, names)

    def test_skill_recommendations_refuse_a_forbidden_and_an_unknown_volunteer_alike(self):
        s = self._scenario_rs()
        for person in (s.own, s.other):
            self._add_skill_rs(person.volunteer, f"Rsrec{self.suffix_rs}")
        self._add_skill_rs(s.led.volunteer, f"Rsrec2{self.suffix_rs}", category="Technical")
        user = s.own.user
        self.assertNotIn(s.other.volunteer, self._shown_rs(user), "fixture: the other volunteer is forbidden")
        call = f"{API_PKG}.get_skill_recommendations"
        forbidden = self._dispatch_rs(user, call, {"volunteer_name": s.other.volunteer})
        unknown = self._dispatch_rs(user, call, {"volunteer_name": f"Assoc-Vol-nope-{self.suffix_rs}"})
        self.assertEqual(forbidden[:5], unknown[:5], "same exception, text, message_log, Error Log delta, status")
        self.assertEqual(self._plain_rs(forbidden[5]), self._plain_rs(unknown[5]), "same response")
        self.assertFalse(self._plain_rs(forbidden[5]).get("success", False))
        self.assertNotIn(s.other.volunteer, str(forbidden))
        admin_unknown = self._dispatch_rs("Administrator", call, {"volunteer_name": f"Assoc-Vol-nope-{self.suffix_rs}"})
        self.assertEqual(admin_unknown[:5], forbidden[:5], "Administrator: an unknown id fails like a forbidden one")
        self.assertEqual(self._plain_rs(admin_unknown[5]), self._plain_rs(forbidden[5]))
        own = self._dispatch_rs(user, call, {"volunteer_name": s.own.volunteer})
        self.assertTrue(self._plain_rs(own[5]).get("success"), "control: one's own volunteer is answered")
        staff = self._dispatch_rs(s.staff.user, call, {"volunteer_name": s.other.volunteer})
        self.assertTrue(self._plain_rs(staff[5]).get("success"), "control: staff may ask for anyone")

    def test_skill_recommendations_draw_only_on_volunteers_the_caller_may_read(self):
        s = self._scenario_rs()
        shared, hidden_skill = f"Rsshared{self.suffix_rs}", f"Rshidden{self.suffix_rs}"
        self._add_skill_rs(s.own.volunteer, shared)
        self._add_skill_rs(s.other.volunteer, shared)
        self._add_skill_rs(s.other.volunteer, hidden_skill)
        self.assertNotIn(s.other.volunteer, self._shown_rs(s.own.user), "fixture: the Volunteer list hides them")
        call = f"{API_PKG}.get_skill_recommendations"

        def skills_for(user):
            result = self._dispatch_rs(user, call, {"volunteer_name": s.own.volunteer})
            self.assertEqual(result[0], "ok", result)
            data = self._plain_rs(result[5])["data"]
            return {row["volunteer_skill"] for row in data["recommendations"]}, data["similar_volunteers_count"]

        skills, similar = skills_for(s.own.user)
        self.assertNotIn(hidden_skill, skills, "a hidden volunteer's other skills are not offered")
        self.assertEqual(similar, 0, "and they are not counted as similar")
        staff_skills, staff_similar = skills_for(s.staff.user)
        self.assertIn(hidden_skill, staff_skills, "control: staff, who may read that volunteer, still get it")
        self.assertGreaterEqual(staff_similar, 1)

    @staticmethod
    def _plain_rs(message):
        plain = message if isinstance(message, dict) else message.to_dict()
        return {key: value for key, value in plain.items() if key != "timestamp"}
