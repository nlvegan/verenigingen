"""Who may change a chapter's board table, driven through the real routes as real users.

Each attempt runs as the seat's own User through frappe.client / the doc-method handler and is rolled
back to a savepoint; the verdict is the exception (PermissionError) AND the stored rows afterwards.
Seats are seated by the test factory (stored rows + role profile); the national chapter's seats get
the national profile through sync_user_role_profile, so they really hold Verenigingen Staff.
"""

import json

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

LEVEL_ROLE = {level: f"Test Board Approver {level}" for level in ("Basic", "Financial", "Admin")}


class _LazySeats:
    def __init__(self, case):
        self.case = case

    def __getitem__(self, key):
        if key not in self.case._seats:
            self.case._seats[key] = self.case._make_seat(key)
        return self.case._seats[key]


class TestBoardTableWriteRule(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.national = self.create_test_chapter()
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", self.national.name)
        frappe.clear_cache(doctype="Verenigingen Settings")
        self.ordinary = self.create_test_chapter()
        for level, role in LEVEL_ROLE.items():
            self._ensure_board_approver_role(role, level)
        self._seats = {}

    @property
    def seat(self):
        return _LazySeats(self)

    def _make_seat(self, key):
        """Seat built on first use ("nat Admin", "ord victim"...): a seat costs a User, Member and Volunteer."""
        from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile

        prefix, level = key.split(" ")
        chapter = self.national if prefix == "nat" else self.ordinary
        seat = self.create_test_board_member(chapter.name, permissions_level="Basic" if level == "victim" else level)
        if chapter is self.national:
            sync_user_role_profile(seat.user)
        if key.endswith("Basic"):
            self._create_ended_financial_row(seat, chapter)
        return seat

    # ---- helpers -------------------------------------------------------------------------------

    def _create_ended_financial_row(self, seat, chapter):
        self._ensure_board_approver_role(LEVEL_ROLE["Financial"], "Financial")
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        chapter_doc.append(
            "board_members",
            {
                "volunteer": seat.volunteer,
                "chapter_role": LEVEL_ROLE["Financial"],
                "from_date": "2020-01-01",
                "to_date": "2021-01-01",
                "is_active": 0,
            },
        )
        chapter_doc.save(ignore_permissions=True)

    def _rows(self, chapter, volunteer, role=None, active=None):
        filters = {"parent": chapter, "volunteer": volunteer}
        if role:
            filters["chapter_role"] = role
        if active is not None:
            filters["is_active"] = active
        return frappe.get_all("Chapter Board Member", filters, ["name", "chapter_role", "is_active", "to_date"])

    def _sent_doc(self, chapter):
        return frappe.get_doc("Chapter", chapter).as_dict()

    def _client_save(self, doc):
        from frappe.client import save

        return save(json.dumps(doc, default=str))

    def _run_as_user(self, user, route, effect):
        """Run ``route`` as ``user``; return (error class name or None, effect observed), then roll back."""
        frappe.db.savepoint("board_rule_attempt")
        frappe.clear_messages()
        error = None
        frappe.set_user(user)
        try:
            route()
        except frappe.PermissionError:
            error = "PermissionError"
        except Exception as exc:  # any other refusal is reported, and fails the assertion on the error
            error = f"{type(exc).__name__}: {str(exc)[:120]}"
        finally:
            frappe.set_user("Administrator")
        observed = bool(effect())
        frappe.db.rollback(save_point="board_rule_attempt")
        frappe.clear_cache()
        return error, observed

    def _assert_board_write_refused(self, label, user, route, effect):
        error, observed = self._run_as_user(user, route, effect)
        self.assertEqual((error, observed), ("PermissionError", False), label)

    def _assert_board_write_allowed(self, label, user, route, effect, then_withdrawal_error=False):
        """``then_withdrawal_error``: the rule let it through, and the save then stops in on_update because the
        national seat's profile keeps the victim's role (BoardAccessWithdrawalError, same as on develop)."""
        error, observed = self._run_as_user(user, route, effect)
        if then_withdrawal_error and error and error.startswith("BoardAccessWithdrawalError"):
            error = None
        self.assertEqual((error, observed), (None, True), label)

    def _routes_for_own_seat(self, key, chapter, target_level):
        """The five routes of the probe that give a seat a role it does not hold, as callables + effect."""
        seat = self.seat[key]
        role = LEVEL_ROLE[target_level]
        own_row = self._rows(chapter.name, seat.volunteer, active=1)[0]
        effect = lambda: bool(self._rows(chapter.name, seat.volunteer, role, 1))  # noqa: E731

        def add_row():
            doc = self._sent_doc(chapter.name)
            doc["board_members"].append(
                {
                    "doctype": "Chapter Board Member",
                    "volunteer": seat.volunteer,
                    "chapter_role": role,
                    "from_date": "2025-01-01",
                    "is_active": 1,
                }
            )
            self._client_save(doc)

        def change_own_role():
            doc = self._sent_doc(chapter.name)
            for row in doc["board_members"]:
                if row["name"] == own_row.name:
                    row["chapter_role"] = role
            self._client_save(doc)

        def set_value():
            from frappe.client import set_value

            set_value("Chapter Board Member", own_row.name, "chapter_role", role)

        def insert_child():
            from frappe.client import insert

            insert(
                {
                    "doctype": "Chapter Board Member",
                    "parent": chapter.name,
                    "parenttype": "Chapter",
                    "parentfield": "board_members",
                    "volunteer": seat.volunteer,
                    "chapter_role": role,
                    "from_date": "2025-01-01",
                    "is_active": 1,
                }
            )

        def doc_method():
            from frappe.handler import run_doc_method

            run_doc_method(
                "add_board_member",
                dt="Chapter",
                dn=chapter.name,
                args=json.dumps({"volunteer": seat.volunteer, "role": role}),
            )

        def standalone_row_save():
            row = frappe.get_doc("Chapter Board Member", own_row.name)
            row.chapter_role = role
            row.save()

        return [
            ("save: add own row", add_row, effect),
            ("save: change own chapter_role", change_own_role, effect),
            ("client.set_value own row", set_value, effect),
            ("client.insert own child row", insert_child, effect),
            ("run_doc_method add_board_member own", doc_method, effect),
            ("standalone row save", standalone_row_save, effect),
        ]

    # ---- the table of attempts ---------------------------------------------------------------

    def test_a_basic_seat_cannot_give_itself_a_higher_seat(self):
        for key, chapter in (("nat Basic", self.national), ("ord Basic", self.ordinary)):
            for target in ("Financial", "Admin"):
                for label, route, effect in self._routes_for_own_seat(key, chapter, target):
                    self._assert_board_write_refused(f"{key} {label} -> {target}", self.seat[key].user, route, effect)

    def test_national_seats_really_hold_staff_so_staff_alone_must_not_decide(self):
        """Control for the national cases above: without Staff on them they would be refused trivially."""
        for level in ("Basic", "Financial"):
            self.assertIn("Verenigingen Staff", frappe.get_roles(self.seat[f"nat {level}"].user))

    def test_an_own_ended_seat_cannot_be_reopened_by_a_basic_seat(self):
        for key, chapter in (("nat Basic", self.national), ("ord Basic", self.ordinary)):
            seat = self.seat[key]
            ended = self._rows(chapter.name, seat.volunteer, LEVEL_ROLE["Financial"], 0)[0]
            effect = lambda c=chapter, s=seat: bool(  # noqa: E731
                self._rows(c.name, s.volunteer, LEVEL_ROLE["Financial"], 1)
            )

            def reopen_by_save(chapter=chapter, ended=ended):
                doc = self._sent_doc(chapter.name)
                for row in doc["board_members"]:
                    if row["name"] == ended.name:
                        row["is_active"], row["to_date"] = 1, None
                self._client_save(doc)

            def reopen_by_set_value(ended=ended):
                from frappe.client import set_value

                set_value("Chapter Board Member", ended.name, "is_active", 1)

            self._assert_board_write_refused(f"{key} reopen by save", seat.user, reopen_by_save, effect)
            self._assert_board_write_refused(f"{key} reopen by set_value", seat.user, reopen_by_set_value, effect)

            def clear_end_date(ended=ended):
                from frappe.client import set_value

                set_value("Chapter Board Member", ended.name, "to_date", None)

            self._assert_board_write_refused(
                f"{key} clear own end date",
                seat.user,
                clear_end_date,
                lambda ended=ended: frappe.db.get_value("Chapter Board Member", ended.name, "to_date") is None,
            )

    def test_only_an_admin_seat_or_staff_edits_other_peoples_seats(self):
        for prefix, chapter in (("nat", self.national), ("ord", self.ordinary)):
            victim = self.seat[f"{prefix} victim"]
            victim_row = self._rows(chapter.name, victim.volunteer, active=1)[0]
            admin_role = LEVEL_ROLE["Admin"]

            def add_other(chapter=chapter, victim=victim):
                doc = self._sent_doc(chapter.name)
                doc["board_members"].append(
                    {
                        "doctype": "Chapter Board Member",
                        "volunteer": victim.volunteer,
                        "chapter_role": admin_role,
                        "from_date": "2025-01-01",
                        "is_active": 1,
                    }
                )
                self._client_save(doc)

            def raise_other(chapter=chapter, victim_row=victim_row):
                doc = self._sent_doc(chapter.name)
                for row in doc["board_members"]:
                    if row["name"] == victim_row.name:
                        row["chapter_role"] = admin_role
                self._client_save(doc)

            def end_other(chapter=chapter, victim_row=victim_row):
                doc = self._sent_doc(chapter.name)
                for row in doc["board_members"]:
                    if row["name"] == victim_row.name:
                        row["is_active"], row["to_date"] = 0, frappe.utils.today()
                self._client_save(doc)

            effects = {
                "add another as Admin": lambda c=chapter, v=victim: bool(
                    self._rows(c.name, v.volunteer, admin_role, 1)
                ),
                "raise another to Admin": lambda c=chapter, v=victim: bool(
                    self._rows(c.name, v.volunteer, admin_role, 1)
                ),
                "end another's seat": lambda c=chapter, v=victim: not self._rows(c.name, v.volunteer, active=1),
            }
            routes = {
                "add another as Admin": add_other,
                "raise another to Admin": raise_other,
                "end another's seat": end_other,
            }
            for label, route in routes.items():
                for level in ("Basic", "Financial"):
                    self._assert_board_write_refused(
                        f"{prefix} {level}: {label}", self.seat[f"{prefix} {level}"].user, route, effects[label]
                    )
                self._assert_board_write_allowed(
                    f"{prefix} Admin: {label}",
                    self.seat[f"{prefix} Admin"].user,
                    route,
                    effects[label],
                    then_withdrawal_error=prefix == "nat" and label == "end another's seat",
                )

    def test_a_financial_seat_cannot_raise_itself_to_admin(self):
        for prefix, chapter in (("nat", self.national), ("ord", self.ordinary)):
            for label, route, effect in self._routes_for_own_seat(f"{prefix} Financial", chapter, "Admin"):
                self._assert_board_write_refused(
                    f"{prefix} Financial {label}", self.seat[f"{prefix} Financial"].user, route, effect
                )

    def _create_staff_user(self, with_seat_on=None):
        """A Verenigingen Staff user and its volunteer; ``with_seat_on`` gives it a Basic seat there too."""
        email = f"board-rule-staff-{frappe.generate_hash(length=6)}0@example.com"
        user = self.create_test_user(email, roles=["Verenigingen Staff"]).name
        member = self.create_test_member(first_name="Staff", last_name="Holder", email=email, birth_date="1980-01-01")
        member.db_set("status", "Active")
        member.db_set("user", user)
        volunteer = self.create_test_volunteer(member_name=member.name)
        if with_seat_on:
            chapter_doc = frappe.get_doc("Chapter", with_seat_on.name)
            chapter_doc.append(
                "board_members",
                {"volunteer": volunteer.name, "chapter_role": LEVEL_ROLE["Basic"], "from_date": "2025-01-01", "is_active": 1},
            )
            chapter_doc.save(ignore_permissions=True)
        return user, volunteer.name

    def _create_role_user(self, role):
        return self.create_test_user(f"board-rule-{frappe.generate_hash(length=6)}0@example.com", roles=[role]).name

    def _raise_victim_route(self, chapter, victim):
        victim_row = self._rows(chapter.name, victim.volunteer, active=1)[0]

        def raise_other():
            doc = self._sent_doc(chapter.name)
            for row in doc["board_members"]:
                if row["name"] == victim_row.name:
                    row["chapter_role"] = LEVEL_ROLE["Financial"]
            self._client_save(doc)

        return raise_other, lambda: bool(self._rows(chapter.name, victim.volunteer, LEVEL_ROLE["Financial"], 1))

    def _seat_self_route(self, chapter, volunteer, level="Basic"):
        def seat_self():
            doc = self._sent_doc(chapter.name)
            doc["board_members"].append(
                {
                    "doctype": "Chapter Board Member",
                    "volunteer": volunteer,
                    "chapter_role": LEVEL_ROLE[level],
                    "from_date": "2025-01-01",
                    "is_active": 1,
                }
            )
            self._client_save(doc)

        return seat_self, lambda: bool(self._rows(chapter.name, volunteer, LEVEL_ROLE[level], 1))

    def test_staff_without_a_seat_edits_an_ordinary_table_and_may_seat_itself(self):
        staff, own_volunteer = self._create_staff_user()
        raise_other, raised = self._raise_victim_route(self.ordinary, self.seat["ord victim"])
        seat_self, seated = self._seat_self_route(self.ordinary, own_volunteer)
        self._assert_board_write_allowed("staff raises a colleague", staff, raise_other, raised)
        self._assert_board_write_allowed("staff seats itself (ordinary chapter)", staff, seat_self, seated)

    def test_staff_with_a_basic_seat_may_raise_itself_on_an_ordinary_chapter(self):
        staff, own_volunteer = self._create_staff_user(with_seat_on=self.ordinary)
        seat_self, seated = self._seat_self_route(self.ordinary, own_volunteer, "Admin")
        self._assert_board_write_allowed("staff with a Basic seat adds itself as Admin", staff, seat_self, seated)

    def test_the_staff_role_alone_never_suffices_on_the_national_chapter(self):
        staff, own_volunteer = self._create_staff_user()
        raise_other, raised = self._raise_victim_route(self.national, self.seat["nat victim"])
        seat_self, seated = self._seat_self_route(self.national, own_volunteer)
        self._assert_board_write_refused("staff (no seat) raises a national colleague", staff, raise_other, raised)
        self._assert_board_write_refused("staff (no seat) seats itself nationally", staff, seat_self, seated)

    def _create_profiled_administrator(self):
        """Verenigingen Administrator profile (what the API security framework reads) plus System Manager,
        which the national chapter's existing access guard also asks for."""
        user = self._create_role_user("Verenigingen Administrator")
        doc = frappe.get_doc("User", user)
        doc.role_profile_name = "Verenigingen Administrator"
        doc.save(ignore_permissions=True)
        doc.add_roles("System Manager", "Verenigingen Administrator")
        frappe.clear_cache(user=user)
        self.assertTrue({"System Manager", "Verenigingen Administrator"} <= set(frappe.get_roles(user)))
        return user

    def test_administrators_edit_every_table(self):
        ordinary_admin = self._create_role_user("Verenigingen Administrator")
        both_roles = self._create_profiled_administrator()
        for label, user, chapter, victim in (
            ("ordinary", ordinary_admin, self.ordinary, self.seat["ord victim"]),
            ("national", both_roles, self.national, self.seat["nat victim"]),
        ):
            route, effect = self._raise_victim_route(chapter, victim)
            self._assert_board_write_allowed(f"administrator raises a {label} seat", user, route, effect, then_withdrawal_error=True)

    def test_the_national_setting_cannot_be_repointed_by_the_staff_or_finance_roles(self):
        """Control for the national rule: changing which chapter is national is not a way around it."""
        user = self._create_role_user("Verenigingen Financial Manager")
        frappe.get_doc("User", user).add_roles("Verenigingen Staff")

        def repoint():
            settings = frappe.get_doc("Verenigingen Settings")
            settings.national_board_chapter = self.ordinary.name
            settings.save()

        self._assert_board_write_refused(
            "Financial Manager + Staff repoints the national chapter",
            user,
            repoint,
            lambda: frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter") == self.ordinary.name,
        )

    def test_a_basic_seat_may_still_edit_unrelated_fields(self):
        seat = self.seat["ord Basic"]

        def edit_introduction():
            doc = self._sent_doc(self.ordinary.name)
            doc["introduction"] = "A new introduction"
            self._client_save(doc)

        self._assert_board_write_allowed(
            "unchanged table sent back with a new introduction",
            seat.user,
            edit_introduction,
            lambda: frappe.db.get_value("Chapter", self.ordinary.name, "introduction") == "A new introduction",
        )

    def _step_down_route(self, chapter, seat, also_raise_to=None):
        row = self._rows(chapter.name, seat.volunteer, LEVEL_ROLE[seat.level], 1)[0]

        def step_down():
            doc = self._sent_doc(chapter.name)
            for sent in doc["board_members"]:
                if sent["name"] == row.name:
                    sent["is_active"], sent["to_date"] = 0, frappe.utils.today()
                    if also_raise_to:
                        sent["chapter_role"] = LEVEL_ROLE[also_raise_to]
            self._client_save(doc)

        return step_down, lambda: not self._rows(chapter.name, seat.volunteer, LEVEL_ROLE[seat.level], 1)

    def test_every_level_may_end_its_own_seat_on_every_chapter(self):
        for prefix, chapter in (("ord", self.ordinary), ("nat", self.national)):
            for level in ("Basic", "Financial"):
                seat = self.seat[f"{prefix} {level}"]
                seat.level = level
                route, effect = self._step_down_route(chapter, seat)
                self._assert_board_write_allowed(f"{prefix} {level} ends its own seat", seat.user, route, effect, then_withdrawal_error=True)

    def test_ending_ones_own_seat_does_not_carry_a_raise_along(self):
        for prefix, chapter in (("ord", self.ordinary), ("nat", self.national)):
            seat = self.seat[f"{prefix} Basic"]
            seat.level = "Basic"
            route, _effect = self._step_down_route(chapter, seat, also_raise_to="Admin")
            self._assert_board_write_refused(
                f"{prefix} Basic ends its seat and raises it in one save",
                seat.user,
                route,
                lambda c=chapter, s=seat: bool(self._rows(c.name, s.volunteer, LEVEL_ROLE["Admin"])),
            )

    def test_the_roster_takes_direct_adds_from_admin_seats_only(self):
        newcomer = self.create_test_member(first_name="Roster", last_name="Newcomer", birth_date="1990-01-01")

        def add_to_roster():
            doc = self._sent_doc(self.ordinary.name)
            doc["members"].append({"doctype": "Chapter Member", "member": newcomer.name, "enabled": 1, "status": "Active"})
            self._client_save(doc)

        effect = lambda: bool(  # noqa: E731
            frappe.get_all("Chapter Member", {"parent": self.ordinary.name, "member": newcomer.name})
        )
        for level in ("Basic", "Financial"):
            self._assert_board_write_refused(f"{level} seat adds to the roster", self.seat[f"ord {level}"].user, add_to_roster, effect)
        self._assert_board_write_allowed("Admin seat adds to the roster", self.seat["ord Admin"].user, add_to_roster, effect)

    def test_a_basic_seat_still_approves_a_pending_join_request(self):
        pending = self.create_test_member(first_name="Pending", last_name="Joiner", birth_date="1991-01-01")
        pending.db_set("status", "Active")
        frappe.get_doc("Chapter", self.ordinary.name).member_manager.add_member(pending.name, enabled=False)
        frappe.db.set_value(
            "Chapter Member", {"parent": self.ordinary.name, "member": pending.name}, "status", "Pending"
        )

        def approve():
            doc = frappe.get_doc("Chapter", self.ordinary.name)
            doc.member_manager.approve_member_request(pending.name, self.seat["ord Basic"].user)

        self._assert_board_write_allowed(
            "Basic seat approves a join request",
            self.seat["ord Basic"].user,
            approve,
            lambda: frappe.db.get_value(
                "Chapter Member", {"parent": self.ordinary.name, "member": pending.name}, "status"
            )
            == "Active",
        )

    def test_the_refusal_says_who_may_do_it(self):
        frappe.clear_messages()
        seat = self.seat["ord Basic"]
        _label, route, _effect = self._routes_for_own_seat("ord Basic", self.ordinary, "Admin")[0]
        self._check_refusal_as_user(seat.user, route, "Admin-level seat on this chapter, or staff")
        nat_seat = self.seat["nat Basic"]
        _label, nat_route, _effect = self._routes_for_own_seat("nat Basic", self.national, "Admin")[0]
        self._check_refusal_as_user(nat_seat.user, nat_route, "Admin-level seat on this chapter, or an administrator")

    def _check_refusal_as_user(self, user, route, expected):
        frappe.set_user(user)
        try:
            with self.assertRaises(frappe.PermissionError) as ctx:
                route()
        finally:
            frappe.set_user("Administrator")
        self.assertIn(expected, str(ctx.exception))

    # ---- the audit record ----------------------------------------------------------------------

    def _call_as_user(self, user, route):
        frappe.set_user(user)
        try:
            return route()
        finally:
            frappe.set_user("Administrator")

    def _audit_event_names(self, chapter):
        return {event.name for event in self._audit_events(chapter)}

    def _audit_events(self, chapter, known=()):
        """Seat-change records for ``chapter`` that are not in ``known``, oldest first, ``details`` parsed."""
        rows = frappe.get_all(
            "API Audit Log",
            filters={"event_type": "data_modification"},
            fields=["name", "user", "severity", "timestamp", "details"],
            order_by="creation asc, name asc",
        )
        out = []
        for row in rows:
            details = json.loads(row.details or "{}")
            if (
                row.name not in known
                and details.get("operation") == "board_seat_change"
                and details.get("chapter") == chapter
            ):
                out.append(frappe._dict(row, details=frappe._dict(details)))
        return out

    def _audit_routes(self, chapter, victim):
        """Every route to a seat the actor may take, with (old role, new role, old active, new active)."""
        from frappe.client import delete, insert, set_value
        from frappe.handler import run_doc_method

        basic, financial = LEVEL_ROLE["Basic"], LEVEL_ROLE["Financial"]
        row = self._rows(chapter.name, victim.volunteer, active=1)[0]

        def table_edit(change):
            def route():
                doc = self._sent_doc(chapter.name)
                change(doc)
                self._client_save(doc)

            return route

        def add_row(doc):
            doc["board_members"].append(
                {
                    "doctype": "Chapter Board Member",
                    "volunteer": victim.volunteer,
                    "chapter_role": financial,
                    "from_date": "2025-01-01",
                    "is_active": 1,
                }
            )

        def raise_row(doc):
            for sent in doc["board_members"]:
                if sent["name"] == row.name:
                    sent["chapter_role"] = financial

        def end_row(doc):
            for sent in doc["board_members"]:
                if sent["name"] == row.name:
                    sent["is_active"], sent["to_date"] = 0, frappe.utils.today()

        def standalone_save():
            doc = frappe.get_doc("Chapter Board Member", row.name)
            doc.chapter_role = financial
            doc.save()

        def method(name, **args):
            return lambda: run_doc_method(name, dt="Chapter", dn=chapter.name, args=json.dumps(args))

        child = {
            "doctype": "Chapter Board Member",
            "parent": chapter.name,
            "parenttype": "Chapter",
            "parentfield": "board_members",
            "volunteer": victim.volunteer,
            "chapter_role": financial,
            "from_date": "2025-01-01",
            "is_active": 1,
        }
        return [
            ("save: add a row", table_edit(add_row), (None, financial, None, 1)),
            ("save: change a role", table_edit(raise_row), (basic, financial, 1, 1)),
            ("save: end a seat", table_edit(end_row), (basic, basic, 1, 0)),
            ("client.set_value on the row", lambda: set_value("Chapter Board Member", row.name, "chapter_role", financial), (basic, financial, 1, 1)),
            ("client.insert of a child row", lambda: insert(dict(child)), (None, financial, None, 1)),
            ("client.delete of the row", lambda: delete("Chapter Board Member", row.name), (basic, None, 1, None)),
            ("doc method add_board_member", method("add_board_member", volunteer=victim.volunteer, role=financial), (None, financial, None, 1)),
            ("doc method remove_board_member", method("remove_board_member", volunteer=victim.volunteer), (basic, basic, 1, 0)),
            ("standalone row save", standalone_save, (basic, financial, 1, 1)),
        ]

    def test_every_route_to_a_seat_leaves_one_audit_record(self):
        for prefix, chapter in (("ord", self.ordinary), ("nat", self.national)):
            seat_actor, victim = self.seat[f"{prefix} Admin"].user, self.seat[f"{prefix} victim"]
            admin_actor = self._create_profiled_administrator()
            for label, route, (old_role, new_role, old_active, new_active) in self._audit_routes(chapter, victim):
                # The doc methods are gated to administrators by the API security framework, not by a seat.
                actor = frappe._dict(user=admin_actor if label.startswith("doc method") else seat_actor)
                frappe.db.savepoint("board_rule_audit")
                known = self._audit_event_names(chapter.name)
                try:
                    self._call_as_user(actor.user, route)
                except Exception as exc:
                    # On the national chapter ending the victim's seat stops in on_update (the national profile
                    # keeps the role, same as on develop): the request aborts and the record goes with it.
                    if not (prefix == "nat" and type(exc).__name__ == "BoardAccessWithdrawalError"):
                        raise
                    frappe.db.rollback(save_point="board_rule_audit")
                    continue
                rows = self._audit_events(chapter.name, known)
                frappe.db.rollback(save_point="board_rule_audit")
                frappe.clear_cache()
                self.assertEqual(len(rows), 1, f"{prefix}: {label}: one record per changed seat, got {len(rows)}")
                event = rows[0]
                where = f"{prefix}: {label}"
                self.assertEqual(event.user, actor.user, where)
                self.assertEqual(event.details.volunteer, victim.volunteer, where)
                self.assertEqual(event.severity, "critical", where)
                self.assertTrue(event.timestamp, where)
                self._assert_seat_side(where, event.details.old, old_role, old_active)
                self._assert_seat_side(where, event.details.new, new_role, new_active)

    def _assert_seat_side(self, where, seat, role, active):
        if role is None:
            self.assertIsNone(seat, f"{where}: no seat expected on this side")
            return
        self.assertEqual((seat["chapter_role"], seat["is_active"]), (role, active), where)

    def test_a_save_that_changes_no_seat_leaves_no_record(self):
        def edit_introduction():
            doc = self._sent_doc(self.ordinary.name)
            doc["introduction"] = "Changed text only"
            self._client_save(doc)

        admin = self.seat["ord Admin"].user
        frappe.db.savepoint("board_rule_audit")
        known = self._audit_event_names(self.ordinary.name)
        self._call_as_user(admin, edit_introduction)
        rows = self._audit_events(self.ordinary.name, known)
        frappe.db.rollback(save_point="board_rule_audit")
        self.assertEqual(rows, [])

    def test_a_system_change_is_recorded_under_its_own_user(self):
        victim = self.seat["ord victim"]
        doc = frappe.get_doc("Chapter", self.ordinary.name)
        frappe.db.savepoint("board_rule_audit")
        known = self._audit_event_names(self.ordinary.name)
        for row in doc.board_members:
            if row.volunteer == victim.volunteer:
                row.is_active, row.to_date = 0, frappe.utils.today()
        doc.save()
        rows = self._audit_events(self.ordinary.name, known)
        frappe.db.rollback(save_point="board_rule_audit")
        self.assertEqual([r.user for r in rows], ["Administrator"])

    def test_the_audit_record_outlives_what_staff_and_seats_can_do(self):
        """Control for the record's persistence: those who may change a seat cannot delete the record,
        and its severity carries the longest retention of the cleanup job."""
        from verenigingen.utils.security.audit_logging import SEPAAuditLogger
        from verenigingen.utils.security.types import AuditSeverity

        staff, _volunteer = self._create_staff_user()
        for who in (staff, self.seat["ord Admin"].user, self.seat["nat Admin"].user):
            self.assertFalse(frappe.has_permission("API Audit Log", "delete", user=who), who)
            self.assertFalse(frappe.has_permission("Version", "delete", user=who), who)
        self.assertGreaterEqual(SEPAAuditLogger.RETENTION_POLICIES[AuditSeverity.CRITICAL], 2555)

    def test_deleting_a_chapter_records_the_seats_that_go_with_it(self):
        chapter = self.create_test_chapter()
        seat = self.create_test_board_member(chapter.name, permissions_level="Basic")
        staff, _volunteer = self._create_staff_user()
        frappe.db.savepoint("board_rule_audit")
        # Frappe refuses to delete a chapter that a Member or Volunteer history row still names; the
        # seat itself is what is under test.
        frappe.db.set_value("Member", seat.member, {"current_chapter": None, "previous_chapter": None})
        frappe.db.delete("Chapter Membership History", {"chapter_name": chapter.name})
        frappe.db.delete("Volunteer Assignment", {"reference_doctype": "Chapter", "reference_name": chapter.name})
        known = self._audit_event_names(chapter.name)
        frappe.set_user(staff)
        try:
            frappe.delete_doc("Chapter", chapter.name)
        finally:
            frappe.set_user("Administrator")
        rows = self._audit_events(chapter.name, known)
        frappe.db.rollback(save_point="board_rule_audit")
        self.assertEqual([(r.user, r.details.volunteer, r.details.new) for r in rows], [(staff, seat.volunteer, None)])

    # ---- server flows that change seats in someone else's session --------------------------------

    REFUSAL_SENTENCE = "Admin-level seat on this chapter"

    def _flow_outcome_as_staff(self, flow, check=lambda: None):
        """Run ``flow`` in a Staff session; return everything it reported as one text, and ``check()``'s value
        read before the rollback."""
        staff, _volunteer = self._create_staff_user()
        frappe.db.savepoint("board_rule_flow")
        frappe.set_user(staff)
        try:
            reported = flow()
        except Exception as exc:  # the flow's own refusal is what is asserted on
            reported = f"{type(exc).__name__}: {exc}"
        finally:
            frappe.set_user("Administrator")
        observed = check()
        frappe.db.rollback(save_point="board_rule_flow")
        return str(reported), observed

    def test_a_termination_run_by_staff_ends_a_national_seat_without_an_admin_seat(self):
        from verenigingen.services.termination.termination_integration import end_board_positions_safe

        victim = self.seat["nat victim"]
        failures = []
        report, _ = self._flow_outcome_as_staff(
            lambda: (end_board_positions_safe(victim.member, frappe.utils.today(), "board rule test", failures), failures)
        )
        # The termination reports a refused save as "permission denied saving the chapter", not with the sentence.
        self.assertNotIn("permission denied", report)
        self.assertNotIn(self.REFUSAL_SENTENCE, report)

    def test_a_reassignment_run_by_staff_ends_a_national_seat_without_an_admin_seat(self):
        from verenigingen.services.chapter.chapter_assignment_service import get_chapter_assignment_service

        victim = self.seat["nat victim"]
        report, _ = self._flow_outcome_as_staff(
            lambda: get_chapter_assignment_service()._cleanup_board_memberships(victim.member, "board rule test")
        )
        self.assertNotIn(self.REFUSAL_SENTENCE, report)

    def test_the_mijnrood_sync_run_in_a_staff_session_seats_and_ends_national_seats(self):
        from verenigingen.mijnrood_sync.services.event_application.volunteer_sync_service import (
            MijnRoodVolunteerSyncService,
        )

        victim = self.seat["nat victim"]
        division = 424242
        frappe.db.set_value("Chapter", self.national.name, "mijnrood_division_id", division)
        newcomer = self.create_test_member(first_name="Sync", last_name="Newcomer", birth_date="1992-01-01")
        newcomer_volunteer = self.create_test_volunteer(member_name=newcomer.name)
        service = MijnRoodVolunteerSyncService()
        added, seated = self._flow_outcome_as_staff(
            lambda: service._ensure_chapter_board_membership(newcomer.name, division, LEVEL_ROLE["Basic"]),
            lambda: bool(self._rows(self.national.name, newcomer_volunteer.name, active=1)),
        )
        self.assertNotIn(self.REFUSAL_SENTENCE, added)
        self.assertTrue(seated, added)
        ended, _ = self._flow_outcome_as_staff(lambda: service._end_chapter_board_membership(victim.member, division))
        self.assertNotIn(self.REFUSAL_SENTENCE, ended)
