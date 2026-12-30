"""The ToDo for a held administrator profile is found again whatever the language or the person's name,
a profile an account request asked for says where it is given, and a grant is for the member that was shown.

One ToDo per recipient, account and profile is recognised by a fixed reference, not by its wording: it is
written once, closed by a grant and cancelled when the seat ends, also when the session that wrote it used
another language than the one that settles it, and also when the person was renamed in between.

Probe shortcuts, stated: the language is set on ``frappe.local.lang`` (what a session's language setting
does); a rename and a request status are written with ``db.set_value``; the account link of a Member is
moved with ``db.set_value`` to stand for an edit of that link.
"""

from contextlib import contextmanager

import frappe
from frappe.utils import add_days, now_datetime

from verenigingen.services.member.account.admin_profile_hold import report_held_role
from verenigingen.services.member.account.user_role_profile_calculator import (
    recalculate_user_role_profile,
    sync_user_role_profile,
)
from verenigingen.tests.security.test_admin_profile_held_at_the_sync import (
    ADMIN,
    ADMIN_ONLY,
    HeldProfileBase,
)


class HeldTodoKeyBase(HeldProfileBase):
    @contextmanager
    def _speaking(self, lang):
        previous = frappe.local.lang
        # Mock justified: Frappe runtime context (the language a session runs in); the rule under test is not faked.
        frappe.local.lang = lang
        try:
            yield
        finally:
            # Mock justified: restoring the Frappe runtime context set above.
            frappe.local.lang = previous

    def _count_by_status(self, user):
        return {
            status: len(self._todos_with_status(user, status)) for status in ("Open", "Closed", "Cancelled")
        }

    def _rename(self, user):
        frappe.db.set_value("User", user, {"first_name": "Renamed", "full_name": "Renamed Person"})


class TestTheToDoIsFoundAgainInAnyLanguage(HeldTodoKeyBase):
    LANGUAGES = (("nl", "en"), ("en", "nl"))
    ENGLISH = "was not given the role profile"

    def _written_in(self, lang, tag):
        with self._speaking(lang):
            team, person = self._held_back(tag)
        texts = [t.description for t in self._todos(person.user)]
        self.assertTrue(texts, "fixture: a ToDo was written")
        for text in texts:
            (self.assertNotIn if lang == "nl" else self.assertIn)(
                self.ENGLISH, text, f"fixture: written in {lang}"
            )
        return team, person, len(texts)

    def test_a_later_run_in_another_language_writes_no_second_todo(self):
        for written, later in self.LANGUAGES:
            with self.subTest(written=written, later=later):
                _team, person, count = self._written_in(written, f"dup{written}")
                with self._speaking(later):
                    self._call_as_user(self.personas["staff"], lambda: sync_user_role_profile(person.user))
                    self._nightly_for(person.user)
                self.assertEqual(self._count_by_status(person.user)["Open"], count, "one per recipient")

    def test_a_grant_in_another_language_closes_them(self):
        for written, later in self.LANGUAGES:
            with self.subTest(written=written, later=later):
                _team, person, count = self._written_in(written, f"cls{written}")
                with self._speaking(later):
                    self._grant_as_admin(person.user)
                self.assertLessEqual(ADMIN_ONLY, self._held(person.user), "fixture: given")
                self.assertEqual(
                    self._count_by_status(person.user), {"Open": 0, "Closed": count, "Cancelled": 0}
                )

    def test_the_end_of_the_seat_in_another_language_cancels_them(self):
        for written, later in self.LANGUAGES:
            with self.subTest(written=written, later=later):
                team, person, count = self._written_in(written, f"end{written}")
                self._end_seat(team, person)
                with self._speaking(later):
                    self._call_as_user(self.personas["staff"], lambda: sync_user_role_profile(person.user))
                self.assertEqual(
                    self._count_by_status(person.user), {"Open": 0, "Closed": 0, "Cancelled": count}
                )

    def test_a_directly_named_role_is_reported_once_in_two_languages(self):
        for written, later in self.LANGUAGES:
            with self.subTest(written=written, later=later):
                person = self._person(f"role{written}")
                for lang in (written, later):
                    with self._speaking(lang):
                        report_held_role(person.member, ADMIN, "source", user=person.user)
                recipients = [t.allocated_to for t in self._todos(person.user)]
                self.assertTrue(recipients)
                self.assertEqual(len(recipients), len(set(recipients)), "one per recipient")


