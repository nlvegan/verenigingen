"""Actors and routes shared by the board table rule tests (test_board_table_write_rule*.py).

Who may change a chapter's board table, driven through the real routes as real users.

Each attempt runs as the seat's own User through frappe.client / the doc-method handler and is rolled
back to a savepoint; the verdict is the exception (PermissionError) AND the stored rows afterwards.
Seats are seated by the test factory (stored rows + role profile); the national chapter's seats get
the national profile through sync_user_role_profile, so they really hold Verenigingen Staff.
"""

import json
import os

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


class BoardRuleCase(EnhancedTestCase):
    """Actors and routes shared by the test classes below."""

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
        seat = self.create_test_board_member(
            chapter.name, permissions_level="Basic" if level in ("victim", "plain") else level
        )
        if chapter is self.national and level != "plain":
            sync_user_role_profile(seat.user)
        if level == "plain":
            self._strip_board_access(seat)
            self._add_second_seat(seat, chapter)
        if key.endswith("Basic"):
            self._create_ended_financial_row(seat, chapter)
        return seat

    def _strip_board_access(self, seat):
        """A seat holder with no board role or profile on the User: ending its seat has no access to withdraw.

        Ending the last seat of a holder whose national profile keeps the board role stops in on_update
        (BoardAccessWithdrawalError); that is a separate matter, and a flow or route under test must not
        depend on it."""
        user = frappe.get_doc("User", seat.user)
        user.role_profile_name = None
        user.set("roles", [{"role": "Verenigingen Member"}])
        user.save()

    def _add_second_seat(self, seat, chapter):
        """A second live seat, so that ending one of the two leaves the holder seated (no access to withdraw)."""
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        chapter_doc.append(
            "board_members",
            {
                "volunteer": seat.volunteer,
                "chapter_role": LEVEL_ROLE["Basic"],
                "from_date": "2025-02-01",
                "is_active": 1,
            },
        )
        chapter_doc.save()

    def run_cases(self):
        """Run every ``case_*`` method in this one test, each as its own ``subTest``."""
        only = [part for part in os.environ.get("BOARD_RULE_CASES", "").split(",") if part]
        names = [n for n in sorted(dir(self)) if n.startswith("case_") and (not only or any(p in n for p in only))]
        self.assertTrue(names, f"no case matches BOARD_RULE_CASES={only!r}")
        for name in names:
            with self.subTest(case=name):
                getattr(self, name)()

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
        error = self.last_refusal = None
        frappe.set_user(user)
        try:
            route()
        except frappe.PermissionError as exc:
            error = "PermissionError"
            self.last_refusal = str(exc)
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

    def _create_profiled_administrator(self):
        """Verenigingen Administrator profile (what the API security framework reads for doc methods),
        which bundles System Manager."""
        user = self._create_role_user("Verenigingen Administrator")
        doc = frappe.get_doc("User", user)
        doc.role_profile_name = "Verenigingen Administrator"
        doc.save(ignore_permissions=True)
        doc.add_roles("System Manager", "Verenigingen Administrator")
        frappe.clear_cache(user=user)
        self.assertTrue({"System Manager", "Verenigingen Administrator"} <= set(frappe.get_roles(user)))
        return user

    def _create_plain_administrator(self):
        """The Verenigingen Administrator role and nothing else (no System Manager, no profile)."""
        user = self._create_role_user("Verenigingen Administrator")
        roles = set(frappe.get_roles(user))
        self.assertIn("Verenigingen Administrator", roles)
        self.assertNotIn("System Manager", roles, "control: the user is a plain Verenigingen Administrator")
        return user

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

    def _assert_seat_side(self, where, seat, role, active):
        if role is None:
            self.assertIsNone(seat, f"{where}: no seat expected on this side")
            return
        self.assertEqual((seat["chapter_role"], seat["is_active"]), (role, active), where)

    REFUSAL_SENTENCE = "Admin-level seat on this chapter"
    # What ending the last seat of a national holder stops on today, after the rule has been passed
    # (a separate matter, not under test here): a flow that reaches it was not refused by the rule.
    WITHDRAWAL_SENTENCE = "access was not withdrawn"

    def _flow_outcome_as_staff(self, flow, check=lambda: None, user=None):
        """Run ``flow`` in a Staff session; return everything it reported (its result or exception, and the Error
        Log rows it wrote, which is where a swallowed refusal ends up) as one text, and ``check()``'s value
        read before the rollback. ``user`` runs the flow instead of a new Staff user."""
        staff = user or self._create_staff_user()[0]
        logged_before = frappe.get_all("Error Log", pluck="name")
        frappe.db.savepoint("board_rule_flow")
        frappe.set_user(staff)
        try:
            reported = flow()
        except Exception as exc:  # the flow's own refusal is what is asserted on
            reported = f"{type(exc).__name__}: {exc}"
        finally:
            frappe.set_user("Administrator")
        observed = check()
        logged = frappe.get_all(
            "Error Log", {"name": ["not in", logged_before or [""]]}, ["method", "error"]
        )
        reported = "\n".join([str(reported)] + [f"{row.method}: {row.error}" for row in logged])
        frappe.db.rollback(save_point="board_rule_flow")
        return reported, observed
