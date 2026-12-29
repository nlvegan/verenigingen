"""Who may change a chapter's board table, through the real routes as real users (see board_table_rule_support)."""

import json

import frappe

from verenigingen.tests.security.board_table_rule_support import LEVEL_ROLE, BoardRuleCase


class TestBoardTableWriteRule(BoardRuleCase):
    def case_a_basic_seat_cannot_give_itself_a_higher_seat(self):
        for key, chapter in (("nat Basic", self.national), ("ord Basic", self.ordinary)):
            for target in ("Financial", "Admin"):
                for label, route, effect in self._routes_for_own_seat(key, chapter, target):
                    self._assert_board_write_refused(f"{key} {label} -> {target}", self.seat[key].user, route, effect)

    def case_national_seats_really_hold_staff_so_staff_alone_must_not_decide(self):
        """Control for the national cases above: without Staff on them they would be refused trivially."""
        for level in ("Basic", "Financial"):
            self.assertIn("Verenigingen Staff", frappe.get_roles(self.seat[f"nat {level}"].user))

    def case_an_own_ended_seat_cannot_be_reopened_by_a_basic_seat(self):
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

    def case_only_an_admin_seat_or_staff_edits_other_peoples_seats(self):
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

    def case_a_financial_seat_cannot_raise_itself_to_admin(self):
        for prefix, chapter in (("nat", self.national), ("ord", self.ordinary)):
            for label, route, effect in self._routes_for_own_seat(f"{prefix} Financial", chapter, "Admin"):
                self._assert_board_write_refused(
                    f"{prefix} Financial {label}", self.seat[f"{prefix} Financial"].user, route, effect
                )

    def case_staff_without_a_seat_edits_an_ordinary_table_and_may_seat_itself(self):
        staff, own_volunteer = self._create_staff_user()
        raise_other, raised = self._raise_victim_route(self.ordinary, self.seat["ord victim"])
        seat_self, seated = self._seat_self_route(self.ordinary, own_volunteer)
        self._assert_board_write_allowed("staff raises a colleague", staff, raise_other, raised)
        self._assert_board_write_allowed("staff seats itself (ordinary chapter)", staff, seat_self, seated)

    def case_staff_with_a_basic_seat_may_raise_itself_on_an_ordinary_chapter(self):
        staff, own_volunteer = self._create_staff_user(with_seat_on=self.ordinary)
        seat_self, seated = self._seat_self_route(self.ordinary, own_volunteer, "Admin")
        self._assert_board_write_allowed("staff with a Basic seat adds itself as Admin", staff, seat_self, seated)

    def case_the_staff_role_alone_never_suffices_on_the_national_chapter(self):
        staff, own_volunteer = self._create_staff_user()
        raise_other, raised = self._raise_victim_route(self.national, self.seat["nat victim"])
        seat_self, seated = self._seat_self_route(self.national, own_volunteer)
        self._assert_board_write_refused("staff (no seat) raises a national colleague", staff, raise_other, raised)
        self._assert_board_write_refused("staff (no seat) seats itself nationally", staff, seat_self, seated)

    def case_administrators_edit_every_table(self):
        """A plain Verenigingen Administrator (no System Manager) edits the national chapter's board too."""
        plain = self._create_plain_administrator()
        for label, chapter, victim in (
            ("ordinary", self.ordinary, self.seat["ord victim"]),
            ("national", self.national, self.seat["nat victim"]),
        ):
            route, effect = self._raise_victim_route(chapter, victim)
            self._assert_board_write_allowed(
                f"administrator raises a {label} seat", plain, route, effect, then_withdrawal_error=True
            )

    def case_the_national_setting_cannot_be_repointed_by_the_staff_or_finance_roles(self):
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

    def case_a_basic_seat_may_still_edit_unrelated_fields(self):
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

    def case_every_level_may_end_its_own_seat_on_every_chapter(self):
        for prefix, chapter in (("ord", self.ordinary), ("nat", self.national)):
            for level in ("Basic", "Financial"):
                seat = self.seat[f"{prefix} {level}"]
                seat.level = level
                route, effect = self._step_down_route(chapter, seat)
                self._assert_board_write_allowed(f"{prefix} {level} ends its own seat", seat.user, route, effect, then_withdrawal_error=True)

    def case_ending_ones_own_seat_does_not_carry_a_raise_along(self):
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

    def case_the_roster_takes_direct_adds_from_admin_seats_only(self):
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

    def case_a_basic_seat_still_approves_a_pending_join_request(self):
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

    def case_the_refusal_says_who_may_do_it(self):
        frappe.clear_messages()
        seat = self.seat["ord Basic"]
        _label, route, _effect = self._routes_for_own_seat("ord Basic", self.ordinary, "Admin")[0]
        self._check_refusal_as_user(seat.user, route, "Admin-level seat on this chapter, or staff")
        nat_seat = self.seat["nat Basic"]
        _label, nat_route, _effect = self._routes_for_own_seat("nat Basic", self.national, "Admin")[0]
        self._check_refusal_as_user(nat_seat.user, nat_route, "Admin-level seat on this chapter, or an administrator")

    def case_every_route_to_a_seat_leaves_one_audit_record(self):
        """Every route, on both chapters. The national victim is a seat the profile sync never touched
        ("nat plain"): ending a synced national seat stops in on_update (a separate matter), and a route
        that cannot finish leaves no record to assert on."""
        for prefix, chapter in (("ord", self.ordinary), ("nat", self.national)):
            actor_seat = self.seat[f"{prefix} Admin"].user
            victim = self.seat["nat plain"] if prefix == "nat" else self.seat["ord victim"]
            administrator = self._create_profiled_administrator()
            for label, route, (old_role, new_role, old_active, new_active) in self._audit_routes(chapter, victim):
                # The doc methods are gated to administrators by the API security framework, not by a seat.
                user = administrator if label.startswith("doc method") else actor_seat
                where = f"{prefix}: {label}"
                frappe.db.savepoint("board_rule_audit")
                known = self._audit_event_names(chapter.name)
                self._call_as_user(user, route)
                rows = self._audit_events(chapter.name, known)
                frappe.db.rollback(save_point="board_rule_audit")
                frappe.clear_cache()
                self.assertEqual(len(rows), 1, f"{where}: one record per changed seat, got {len(rows)}")
                event = rows[0]
                self.assertEqual(event.user, user, where)
                self.assertEqual(event.details.volunteer, victim.volunteer, where)
                self.assertEqual(event.severity, "critical", where)
                self.assertTrue(event.timestamp, where)
                self._assert_seat_side(where, event.details.old, old_role, old_active)
                self._assert_seat_side(where, event.details.new, new_role, new_active)

    def case_a_save_that_changes_no_seat_leaves_no_record(self):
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

    def case_a_system_change_is_recorded_under_its_own_user(self):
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

    def case_the_audit_record_outlives_what_staff_and_seats_can_do(self):
        """Control for the record's persistence: those who may change a seat cannot delete the record,
        and its severity carries the longest retention of the cleanup job."""
        from verenigingen.utils.security.audit_logging import SEPAAuditLogger
        from verenigingen.utils.security.types import AuditSeverity

        staff, _volunteer = self._create_staff_user()
        for who in (staff, self.seat["ord Admin"].user, self.seat["nat Admin"].user):
            self.assertFalse(frappe.has_permission("API Audit Log", "delete", user=who), who)
            self.assertFalse(frappe.has_permission("Version", "delete", user=who), who)
        self.assertGreaterEqual(SEPAAuditLogger.RETENTION_POLICIES[AuditSeverity.CRITICAL], 2555)

    def case_deleting_a_chapter_records_the_seats_that_go_with_it(self):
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

    def _assert_flow_passed_the_rule(self, report, ended):
        """The flow was not refused by the board table rule (nowhere in what it reported, Error Log rows
        included), and it either ended the seat or went on to the access withdrawal that national holders
        still stop at."""
        self.assertNotIn(self.REFUSAL_SENTENCE, report)
        self.assertNotIn("permission denied", report)
        self.assertTrue(ended or self.WITHDRAWAL_SENTENCE in report, report)

    def case_a_termination_run_by_staff_ends_a_national_seat_without_an_admin_seat(self):
        from verenigingen.services.termination.termination_integration import end_board_positions_safe

        victim = self.seat["nat victim"]
        failures = []
        report, ended = self._flow_outcome_as_staff(
            lambda: (end_board_positions_safe(victim.member, frappe.utils.today(), "board rule test", failures), failures),
            lambda: not self._rows(self.national.name, victim.volunteer, active=1),
        )
        self._assert_flow_passed_the_rule(report, ended)

    def case_a_reassignment_run_by_staff_ends_a_national_seat_without_an_admin_seat(self):
        from verenigingen.services.chapter.chapter_assignment_service import get_chapter_assignment_service

        victim = self.seat["nat victim"]
        report, ended = self._flow_outcome_as_staff(
            lambda: get_chapter_assignment_service()._cleanup_board_memberships(victim.member, "board rule test"),
            lambda: not self._rows(self.national.name, victim.volunteer, active=1),
        )
        self._assert_flow_passed_the_rule(report, ended)

    def case_a_termination_ends_an_ordinary_seat_in_the_session_of_a_basic_seat_or_of_staff(self):
        from verenigingen.services.termination.termination_integration import end_board_positions_safe

        for who, user in (("staff", None), ("a Basic seat", self.seat["ord Basic"].user)):
            victim = self.seat["ord victim"]
            failures = []
            report, ended = self._flow_outcome_as_staff(
                lambda: (end_board_positions_safe(victim.member, frappe.utils.today(), "board rule test", failures), failures),
                lambda: not self._rows(self.ordinary.name, victim.volunteer, active=1),
                user=user,
            )
            self.assertNotIn(self.REFUSAL_SENTENCE, report, who)
            self.assertEqual(failures, [], who)
            self.assertTrue(ended, f"{who}: the seat is inactive afterwards: {report}")

    def case_a_reassignment_ends_an_ordinary_seat_in_the_session_of_a_basic_seat_or_of_staff(self):
        from verenigingen.services.chapter.chapter_assignment_service import get_chapter_assignment_service

        for who, user in (("staff", None), ("a Basic seat", self.seat["ord Basic"].user)):
            victim = self.seat["ord victim"]
            report, ended = self._flow_outcome_as_staff(
                lambda: get_chapter_assignment_service()._cleanup_board_memberships(victim.member, "board rule test"),
                lambda: not self._rows(self.ordinary.name, victim.volunteer, active=1),
                user=user,
            )
            self.assertNotIn(self.REFUSAL_SENTENCE, report, who)
            self.assertTrue(ended, f"{who}: the seat is inactive afterwards: {report}")

    def case_the_mijnrood_sync_run_in_a_staff_session_seats_and_ends_national_seats(self):
        from verenigingen.mijnrood_sync.services.event_application.volunteer_sync_service import (
            MijnRoodVolunteerSyncService,
        )

        victim = self.seat["nat plain"]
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
        ended, left = self._flow_outcome_as_staff(
            lambda: service._end_chapter_board_membership(victim.member, division),
            lambda: not self._rows(self.national.name, victim.volunteer, active=1),
        )
        self.assertNotIn(self.REFUSAL_SENTENCE, ended)
        self.assertTrue(left, f"the national seat is inactive afterwards: {ended}")

    def test_the_board_table_rule_in_every_case(self):
        """Every ``case_*`` above, in one transaction: the actors (a User, Member and Volunteer per seat) are
        built once instead of once per case. A case is still one named check (``subTest``); set
        BOARD_RULE_CASES to comma-separated substrings to run only the matching ones."""
        self.run_cases()