class TestTheToDoIsFoundAgainAfterARename(HeldTodoKeyBase):
    def test_a_renamed_person_gets_no_second_todo(self):
        _team, person = self._held_back("ren1")
        count = len(self._todos(person.user))
        self._rename(person.user)
        self._call_as_user(self.personas["staff"], lambda: sync_user_role_profile(person.user))
        self._nightly_for(person.user)
        self.assertEqual(self._count_by_status(person.user)["Open"], count)

    def test_a_grant_after_a_rename_closes_them_and_the_end_of_the_seat_cancels_them(self):
        team, person = self._held_back("ren2")
        count = len(self._todos(person.user))
        self._rename(person.user)
        self._grant_as_admin(person.user)
        self.assertEqual(self._count_by_status(person.user), {"Open": 0, "Closed": count, "Cancelled": 0})
        self._end_seat(team, person)
        self._nightly_for(person.user)
        self.assertEqual(self._count_by_status(person.user), {"Open": 0, "Closed": 0, "Cancelled": count})

    def test_a_directly_named_role_is_reported_once_after_a_rename(self):
        person = self._person("ren3")
        report_held_role(person.member, ADMIN, "source", user=person.user)
        count = len(self._todos(person.user))
        self._rename(person.user)
        report_held_role(person.member, ADMIN, "source", user=person.user)
        self.assertTrue(count)
        self.assertEqual(len(self._todos(person.user)), count)

    def test_control_a_profile_whose_name_starts_with_another_has_its_own_todos(self):
        longer = frappe.get_doc(
            {
                "doctype": "Role Profile",
                "role_profile": f"{ADMIN} extra {frappe.generate_hash(length=5)}",
                "roles": [{"role": "System Manager"}],
            }
        ).insert().name
        team, person = self._held_back("prefix")
        count = len(self._todos(person.user))
        self._add_to_team(self._team(longer), person)
        self.assertEqual(len(self._todos(person.user)), 2 * count, "fixture: each profile has its own ToDos")
        self._end_seat(team, person)
        self._nightly_for(person.user)
        left = self._todos_with_status(person.user, "Open")
        self.assertEqual(len(left), count)
        self.assertTrue(all(f"role profile {longer}." in t.description for t in left))

    def test_a_team_named_like_the_reference_of_a_profile_does_not_pass_for_its_todo(self):
        """The ToDo of another profile quotes the team it came from; that name is not a reference."""
        other = self._sm_only_profile()
        person = self._person("quoted")
        self._add_to_team(self._team(other, name=f"[held-profile: {ADMIN}]"), person)
        texts = [t.description for t in self._todos(person.user)]
        self.assertTrue(texts and all(f"the team [held-profile: {ADMIN}]" in text for text in texts), "fixture")
        self._add_to_team(self._team(ADMIN), person)
        mine = [t for t in self._todos(person.user) if f"role profile {ADMIN}." in t.description]
        self.assertEqual(len(mine), len(texts), "the administrator profile has its own ToDos")

    def test_control_a_role_and_a_profile_of_the_same_name_are_two_matters(self):
        _team, person = self._held_back("kinds")
        count = len(self._todos(person.user))
        report_held_role(person.member, ADMIN, "source", user=person.user)
        self.assertEqual(len(self._todos(person.user)), 2 * count)


