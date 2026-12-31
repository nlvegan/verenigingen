"""Round 2 of the board table rule: text values, rows of another parent, lapsed seats, stepping down,
system flows and the audit record (see board_table_rule_support)."""

import frappe

from verenigingen.tests.security.board_table_rule_support import LEVEL_ROLE, BoardRuleCase


class TestBoardTableRuleRound2(BoardRuleCase):
    """Text values, rows of another parent, lapsed seats, stepping down, system flows, the audit record."""

    BOARD, ROSTER = "Chapter Board Member", "Chapter Member"

    # ---- values sent as text ------------------------------------------------------------------

    def case_seat_fields_read_text_the_way_frappe_will_store_it(self):
        from verenigingen.services.chapter.board_table_write_rule import _seat_fields

        sent = {
            "volunteer": " ",
            "chapter_role": "",
            "is_active": "0",
            "from_date": "2025-01-01 10:00:00",
            "to_date": " ",
        }
        self.assertEqual(
            _seat_fields(sent),
            {"volunteer": None, "chapter_role": None, "is_active": 0, "from_date": "2025-01-01", "to_date": None},
        )

    def case_ending_a_seat_with_the_text_zero_is_judged_like_the_number(self):
        for prefix, chapter in (("ord", self.ordinary), ("nat", self.national)):
            victim = self.seat[f"{prefix} victim"]
            row = self._rows(chapter.name, victim.volunteer, active=1)[0]
            ended = lambda c=chapter, v=victim: not self._rows(c.name, v.volunteer, active=1)  # noqa: E731

            def end_by_save(chapter=chapter, row=row):
                doc = self._sent_doc(chapter.name)
                for sent in doc["board_members"]:
                    if sent["name"] == row.name:
                        sent["is_active"] = "0"
                self._client_save(doc)

            def end_by_set_value(row=row):
                from frappe.client import set_value

                set_value(self.BOARD, row.name, "is_active", "0")

            for level in ("Basic", "Financial"):
                actor = self.seat[f"{prefix} {level}"].user
                self._assert_board_write_refused(f"{prefix} {level} ends another seat by save", actor, end_by_save, ended)
                self._assert_board_write_refused(
                    f"{prefix} {level} ends another seat by set_value", actor, end_by_set_value, ended
                )
            admin = self.seat[f"{prefix} Admin"].user
            self._assert_board_write_allowed(
                f"{prefix} Admin ends another seat by save", admin, end_by_save, ended, then_withdrawal_error=prefix == "nat"
            )

    # ---- rows that belong to another parent ----------------------------------------------------

    MOVE_SENTENCE = "cannot be moved to another chapter"

    def _roster_row(self, chapter):
        member = self.create_test_member(first_name="Roster", last_name=f"Row{frappe.generate_hash(length=5)}", birth_date="1990-01-01")
        frappe.get_doc("Chapter", chapter.name).member_manager.add_member(member.name, enabled=False)
        return frappe.get_all(self.ROSTER, {"parent": chapter.name, "member": member.name}, pluck="name")[0]

    def _foreign_row(self, table, source):
        if table == "board_members":
            return self._rows(source.name, self.seat["nat victim" if source is self.national else "ord victim"].volunteer, active=1)[0].name
        return self._roster_row(source)

    def _doctype_of(self, table):
        return self.BOARD if table == "board_members" else self.ROSTER

    def _moves_by_chapter_save(self, table, target, row_name):
        def route():
            doc = self._sent_doc(target.name)
            doc[table].append(frappe.get_doc(self._doctype_of(table), row_name).as_dict())
            self._client_save(doc)

        return route, lambda: frappe.db.get_value(self._doctype_of(table), row_name, "parent") == target.name

    def _actor_user(self, actor):
        """"staff" = Staff without a seat, "ord Admin" = a seat, "Administrator" = itself."""
        if actor == "staff":
            return self._create_staff_user()[0]
        return actor if actor == "Administrator" else self.seat[actor].user

    def case_a_chapter_save_cannot_take_over_a_row_of_another_chapter(self):
        for table in ("board_members", "members"):
            for source, target, actors in (
                (self.national, self.ordinary, ("ord Admin", "staff", "Administrator")),
                (self.ordinary, self.national, ("nat Admin", "Administrator")),
            ):
                row_name = self._foreign_row(table, source)
                route, moved = self._moves_by_chapter_save(table, target, row_name)
                for actor in actors:
                    user = self._actor_user(actor)
                    error, observed = self._run_as_user(user, route, moved)
                    self.assertEqual(
                        (error, observed), ("PermissionError", False), f"{table}: {source.name} -> {target.name} as {actor}"
                    )
                    self.assertIn(self.MOVE_SENTENCE, self.last_refusal)

    def case_a_row_saved_on_its_own_cannot_change_its_parent(self):
        cases = (
            (self.BOARD, "board_members", self.national, self.ordinary),
            (self.BOARD, "board_members", self.ordinary, self.national),
            (self.ROSTER, "members", self.national, self.ordinary),
            (self.ROSTER, "members", self.ordinary, self.national),
        )
        for doctype, table, source, target in cases:
            row_name = self._foreign_row(table, source)
            before = frappe.db.get_value(doctype, row_name, ["parent", "parenttype", "parentfield"])
            for label, changed in (
                ("parent", {"parent": target.name}),
                ("parenttype", {"parenttype": "Team"}),
                ("parentfield", {"parentfield": "members" if table == "board_members" else "board_members"}),
            ):
                def route(row_name=row_name, changed=changed, doctype=doctype):
                    row = frappe.get_doc(doctype, row_name)
                    row.update(changed)
                    row.save()

                actor = "Administrator"
                error, observed = self._run_as_user(
                    actor,
                    route,
                    lambda doctype=doctype, row_name=row_name, before=before: frappe.db.get_value(
                        doctype, row_name, ["parent", "parenttype", "parentfield"]
                    )
                    != before,
                )
                self.assertEqual(
                    (error, observed), ("PermissionError", False), f"{doctype} {label} {source.name}->{target.name}"
                )
                self.assertIn(self.MOVE_SENTENCE, self.last_refusal)

    # ---- seats that have lapsed ----------------------------------------------------------------

    def _dated_seat(self, chapter, level, to_date=None):
        """A new seat that began in 2020, so that any end date in the past is after its start."""
        seat = self.create_test_board_member(chapter.name, permissions_level=level)
        frappe.db.set_value(
            self.BOARD,
            {"parent": chapter.name, "volunteer": seat.volunteer},
            {"from_date": "2020-01-01", "to_date": to_date},
        )
        return seat

    def case_an_admin_seat_whose_end_date_has_passed_gives_no_rights(self):
        from frappe.utils import add_days, today

        for prefix, chapter in (("ord", self.ordinary), ("nat", self.national)):
            victim = self.seat[f"{prefix} victim"]
            route, raised = self._raise_victim_route(chapter, victim)
            lapsed = self._dated_seat(chapter, "Admin", add_days(today(), -1))
            self._assert_board_write_refused(f"{prefix}: lapsed Admin seat raises another", lapsed.user, route, raised)
            for to_date in (today(), add_days(today(), 30)):
                live = self._dated_seat(chapter, "Admin", to_date)
                self._assert_board_write_allowed(
                    f"{prefix}: Admin seat ending {to_date} raises another", live.user, route, raised, then_withdrawal_error=True
                )

    # ---- stepping down -------------------------------------------------------------------------

    def _step_down(self, chapter, seat, **sent_changes):
        row = self._rows(chapter.name, seat.volunteer, active=1)[0]

        def route():
            doc = self._sent_doc(chapter.name)
            for sent in doc["board_members"]:
                if sent["name"] == row.name:
                    sent["is_active"] = 0
                    sent.update(sent_changes)
            self._client_save(doc)

        return route, lambda: not self._rows(chapter.name, seat.volunteer, active=1)

    def case_stepping_down_may_only_set_the_end_date_to_today_or_leave_it(self):
        from frappe.utils import add_days, today

        chapter = self.ordinary
        for label, changes, allowed in (
            ("no end date", {"to_date": None}, True),
            ("end date today", {"to_date": today()}, True),
            ("end date untouched", {}, True),
            ("end date in the past", {"to_date": add_days(today(), -400)}, False),
            ("end date far ahead", {"to_date": "2099-01-01"}, False),
        ):
            seat = self._dated_seat(chapter, "Basic")
            route, ended = self._step_down(chapter, seat, **changes)
            check = self._assert_board_write_allowed if allowed else self._assert_board_write_refused
            check(f"step down with {label}", seat.user, route, ended)

    def case_stepping_down_from_a_fixed_term_seat_keeps_its_end_date(self):
        seat = self._dated_seat(self.ordinary, "Basic", "2099-01-01")
        route, ended = self._step_down(self.ordinary, seat)
        self._assert_board_write_allowed("step down, stored end date left as it is", seat.user, route, ended)

    # ---- system flows and a record that cannot be stored ---------------------------------------

    NOT_RECORDED = "Board seat change could not be recorded"
    _logs_before = ()

    def _unstorable_audit(self):
        """The audit logger's storage step fails (nothing is written), as when the table is unreachable."""
        from unittest.mock import patch

        from verenigingen.utils.security.audit_logging import SEPAAuditLogger

        return patch.object(SEPAAuditLogger, "_store_api_audit_event", lambda logger, event: None)

    def _not_recorded_logs(self):
        return frappe.get_all(
            "Error Log",
            filters={"method": ["like", f"%{self.NOT_RECORDED}%"], "name": ["not in", self._logs_before or [""]]},
            fields=["error"],
        )

    def _ended_without_record(self, chapter, victim, flow):
        """Run ``flow`` in a Staff session while the audit record cannot be stored; (ended, error logs)."""
        self.expectErrorLog(self.NOT_RECORDED)
        self._logs_before = frappe.get_all("Error Log", {"method": ["like", f"%{self.NOT_RECORDED}%"]}, pluck="name")
        with self._unstorable_audit():
            _reported, seen = self._flow_outcome_as_staff(
                flow,
                lambda: (not self._rows(chapter.name, victim.volunteer, active=1), self._not_recorded_logs()),
            )
        return seen

    def _assert_logged_with_particulars(self, logs, chapter, victim):
        self.assertEqual(len(logs), 1, logs)
        for part in (chapter.name, victim.volunteer, '"old"', '"new"', '"is_active": 1'):
            self.assertIn(part, logs[0].error)

    def case_a_termination_ends_the_seat_even_when_its_record_cannot_be_stored(self):
        from verenigingen.services.termination.termination_integration import end_board_positions_safe

        for chapter, key in ((self.ordinary, "ord victim"),):
            victim, failures = self.seat[key], []
            ended, logs = self._ended_without_record(
                chapter,
                victim,
                lambda v=victim, f=failures: end_board_positions_safe(v.member, frappe.utils.today(), "board rule test", f),
            )
            self.assertEqual(failures, [], key)
            self.assertTrue(ended, key)
            self._assert_logged_with_particulars(logs, chapter, victim)

    def case_a_reassignment_ends_the_seat_even_when_its_record_cannot_be_stored(self):
        from verenigingen.services.chapter.chapter_assignment_service import get_chapter_assignment_service

        victim = self.seat["ord victim"]
        ended, logs = self._ended_without_record(
            self.ordinary,
            victim,
            lambda: get_chapter_assignment_service()._cleanup_board_memberships(victim.member, "board rule test"),
        )
        self.assertTrue(ended)
        self._assert_logged_with_particulars(logs, self.ordinary, victim)

    def case_a_mijnrood_end_of_a_national_seat_goes_on_when_its_record_cannot_be_stored(self):
        from verenigingen.mijnrood_sync.services.event_application.volunteer_sync_service import (
            MijnRoodVolunteerSyncService,
        )

        victim, division = self.seat["nat victim"], 424243
        frappe.db.set_value("Chapter", self.national.name, "mijnrood_division_id", division)
        ended, logs = self._ended_without_record(
            self.national,
            victim,
            lambda: MijnRoodVolunteerSyncService()._end_chapter_board_membership(victim.member, division),
        )
        self.assertTrue(ended)
        self._assert_logged_with_particulars(logs, self.national, victim)

    def case_outside_a_system_flow_an_unrecordable_change_is_refused(self):
        victim = self.seat["ord victim"]
        route, ended = self._step_down_of_another(self.ordinary, victim)
        frappe.db.savepoint("board_rule_unrecorded")
        with self._unstorable_audit(), self.assertRaises(frappe.ValidationError) as refused:
            self._call_as_user(self.seat["ord Admin"].user, route)
        # The refusal is raised after the row was written; the request's rollback is what undoes it.
        frappe.db.rollback(save_point="board_rule_unrecorded")
        self.assertIn("could not be recorded", str(refused.exception))
        self.assertFalse(ended(), "the seat is still active after the refused save")

    def _step_down_of_another(self, chapter, victim):
        row = self._rows(chapter.name, victim.volunteer, active=1)[0]

        def route():
            doc = self._sent_doc(chapter.name)
            for sent in doc["board_members"]:
                if sent["name"] == row.name:
                    sent["is_active"], sent["to_date"] = 0, frappe.utils.today()
            self._client_save(doc)

        return route, lambda: not self._rows(chapter.name, victim.volunteer, active=1)

    # ---- what the record carries -----------------------------------------------------------------

    def case_a_seat_record_does_not_carry_the_session_id(self):
        from verenigingen.utils.security.audit_logging import get_audit_logger

        victim = self.seat["ord victim"]
        route, _ended = self._step_down_of_another(self.ordinary, victim)
        frappe.db.savepoint("board_rule_record")
        known = self._audit_event_names(self.ordinary.name)
        self._call_as_user(self.seat["ord Admin"].user, route)
        seat_record = self._audit_events(self.ordinary.name, known)[0]
        other_id = get_audit_logger().log_event("data_modification", "info", details={"operation": "other"})
        session_ids = frappe.db.get_value("API Audit Log", seat_record.name, "session_id"), frappe.db.get_value(
            "API Audit Log", {"event_id": other_id}, "session_id"
        )
        frappe.db.rollback(save_point="board_rule_record")
        self.assertFalse(session_ids[0], "the seat record keeps no session id")
        self.assertTrue(session_ids[1], "control: an ordinary audit event still carries it")

    # ---- the board manager's own save --------------------------------------------------------------

    def case_the_board_managers_save_refuses_a_seat_that_may_not_change_the_table(self):
        seat = self.seat["ord Basic"]
        row = self._rows(self.ordinary.name, seat.volunteer, active=1)[0]

        def raise_own_role_through_the_manager():
            chapter_doc = frappe.get_doc("Chapter", self.ordinary.name)
            for board_row in chapter_doc.board_members:
                if board_row.name == row.name:
                    board_row.chapter_role = LEVEL_ROLE["Admin"]
            chapter_doc.board_manager._save_chapter_with_board_changes("board rule test")

        error, observed = self._run_as_user(
            seat.user,
            raise_own_role_through_the_manager,
            lambda: bool(self._rows(self.ordinary.name, seat.volunteer, LEVEL_ROLE["Admin"], 1)),
        )
        self.assertEqual((error, observed), ("PermissionError", False))

    def test_round_two_of_the_board_table_rule_in_every_case(self):
        """Every ``case_*`` above, in one transaction: the actors (a User, Member and Volunteer per seat) are
        built once instead of once per case. A case is still one named check (``subTest``); set
        BOARD_RULE_CASES to comma-separated substrings to run only the matching ones."""
        self.run_cases()

    # ---- a Verenigingen Administrator on the national chapter ----------------------------------------

    def case_a_plain_administrator_edits_the_national_chapter_and_its_board_and_it_is_recorded(self):
        plain = self._create_plain_administrator()
        victim = self.seat["nat plain"]
        row = self._rows(self.national.name, victim.volunteer, active=1)[0]
        financial = LEVEL_ROLE["Financial"]

        def edit_form():
            doc = self._sent_doc(self.national.name)
            doc["introduction"] = "Edited by an administrator"
            for sent in doc["board_members"]:
                if sent["name"] == row.name:
                    sent["chapter_role"] = financial
            self._client_save(doc)

        def edit_single_row():
            from frappe.client import set_value

            set_value("Chapter Board Member", row.name, "chapter_role", financial)

        for label, route in (("the form", edit_form), ("a single row", edit_single_row)):
            frappe.db.savepoint("board_rule_national")
            known = self._audit_event_names(self.national.name)
            self._call_as_user(plain, route)
            stored = frappe.db.get_value(self.BOARD, row.name, "chapter_role")
            introduction = frappe.db.get_value("Chapter", self.national.name, "introduction")
            records = self._audit_events(self.national.name, known)
            frappe.db.rollback(save_point="board_rule_national")
            frappe.clear_cache()
            self.assertEqual(stored, financial, label)
            if route is edit_form:
                self.assertEqual(introduction, "Edited by an administrator")
            self.assertEqual([r.user for r in records], [plain], f"{label}: one record, under the administrator")
            self.assertEqual(
                (records[0].details.old["chapter_role"], records[0].details.new["chapter_role"]),
                (LEVEL_ROLE["Basic"], financial),
            )
            for control, user in (("Staff alone", self._actor_user("staff")), ("a Basic national seat", self.seat["nat Basic"].user)):
                self._assert_board_write_refused(
                    f"{control} through {label}",
                    user,
                    route,
                    lambda: frappe.db.get_value(self.BOARD, row.name, "chapter_role") == financial,
                )

    # ---- a roster row given to another person, or switched on again -------------------------------------

    def _live_roster_row(self, chapter, status="Active", enabled=1):
        """A roster row of a fresh member, stored with the given ``enabled``/``status``; (row name, member)."""
        member = self.create_test_member(
            first_name="Roster", last_name=f"Live{frappe.generate_hash(length=5)}", birth_date="1990-01-01"
        )
        frappe.get_doc("Chapter", chapter.name).member_manager.add_member(member.name, enabled=False)
        name = frappe.get_all(self.ROSTER, {"parent": chapter.name, "member": member.name}, pluck="name")[0]
        frappe.db.set_value(self.ROSTER, name, {"enabled": enabled, "status": status})
        return name, member

    def _roster_edit_routes(self, chapter, row_name, change):
        """The ways to change a stored roster row: a Chapter save, client.set_value, a row saved on its own."""

        def by_chapter_save():
            doc = self._sent_doc(chapter.name)
            for sent in doc["members"]:
                if sent["name"] == row_name:
                    sent.update(change)
            self._client_save(doc)

        def by_set_value():
            from frappe.client import set_value

            set_value(self.ROSTER, row_name, change)

        def by_row_save():
            row = frappe.get_doc(self.ROSTER, row_name)
            row.update(change)
            row.save()

        return (("chapter save", by_chapter_save), ("client.set_value", by_set_value), ("row save", by_row_save))

    def case_giving_a_roster_row_to_another_member_is_a_roster_add(self):
        """Ordinary chapter: national seats hold Staff through their profile, and Staff may add to any roster."""
        chapter = self.ordinary
        row_name, _owner = self._live_roster_row(chapter)
        other = self.create_test_member(first_name="Other", last_name="Person", birth_date="1993-03-03")
        effect = lambda: frappe.db.get_value(self.ROSTER, row_name, "member") == other.name  # noqa: E731
        for label, route in self._roster_edit_routes(chapter, row_name, {"member": other.name}):
            for level in ("Basic", "Financial"):
                self._assert_board_write_refused(
                    f"{level}: {label} gives the row to another member", self.seat[f"ord {level}"].user, route, effect
                )
            for who, user in (("Admin seat", self.seat["ord Admin"].user), ("staff", self._actor_user("staff"))):
                self._assert_board_write_allowed(f"{who}: {label} gives the row to another member", user, route, effect)

    def case_switching_a_disabled_roster_row_on_is_a_roster_add(self):
        row_name, _member = self._live_roster_row(self.ordinary, status="Active", enabled=0)
        effect = lambda: bool(frappe.db.get_value(self.ROSTER, row_name, "enabled"))  # noqa: E731
        for change in ({"enabled": 1}, {"enabled": 1, "status": "Pending"}):
            for label, route in self._roster_edit_routes(self.ordinary, row_name, change):
                for level in ("Basic", "Financial"):
                    self._assert_board_write_refused(
                        f"{level}: {label} switches a disabled row on {change}",
                        self.seat[f"ord {level}"].user,
                        route,
                        effect,
                    )
                self._assert_board_write_allowed(
                    f"Admin: {label} switches a disabled row on {change}", self.seat["ord Admin"].user, route, effect
                )

    def case_a_roster_row_edit_that_is_not_an_add_is_not_refused(self):
        """Controls: leaving a row as it is, switching it off, and approving a pending row are not adds."""
        live, _m = self._live_roster_row(self.ordinary)
        pending, _m2 = self._live_roster_row(self.ordinary, status="Pending", enabled=1)
        basic = self.seat["ord Basic"].user
        for label, route in self._roster_edit_routes(self.ordinary, live, {"leave_reason": "moved away"}):
            self._assert_board_write_allowed(
                f"Basic: {label} edits a text field of a live row",
                basic,
                route,
                lambda: frappe.db.get_value(self.ROSTER, live, "leave_reason") == "moved away",
            )
        for label, route in self._roster_edit_routes(self.ordinary, live, {"enabled": 0}):
            self._assert_board_write_allowed(
                f"Basic: {label} switches a live row off",
                basic,
                route,
                lambda: not frappe.db.get_value(self.ROSTER, live, "enabled"),
            )
        for label, route in self._roster_edit_routes(self.ordinary, pending, {"status": "Active"}):
            self._assert_board_write_allowed(
                f"Basic: {label} approves a pending row",
                basic,
                route,
                lambda: frappe.db.get_value(self.ROSTER, pending, "status") == "Active",
            )

    # ---- the flows that switch a roster row on keep working -----------------------------------------------

    def case_adding_a_member_back_to_the_roster_through_the_service_is_not_refused(self):
        row_name, member = self._live_roster_row(self.ordinary, status="Active", enabled=0)
        frappe.db.set_value("Member", member.name, "status", "Active")

        def add_again():
            frappe.get_doc("Chapter", self.ordinary.name).member_manager.add_member(member.name)

        self._assert_board_write_allowed(
            "service add_member re-enables a left member",
            self.seat["ord Basic"].user,
            add_again,
            lambda: bool(frappe.db.get_value(self.ROSTER, row_name, "enabled")),
        )

    def case_a_member_asking_to_rejoin_switches_their_own_row_to_pending(self):
        row_name, member = self._live_roster_row(self.ordinary, status="Active", enabled=0)
        frappe.db.set_value("Member", member.name, "status", "Active")
        user = self._create_role_user("Verenigingen Member")
        frappe.db.set_value("Member", member.name, "user", user)

        def rejoin():
            frappe.get_doc("Chapter", self.ordinary.name).member_manager.request_to_join(
                member.name, acting_as_member=True
            )

        self._assert_board_write_allowed(
            "a member's own rejoin request",
            user,
            rejoin,
            lambda: frappe.db.get_value(self.ROSTER, row_name, ["enabled", "status"]) == (1, "Pending"),
        )

    def case_a_seat_approves_a_join_request_and_an_application_is_activated(self):
        from verenigingen.services.member.approval.application_helpers import activate_pending_chapter_membership

        row_name, member = self._live_roster_row(self.ordinary, status="Pending", enabled=1)
        frappe.db.set_value("Member", member.name, "status", "Active")
        approved = lambda: frappe.db.get_value(self.ROSTER, row_name, "status") == "Active"  # noqa: E731

        def approve():
            frappe.get_doc("Chapter", self.ordinary.name).member_manager.approve_member_request(
                member.name, self.seat["ord Basic"].user
            )

        self._assert_board_write_allowed("join request approved by a Basic seat", self.seat["ord Basic"].user, approve, approved)
        pending, member2 = self._live_roster_row(self.ordinary, status="Pending", enabled=1)
        self._assert_board_write_allowed(
            "application approval activates the pending row",
            self.seat["ord Basic"].user,
            lambda: activate_pending_chapter_membership(member2, self.ordinary.name),
            lambda: frappe.db.get_value(self.ROSTER, pending, "status") == "Active",
        )

    # ---- removing another person's board row -------------------------------------------------------------

    def _removal_routes(self, chapter, victim):
        from frappe.client import delete

        row = self._rows(chapter.name, victim.volunteer, active=1)[0]

        def omit_from_save():
            doc = self._sent_doc(chapter.name)
            doc["board_members"] = [sent for sent in doc["board_members"] if sent["name"] != row.name]
            self._client_save(doc)

        return (
            ("chapter save that omits the row", omit_from_save),
            ("client.delete of the row", lambda: delete(self.BOARD, row.name)),
        ), lambda: not frappe.db.exists(self.BOARD, row.name)

    def case_nobody_without_the_right_removes_another_persons_board_row(self):
        for prefix, chapter, victim_key in (("ord", self.ordinary, "ord victim"), ("nat", self.national, "nat plain")):
            routes, removed = self._removal_routes(chapter, self.seat[victim_key])
            actors = [(f"{prefix} {level}", self.seat[f"{prefix} {level}"].user) for level in ("Basic", "Financial")]
            if prefix == "nat":
                actors.append(("staff", self._actor_user("staff")))
            for label, route in routes:
                for who, user in actors:
                    self._assert_board_write_refused(f"{who}: {label}", user, route, removed)
                self._assert_board_write_allowed(
                    f"{prefix} Admin: {label}",
                    self.seat[f"{prefix} Admin"].user,
                    route,
                    removed,
                    then_withdrawal_error=prefix == "nat",
                )
        routes, removed = self._removal_routes(self.ordinary, self.seat["ord victim"])
        for label, route in routes:
            self._assert_board_write_allowed(f"staff on an ordinary chapter: {label}", self._actor_user("staff"), route, removed)