class TestAProfileAnAccountRequestAskedFor(HeldTodoKeyBase):
    """The button gives derived profiles only, so this ToDo points at the User form, and it lasts only while
    the request is under way or was completed recently."""

    def _requested(self):
        # imported here: at module level the class would be collected and run again in this module
        from verenigingen.tests.security import test_admin_profile_held_at_the_sync as routes

        builder = routes.TestEveryRouteLeavesTheAdministratorProfileOut._account_request_with_mapped_profile
        user, run, _role = builder(self, ADMIN)
        run()
        request = frappe.db.get_value("Account Creation Request", {"email": user, "role_profile": ADMIN}, "name")
        self.assertTrue(self._todos(user), "fixture: the administrators were told")
        return user, request

    def _set_request(self, request, status, completed_days_ago=None):
        values = {"status": status}
        if completed_days_ago is not None:
            values["completed_at"] = add_days(now_datetime(), -completed_days_ago)
        frappe.db.set_value("Account Creation Request", request, values)

    def test_the_text_points_at_the_user_form_and_not_at_the_button(self):
        user, _request = self._requested()
        text = self._text_for(user, self.personas["admin"])
        self.assertIn("on the User form", text)
        self.assertNotIn("chooses the button", text)
        self.assertNotIn("Recalculate role profile", text)

    def test_control_a_derived_profile_still_points_at_the_button(self):
        _team, person = self._held_back("acrctl")
        self.assertIn("chooses the button", self._text_for(person.user, self.personas["admin"]))

    def test_a_request_under_way_or_completed_recently_keeps_the_todo_open(self):
        user, request = self._requested()
        self.assertEqual(frappe.db.get_value("Account Creation Request", request, "status"), "Completed")
        count = len(self._todos(user))
        for status, days in (("Completed", 0), ("Completed", 29), ("Requested", None), ("Queued", None), ("Processing", None)):
            with self.subTest(status=status, days=days):
                self._set_request(request, status, days)
                self._nightly_for(user)
                self.assertEqual(self._count_by_status(user), {"Open": count, "Closed": 0, "Cancelled": 0})

    def test_a_request_that_failed_was_cancelled_or_was_completed_long_ago_does_not_keep_it(self):
        for status, days in (("Failed", None), ("Cancelled", None), ("Completed", 31)):
            with self.subTest(status=status, days=days):
                user, request = self._requested()
                count = len(self._todos(user))
                self._set_request(request, status, days)
                self._nightly_for(user)
                self.assertEqual(self._count_by_status(user), {"Open": 0, "Closed": 0, "Cancelled": count})


class TestTheGrantIsForTheMemberThatWasShown(HeldTodoKeyBase):
    def _state(self, user):
        return self._profiles(user), frappe.db.get_value("User", user, "modified")

    def _grant_for_member(self, user, member):
        return self._call_as_user(
            self.personas["admin"],
            lambda: recalculate_user_role_profile(user, grant_profiles=[ADMIN], member=member),
        )

    def _shown_then_the_account_belongs_to_another_member(self):
        """Both people derive the administrator profile; after the dry run the account is the other one's."""
        team, shown_person = self._held_back("bound1")
        other = self._person("bound2")
        self._add_to_team(team, other)
        shown = self._preview(shown_person.user)
        self.assertEqual(shown["member"], shown_person.member, "the dry run names the member it showed")
        frappe.db.set_value("Member", shown_person.member, "user", None)
        frappe.db.set_value("Member", other.member, "user", shown_person.user)
        again = self._preview(shown_person.user)
        self.assertEqual(again["member"], other.member, "fixture: the account now belongs to the other member")
        self.assertEqual(
            [item["profile"] for item in again["admin_profiles"]], [ADMIN], "fixture: who derives the same profile"
        )
        return shown_person, shown["member"]

    def test_a_grant_for_a_member_that_is_no_longer_the_accounts_is_refused_and_nothing_changes(self):
        person, shown_member = self._shown_then_the_account_belongs_to_another_member()
        before = self._state(person.user)
        with self.assertRaises(frappe.ValidationError) as refused:
            self._grant_for_member(person.user, shown_member)
        self.assertNotIsInstance(refused.exception, frappe.PermissionError)
        self.assertIn("another member record", str(refused.exception))
        self.assertEqual(self._state(person.user), before)
        self.assertFalse(self._admin_held(person.user))

    def test_a_grant_that_names_profiles_but_no_member_is_refused(self):
        _team, person = self._held_back("bound3")
        before = self._state(person.user)
        with self.assertRaises(frappe.ValidationError):
            self._call_as_user(
                self.personas["admin"], lambda: recalculate_user_role_profile(person.user, grant_profiles=[ADMIN])
            )
        self.assertEqual(self._state(person.user), before)
        self.assertFalse(self._admin_held(person.user))

    def test_control_a_grant_for_the_member_that_was_shown_is_given(self):
        _team, person = self._held_back("bound4")
        shown = self._preview(person.user)
        self._grant_for_member(person.user, shown["member"])
        self.assertLessEqual(ADMIN_ONLY, self._held(person.user))

    def test_the_button_sends_the_member_the_dry_run_showed(self):
        with open(frappe.get_app_path("verenigingen", "public", "js", "user_role_profile.js")) as handle:
            script = handle.read()
        self.assertIn("member: preview.member", script)


class TestOnlyToDosTheSystemWroteCount(HeldTodoKeyBase):
    """A ToDo counts for "already told" and for closing and cancelling only when the system wrote it: such a
    row is owned by Administrator, which no ordinary session can be or set. Anything else that looks like
    one is left alone and changes nothing."""

    PERSONAS = ("staff", "volunteer", "member")
    REFERENCE = f"[held-profile: {ADMIN}]"

    def _lookalike(self, actor, user, status="Open"):
        """A ToDo that a person writes themselves, through an ordinary insert, ending in the reference."""

        def route():
            doc = frappe.get_doc(
                {
                    "doctype": "ToDo",
                    "description": f"Dealt with. {self.REFERENCE}",
                    "allocated_to": self.personas["admin"],
                    "reference_type": "User",
                    "reference_name": user,
                    "status": status,
                }
            )
            doc.insert()
            return doc.name

        return self._call_as_user(actor, route)

    def _system_rows(self, user, status="Open", recipient=None):
        filters = {"reference_type": "User", "reference_name": user, "status": status, "owner": "Administrator"}
        if recipient:
            filters["allocated_to"] = recipient
        return frappe.get_all("ToDo", filters=filters, pluck="name")

    def _change_as_app_code(self, actor, name, delete=False):
        """A row deleted by code running for ``actor``, or left as if ``actor`` had closed it: the columns
        are written directly, because a save by a person below administrator level is refused."""
        if delete:
            self._call_as_user(actor, lambda: self._delete_as_app_code("ToDo", name))
        else:
            frappe.db.set_value("ToDo", name, {"status": "Closed", "modified_by": actor}, update_modified=False)

    def _close_as_recipient(self, name):
        def route():
            doc = frappe.get_doc("ToDo", name)
            doc.status = "Closed"
            doc.save()

        self._call_as_user(self.personas["admin"], route)

    def test_a_lookalike_written_by_a_person_does_not_stand_in_for_the_real_one(self):
        for persona in self.PERSONAS:
            for status in ("Open", "Closed"):
                with self.subTest(persona=persona, status=status):
                    person = self._person(f"look{persona}")
                    lookalike = self._lookalike(self.personas[persona], person.user, status)
                    self.assertEqual(
                        frappe.db.get_value("ToDo", lookalike, "owner"), self.personas[persona], "fixture: theirs"
                    )
                    self._held_back(person=person)
                    if status == "Closed":
                        # only the nightly run looks at closed rows: take the real ones away so it has to decide
                        for name in self._system_rows(person.user):
                            self._delete_as_app_code("ToDo", name)
                    self._nightly_for(person.user)
                    self.assertEqual(len(self._system_rows(person.user, recipient=self.personas["admin"])), 1)

    def test_a_lookalike_is_neither_closed_nor_cancelled_and_the_real_ones_still_are(self):
        for persona in self.PERSONAS:
            with self.subTest(persona=persona):
                person = self._person(f"left{persona}")
                lookalike = self._lookalike(self.personas[persona], person.user)
                team, _person = self._held_back(person=person)
                count = len(self._system_rows(person.user))
                self.assertTrue(count)
                self._grant_as_admin(person.user)
                self.assertEqual(len(self._system_rows(person.user, "Closed")), count, "control: the grant closes them")
                self.assertEqual(frappe.db.get_value("ToDo", lookalike, "status"), "Open")
                self._end_seat(team, person)
                self._nightly_for(person.user)
                self.assertEqual(len(self._system_rows(person.user, "Cancelled")), count)
                self.assertEqual(frappe.db.get_value("ToDo", lookalike, "status"), "Open")

    def test_the_real_one_belongs_to_the_system_whoever_caused_it_and_a_person_below_cannot_change_it(self):
        _team, person = self._held_back("sysown")
        rows = frappe.get_all(
            "ToDo", filters={"reference_type": "User", "reference_name": person.user}, fields=["name", "owner"]
        )
        self.assertTrue(rows and all(row.owner == "Administrator" for row in rows))
        name = rows[0].name
        fields = ["status", "allocated_to", "assigned_by", "description", "priority", "reference_name"]
        before = frappe.db.get_value("ToDo", name, fields, as_dict=True)
        for persona in self.PERSONAS:
            actor = self.personas[persona]
            values = {
                "status": "Closed",
                "allocated_to": actor,
                "assigned_by": actor,
                "description": f"Nothing to do. {self.REFERENCE}",
                "priority": "Low",
                "reference_name": actor,
            }
            for field, value in values.items():
                for route in ("set_value", "save"):
                    with self.subTest(persona=persona, field=field, route=route):

                        def change():
                            if route == "set_value":
                                frappe.client.set_value("ToDo", name, field, value)
                                return
                            doc = frappe.get_doc("ToDo", name)
                            doc.set(field, value)
                            doc.save()

                        with self.assertRaises(frappe.PermissionError):
                            self._call_as_user(actor, change)
                        self.assertEqual(frappe.db.get_value("ToDo", name, fields, as_dict=True), before)

    def test_a_real_one_closed_or_deleted_by_a_person_below_while_still_held_comes_back(self):
        for persona in self.PERSONAS:
            for delete in (False, True):
                with self.subTest(persona=persona, delete=delete):
                    _team, person = self._held_back(f"back{persona}")
                    count = len(self._system_rows(person.user))
                    self.assertTrue(count, "fixture: the system wrote them")
                    for name in self._system_rows(person.user):
                        self._change_as_app_code(self.personas[persona], name, delete)
                    self.assertFalse(self._system_rows(person.user), "fixture: none is open")
                    self._nightly_for(person.user)
                    self.assertEqual(len(self._system_rows(person.user)), count, "still held, so told again")
                    self.assertFalse(self._admin_held(person.user))

    def test_control_one_per_recipient_and_none_added_by_repeated_syncs(self):
        _team, person = self._held_back("sysonce")
        recipients = frappe.get_all(
            "ToDo", filters={"name": ["in", self._system_rows(person.user)]}, pluck="allocated_to"
        )
        self.assertTrue(recipients)
        self.assertEqual(len(recipients), len(set(recipients)))
        for _ in range(2):
            self._nightly_for(person.user)
            self._call_as_user(self.personas["staff"], lambda: sync_user_role_profile(person.user))
        self.assertEqual(self._count_by_status(person.user), {"Open": len(recipients), "Closed": 0, "Cancelled": 0})

    def test_control_closed_by_an_administrator_stays_an_answer_at_night(self):
        _team, person = self._held_back("sysadm")
        self.assertTrue(self._system_rows(person.user), "fixture: the system wrote them")
        for name in self._system_rows(person.user, recipient=self.personas["admin"]):
            self._close_as_recipient(name)
        self._nightly_for(person.user)
        self.assertFalse(self._system_rows(person.user, recipient=self.personas["admin"]))


class TestTheReferenceSurvivesAnEditOfTheText(HeldTodoKeyBase):
    """An administrator may re-save the text in the editor or add a note; the ToDo is still the same one."""

    def _quoted_profile(self):
        return frappe.get_doc(
            {
                "doctype": "Role Profile",
                "role_profile": f"HP O'Neil & \"Co\" {frappe.generate_hash(length=5)}",
                "roles": [{"role": "System Manager"}],
            }
        ).insert().name

    def _resave(self, user, shape):
        def route():
            for name in frappe.get_all(
                "ToDo", filters={"reference_name": user, "allocated_to": self.personas["admin"]}, pluck="name"
            ):
                doc = frappe.get_doc("ToDo", name)
                doc.description = shape(doc.description)
                doc.save()

        self._call_as_user(self.personas["admin"], route)

    SHAPES = {
        "editor": lambda text: f'<div class="ql-editor read-mode"><p>{text}</p></div>',
        "trailing space": lambda text: f"<p>{text}&nbsp; </p><p><br></p>",
        "entities written out": lambda text: "<p>"
        + text.replace("&apos;", "'").replace("&quot;", '"').replace("&#x27;", "'")
        + "</p>",
        "a note on the next line": lambda text: f"<p>{text}</p><p>Asked the board, waiting. [later]</p>",
    }

    def test_an_edited_text_is_still_recognised(self):
        for label, shape in self.SHAPES.items():
            with self.subTest(shape=label):
                profile = self._quoted_profile()
                team, person = self._held_back("edit", profile=profile)
                count = len(self._todos(person.user))
                self._resave(person.user, shape)
                self._call_as_user(self.personas["staff"], lambda: sync_user_role_profile(person.user))
                self._nightly_for(person.user)
                self.assertEqual(self._count_by_status(person.user)["Open"], count, "no second ToDo")
                self._end_seat(team, person)
                self._nightly_for(person.user)
                self.assertEqual(self._count_by_status(person.user)["Open"], 0, "cancelled with the seat")


class TestADirectlyNamedRoleForADisabledAccount(HeldTodoKeyBase):
    def test_a_disabled_account_gets_no_todo_and_an_enabled_one_does(self):
        person, other = self._person("roleoff"), self._person("roleon")
        frappe.db.set_value("User", person.user, "enabled", 0)
        report_held_role(person.member, ADMIN, "source", user=person.user)
        report_held_role(other.member, ADMIN, "source", user=other.user)
        self.assertFalse(self._todos(person.user))
        self.assertTrue(self._todos(other.user), "control")


class TestASystemToDoCannotBeTakenOver(HeldTodoKeyBase):
    """A person below administrator level cannot change a ToDo the system wrote, whatever the new values
    are; and a row whose last change is not the system's or an administrator's stops counting."""

    REFERENCE = f"[held-profile: {ADMIN}]"

    def setUp(self):
        super().setUp()
        self.personas["cbm"] = self._staffadmin_user("cbm", profile="Verenigingen Chapter Board Member")
        self.below = ("staff", "treasurer", "nbm", "cbm", "volunteer", "member")

    def _row_for_admin(self, user):
        return frappe.db.get_value(
            "ToDo",
            {"reference_type": "User", "reference_name": user, "allocated_to": self.personas["admin"]},
            "name",
        )

    def _counting_rows(self, user):
        """Open rows for the administrator that the system wrote and nobody below changed."""
        rows = frappe.get_all(
            "ToDo",
            filters={
                "reference_type": "User",
                "reference_name": user,
                "allocated_to": self.personas["admin"],
                "status": "Open",
                "owner": "Administrator",
                "modified_by": ["in", ["Administrator", self.personas["admin"]]],
            },
            pluck="description",
        )
        return [text for text in rows if "was not given the role profile" in text]

    def test_making_oneself_the_recipient_is_refused(self):
        _team, person = self._held_back("takeover")
        name = self._row_for_admin(person.user)
        for persona in self.below:
            with self.subTest(persona=persona):
                actor = self.personas[persona]
                with self.assertRaises(frappe.PermissionError):
                    self._call_as_user(
                        actor, lambda: frappe.client.set_value("ToDo", name, "allocated_to", actor)
                    )
                self.assertEqual(frappe.db.get_value("ToDo", name, "allocated_to"), self.personas["admin"])

    def test_a_change_that_also_replaces_the_text_is_refused(self):
        """The stored text decides, not the text the change brings along."""
        _team, person = self._held_back("newtext")
        name = self._row_for_admin(person.user)
        fields = ["allocated_to", "description", "modified_by"]
        before = frappe.db.get_value("ToDo", name, fields, as_dict=True)
        actor = self.personas["member"]
        with self.assertRaises(frappe.PermissionError):
            self._call_as_user(
                actor,
                lambda: frappe.client.set_value("ToDo", name, {"allocated_to": actor, "description": "x"}),
            )
        self.assertEqual(frappe.db.get_value("ToDo", name, fields, as_dict=True), before)

    def test_the_account_no_longer_lists_people_whose_todo_the_system_closed_or_cancelled(self):
        import json

        def listed(user):
            return set(json.loads(frappe.db.get_value("User", user, "_assign") or "[]"))

        for ending in ("grant", "seat end"):
            with self.subTest(ending=ending):
                team, person = self._held_back("assignlist")
                self.assertIn(self.personas["admin"], listed(person.user), "fixture: listed while open")
                if ending == "grant":
                    self._grant_as_admin(person.user)
                else:
                    self._end_seat(team, person)
                    self._nightly_for(person.user)
                self.assertFalse(self._todos(person.user), "fixture: none is open")
                self.assertEqual(listed(person.user), set())

    def test_a_row_last_changed_by_a_person_below_stops_counting_and_is_left_alone(self):
        for persona in self.below:
            with self.subTest(persona=persona):
                actor = self.personas[persona]
                team, person = self._held_back(f"over{persona}")
                taken = self._row_for_admin(person.user)
                # as if the change had gone through: the columns are written directly
                frappe.db.set_value(
                    "ToDo",
                    taken,
                    {
                        "assigned_by": actor,
                        "description": f"Nothing to do. {self.REFERENCE}",
                        "priority": "Low",
                        "modified_by": actor,
                    },
                    update_modified=False,
                )
                self.assertFalse(self._counting_rows(person.user), "fixture: the administrator's row was taken over")
                self._call_as_user(self.personas["staff"], lambda: sync_user_role_profile(person.user))
                self._nightly_for(person.user)
                self.assertEqual(len(self._counting_rows(person.user)), 1, "the administrator is told again")
                self._nightly_for(person.user)
                self.assertEqual(len(self._counting_rows(person.user)), 1, "control: once")
                self._grant_as_admin(person.user)
                self.assertEqual(frappe.db.get_value("ToDo", taken, "status"), "Open", "left alone by the grant")
                self.assertFalse(self._counting_rows(person.user), "control: the grant closes the real one")
                self._end_seat(team, person)
                self._nightly_for(person.user)
                self.assertEqual(frappe.db.get_value("ToDo", taken, "status"), "Open", "left alone at the end")

    def test_control_the_recipient_changes_the_text_and_it_still_counts(self):
        _team, person = self._held_back("recipient")
        name = self._row_for_admin(person.user)

        def edit():
            doc = frappe.get_doc("ToDo", name)
            doc.priority = "Low"
            doc.save()

        self._call_as_user(self.personas["admin"], edit)
        before = self._count_by_status(person.user)
        self._call_as_user(self.personas["staff"], lambda: sync_user_role_profile(person.user))
        self._nightly_for(person.user)
        self.assertEqual(self._count_by_status(person.user), before)

    def test_control_other_todos_and_assignments_are_not_touched(self):
        from frappe.desk.form import assign_to

        _team, person = self._held_back("others")
        for persona in self.below:
            with self.subTest(persona=persona):
                actor = self.personas[persona]

                def ordinary():
                    own = frappe.get_doc({"doctype": "ToDo", "description": "mine"}).insert()
                    own.description = "mine, changed"
                    own.save()
                    look = frappe.get_doc(
                        {"doctype": "ToDo", "description": f"x {self.REFERENCE}", "reference_type": "User",
                         "reference_name": person.user}
                    ).insert()
                    look.status = "Closed"
                    look.save()
                    return own.name

                own = self._call_as_user(actor, ordinary)
                self.assertEqual(frappe.db.get_value("ToDo", own, "description"), "mine, changed")
                # a ToDo Administrator wrote for this person, without a reference: theirs to close
                given = frappe.get_doc({"doctype": "ToDo", "description": "please", "allocated_to": actor}).insert()
                self.assertEqual(given.owner, "Administrator")

                def close_given():
                    doc = frappe.get_doc("ToDo", given.name)
                    doc.status = "Closed"
                    doc.save()

                self._call_as_user(actor, close_given)
                self.assertEqual(frappe.db.get_value("ToDo", given.name, "status"), "Closed")
        # an assignment on another document: the assignee completes one and drops the next
        assignee = self.personas["volunteer"]
        args = {"assign_to": [assignee], "doctype": "Member", "name": person.member, "description": "look at this"}

        def set_open_one_to(status):
            def route():
                name = frappe.db.get_value(
                    "ToDo", {"reference_type": "Member", "reference_name": person.member, "status": "Open"}, "name"
                )
                doc = frappe.get_doc("ToDo", name)
                doc.status = status
                doc.save()

            return route

        for status in ("Closed", "Cancelled"):
            assign_to.add(dict(args))
            self._call_as_user(assignee, set_open_one_to(status))
        statuses = frappe.get_all(
            "ToDo", filters={"reference_type": "Member", "reference_name": person.member}, pluck="status"
        )
        self.assertEqual(sorted(statuses), ["Cancelled", "Closed"])
