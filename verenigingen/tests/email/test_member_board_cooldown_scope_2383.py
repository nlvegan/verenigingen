"""Member / board / team lifecycle notices carry a per-incident cooldown scope (#2383).

The registry keys below set no ``cooldown_minutes``, so each is seeded with the 60-minute default and
EmailService applies it per key AND per recipient. A sender passing no ``cooldown_scope`` therefore mails a
recipient about the FIRST incident of the hour only (two members ask to join one chapter: the board hears
about one). Sibling of #2310 (staff alerts); same shape.

Every test drives the REAL sender against the REAL EmailService with the SEEDED cooldown (each asserts the
key's row still holds a non-zero cooldown). Only ``frappe.sendmail`` (below EmailService) is captured, by
the harness. For one fixed recipient each test sends incident A, incident B, then A again and asserts the
recipient got exactly TWO mails: B is the red (suppressed on develop); the repeated A is the control that
the cooldown still works (a unique-per-call scope or ``bypass_cooldown`` would give three).

Stand-ins (stated, per the probe-shortcut rule): the join-request BOARD recipient list is replaced
(``_chapter_profile_holder_emails``); team / chapter / termination / contact-request / board-lifecycle
senders get ``SimpleNamespace`` docs carrying only what the sender reads; the chapter-manager member-facing
mails get a stand-in Email Template row because those templates are not installed on every site.

Run:
    bench --site test_site_9 run-tests --app verenigingen --module verenigingen.tests.email.test_member_board_cooldown_scope_2383
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe

from verenigingen.setup.notification_registry_setup import ensure_notification_registry_rows
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.reminder_mail_state import (
    clear_email_cooldowns,
    ensure_outgoing_email_account,
)
from verenigingen.utils.constants import Roles

CONFIG = "Verenigingen Email Configuration"


class TestMemberBoardCooldownScope2383(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        ensure_outgoing_email_account(self)
        ensure_notification_registry_rows()
        config = frappe.get_single(CONFIG)
        config.master_email_enabled = 1
        for row in config.notification_types:
            row.enabled = 1
        config.save()
        clear_email_cooldowns()
        self.addCleanup(clear_email_cooldowns)
        self.member = self.create_test_member(
            first_name="Cool", last_name=f"D{frappe.generate_hash(length=6)}", birth_date="1990-01-01"
        )
        self.volunteer = self.create_test_volunteer(self.member.name)
        self.holder = f"holder-2383-{frappe.generate_hash(length=5)}@example.org"
        self.create_test_user(self.holder, roles=[Roles.SYSTEM_MANAGER])

    # -- helpers ---------------------------------------------------------------------------------

    def _token_2383(self):
        return f"T2383{frappe.generate_hash(length=8)}"

    def _seeded_cooldown_2383(self, key):
        config = frappe.get_single(CONFIG)
        return next(r.cooldown_minutes for r in config.notification_types if r.notification_key == key)

    def _mails_to_2383(self, address):
        return sum(1 for mail in self.captured_emails if address in mail["recipients"])

    def _assert_scoped_2383(self, key, recipient, send):
        """``send(token)`` raises one notice for the incident named by ``token``, addressed to ``recipient``."""
        self.assertGreater(self._seeded_cooldown_2383(key), 0, f"{key} must carry the seeded cooldown here")
        first, second = self._token_2383(), self._token_2383()
        send(first)
        self.assertEqual(self._mails_to_2383(recipient), 1, "the first incident is mailed (precondition)")
        send(first)
        self.assertEqual(self._mails_to_2383(recipient), 1, "the SAME incident twice is suppressed (control)")
        send(second)
        self.assertEqual(
            self._mails_to_2383(recipient), 2, "a DIFFERENT incident within the hour reaches the same recipient"
        )

    # -- chapter join request (real documents) ----------------------------------------------------

    def _chapter_2383(self):
        return self.factory.ensure_test_chapter(
            f"CJR Chapter {frappe.generate_hash(length=6)}",
            {"status": "Active", "published": 1, "introduction": "x", "contact_email": self.holder},
        )

    def _join_request_2383(self, member, chapter):
        request = frappe.get_doc(
            {
                "doctype": "Chapter Join Request",
                "member": member.name,
                "chapter": chapter.name,
                "introduction": "hello",
            }
        )
        request.insert()
        return request

    def test_join_request_submitted_two_members_one_chapter(self):
        """REAL flow: two members each submit a request for the same chapter; the board hears of both."""
        from verenigingen.verenigingen.doctype.chapter_join_request.chapter_join_request import (
            ChapterJoinRequest,
        )

        self.assertGreater(self._seeded_cooldown_2383("chapter_join_request_submitted"), 0)
        chapter = self._chapter_2383()
        other = self.create_test_member(
            first_name="Other", last_name=f"D{frappe.generate_hash(length=6)}", birth_date="1991-01-01"
        )
        holder = self.holder
        with patch.object(ChapterJoinRequest, "_chapter_profile_holder_emails", lambda self: [holder]):
            first = self._join_request_2383(self.member, chapter)
            first.submit()
            self.assertEqual(self._mails_to_2383(self.holder), 1)
            first.notify_chapter_board()
            self.assertEqual(self._mails_to_2383(self.holder), 1, "the same request twice is suppressed (control)")
            second = self._join_request_2383(other, chapter)
            second.submit()
        self.assertEqual(self._mails_to_2383(self.holder), 2, "a second request reaches the board")

    def test_join_request_approved_and_rejected_to_one_member(self):
        first_chapter, second_chapter = self._chapter_2383(), self._chapter_2383()
        first = self._join_request_2383(self.member, first_chapter)
        second = self._join_request_2383(self.member, second_chapter)
        for key, method in (
            ("chapter_join_request_approved", "notify_member_approved"),
            ("chapter_join_request_rejected", "notify_member_rejected"),
        ):
            clear_email_cooldowns()
            self.captured_emails.clear()
            self.assertGreater(self._seeded_cooldown_2383(key), 0)
            getattr(first, method)()
            getattr(first, method)()
            self.assertEqual(self._mails_to_2383(self.member.email), 1, f"{key}: same request twice (control)")
            getattr(second, method)()
            self.assertEqual(self._mails_to_2383(self.member.email), 2, f"{key}: a second request")

    # -- team ---------------------------------------------------------------------------------------

    def test_team_member_added_removed_role_changed(self):
        from verenigingen.events.subscribers import team_subscribers as ts

        vol = SimpleNamespace(member=self.member.name)
        cases = {
            "team_member_added": lambda t: ts._send_team_member_added_notification(
                SimpleNamespace(name=t), vol, "Role"
            ),
            "team_member_removed": lambda t: ts._send_team_member_removed_notification(
                SimpleNamespace(name=t), vol, "Role"
            ),
            "team_role_changed": lambda t: ts._send_team_role_changed_notification(
                SimpleNamespace(name=t), vol, "Old", "New"
            ),
        }
        for key, send in cases.items():
            clear_email_cooldowns()
            self.captured_emails.clear()
            self._assert_scoped_2383(key, self.member.email, send)

    def test_team_settings_changed(self):
        from verenigingen.events.subscribers import team_subscribers as ts

        row = SimpleNamespace(is_active=1, volunteer=self.volunteer.name)
        self._assert_scoped_2383(
            "team_settings_changed",
            self.member.email,
            lambda t: ts._send_team_settings_notification(
                SimpleNamespace(name=t, team_members=[row]), ["status"]
            ),
        )

    def test_team_leadership_changed(self):
        from verenigingen.events.subscribers import team_subscribers as ts

        row = SimpleNamespace(is_active=1, volunteer=self.volunteer.name)
        self._assert_scoped_2383(
            "team_leadership_changed",
            self.member.email,
            lambda t: ts._send_leadership_change_notification(
                SimpleNamespace(name=t, team_members=[row]), None, None
            ),
        )

    # -- chapter subscribers ---------------------------------------------------------------------

    def test_chapter_subscriber_welcome_farewell_and_board_role(self):
        from verenigingen.events.subscribers import chapter_subscribers as cs

        def chapter(token):
            return SimpleNamespace(name=token, introduction="")

        cases = {
            "chapter_member_joined": lambda t: cs._send_member_welcome_notification(chapter(t), self.member),
            "chapter_member_left": lambda t: cs._send_member_farewell_notification(
                chapter(t), self.member, "why"
            ),
            "chapter_board_role_changed": lambda t: cs._send_board_role_changed_notification(
                chapter(t), self.volunteer.name, "Old", "New"
            ),
        }
        for key, send in cases.items():
            clear_email_cooldowns()
            self.captured_emails.clear()
            self._assert_scoped_2383(key, self.member.email, send)

    # -- Chapter Member child row ---------------------------------------------------------------------

    def _chapter_member_row_2383(self, chapter_name):
        return frappe.get_doc(
            {"doctype": "Chapter Member", "member": self.member.name, "parent": chapter_name}
        )

    def test_chapter_member_welcome_and_farewell(self):
        cases = {
            "chapter_member_joined": lambda t: self._chapter_member_row_2383(t)._send_chapter_welcome_notification(),
            "chapter_member_left": lambda t: self._chapter_member_row_2383(t)._send_chapter_farewell_notification(),
        }
        for key, send in cases.items():
            clear_email_cooldowns()
            self.captured_emails.clear()
            self._assert_scoped_2383(key, self.member.email, send)

    def test_chapter_member_board_left_notice_one_member_per_chapter(self):
        """The board is told about each member who leaves, not only the first of the hour."""
        board = SimpleNamespace(board_members=[SimpleNamespace(is_active=1, email=self.holder)])
        others = [
            self.create_test_member(
                first_name="Lv", last_name=f"D{frappe.generate_hash(length=6)}", birth_date="1990-02-02"
            )
            for _ in range(2)
        ]
        self.assertGreater(self._seeded_cooldown_2383("chapter_member_left"), 0)
        chapter = self._chapter_2383().name

        def leave(member):
            row = frappe.get_doc({"doctype": "Chapter Member", "member": member.name, "parent": chapter})
            with patch.object(frappe, "get_cached_doc", wraps=frappe.get_cached_doc) as cached:
                cached.side_effect = lambda dt, name=None, *a, **k: (
                    board if dt == "Chapter" else frappe.get_doc(dt, name)
                )
                row._dispatch_board_notification("chapter_board_member_left", "chapter_member_left", "2026-01-01")

        leave(others[0])
        leave(others[0])
        self.assertEqual(self._mails_to_2383(self.holder), 1, "the same member twice is suppressed (control)")
        leave(others[1])
        self.assertEqual(self._mails_to_2383(self.holder), 2, "a second member leaving reaches the board")

    # -- chapter communication manager ---------------------------------------------------------------

    def _manager_2383(self, chapter_name):
        from verenigingen.verenigingen.doctype.chapter.managers.communication_manager import (
            CommunicationManager,
        )

        manager = CommunicationManager(
            SimpleNamespace(
                name=chapter_name,
                board_members=[SimpleNamespace(is_active=1, email=self.holder)],
            )
        )
        template = frappe.get_doc("Email Template", "chapter_member_notification")
        manager.template_cache = {
            name: template
            for name in (
                "board_member_added",
                "board_member_removed",
                "member_added_to_chapter",
                "member_removed_from_chapter",
            )
        }
        return manager

    def test_communication_manager_member_facing(self):
        vol = self.volunteer.name
        cases = {
            "chapter_board_added": lambda t: self._manager_2383(t).notify_board_member_added(vol, "Chair"),
            "chapter_board_removed": lambda t: self._manager_2383(t).notify_board_member_removed(vol, "r"),
            "chapter_member_joined": lambda t: self._manager_2383(t).notify_member_added(self.member.name),
            "chapter_member_left": lambda t: self._manager_2383(t).notify_member_removed(self.member.name, "r"),
        }
        for key, send in cases.items():
            clear_email_cooldowns()
            self.captured_emails.clear()
            self._assert_scoped_2383(key, self.member.email, send)

    def test_communication_manager_board_dispatch_one_member_per_chapter(self):
        others = [
            self.create_test_member(
                first_name="Bd", last_name=f"D{frappe.generate_hash(length=6)}", birth_date="1990-03-03"
            )
            for _ in range(2)
        ]
        manager = self._manager_2383(self._token_2383())
        for key, call in (
            ("chapter_member_joined", lambda m: manager.notify_board_of_member_joined(m.name)),
            ("chapter_member_left", lambda m: manager.notify_board_of_member_left(m.name)),
        ):
            clear_email_cooldowns()
            self.captured_emails.clear()
            self.assertGreater(self._seeded_cooldown_2383(key), 0)
            with patch.object(type(manager), "_board_lifecycle_notifications_enabled", staticmethod(lambda: True)):
                call(others[0])
                call(others[0])
                self.assertEqual(self._mails_to_2383(self.holder), 1, f"{key}: same member twice (control)")
                call(others[1])
            self.assertEqual(self._mails_to_2383(self.holder), 2, f"{key}: a second member reaches the board")

    # -- chapter board member doc (send_volunteer_email) ------------------------------------------------

    def test_board_member_added_and_removed_notice_per_chapter(self):
        from verenigingen.verenigingen.doctype.chapter_board_member.chapter_board_member import (
            ChapterBoardMember,
        )

        def row(chapter_name):
            return SimpleNamespace(
                parent=chapter_name,
                volunteer=self.volunteer.name,
                chapter_role="Chair",
                from_date="2026-01-01",
                to_date=None,
                name=f"CBM-{chapter_name}",
            )

        cases = {
            "chapter_board_added": lambda t: ChapterBoardMember._send_board_added_notification(row(t)),
            "chapter_board_removed": lambda t: ChapterBoardMember._send_board_removed_notification(row(t)),
        }
        for key, send in cases.items():
            clear_email_cooldowns()
            self.captured_emails.clear()
            self._assert_scoped_2383(key, self.member.email, send)

    # -- termination ---------------------------------------------------------------------------------------

    def test_termination_approved_and_rejected_notice_per_request(self):
        from verenigingen.services.approval.termination_approval_service import TerminationApprovalService

        def service(token):
            return TerminationApprovalService(
                SimpleNamespace(
                    name=token,
                    member=self.member.name,
                    requested_by=self.holder,
                    termination_type="Voluntary",
                    termination_reason="r",
                    approved_by=self.holder,
                    approver_notes="n",
                    termination_date="2026-01-01",
                    company=None,
                    company_address=None,
                    outstanding_amount=0,
                )
            )

        cases = {
            "termination_approved": lambda t: service(t).send_approved_notification(),
            "termination_rejected": lambda t: service(t).send_rejection_notification(),
        }
        for key, send in cases.items():
            clear_email_cooldowns()
            self.captured_emails.clear()
            self._assert_scoped_2383(key, self.holder, send)

    # -- contact requests ---------------------------------------------------------------------------------

    def test_contact_request_assigned_notice_per_request(self):
        from verenigingen.verenigingen.doctype.member_contact_request.member_contact_request import (
            MemberContactRequest,
        )

        def assign(token):
            request = SimpleNamespace(
                doctype="Member Contact Request",
                name=token,
                assigned_to=self.holder,
                follow_up_date="2026-01-01",
                member_name="m",
                subject="s",
                urgency="Normal",
            )
            MemberContactRequest.handle_assignment_change(request)

        self._assert_scoped_2383("contact_request_assigned", self.holder, assign)

    def test_contact_request_follow_up_reminder_per_request(self):
        """REAL rows: two requests assigned to one user are both due; the reminder run mails both.

        Probe shortcut (stated): ``assigned_to`` / ``follow_up_date`` are written with ``db.set_value``
        after the insert, so the insert's own assignment mail is not what is being counted.
        """
        from frappe.utils import add_days, today

        from verenigingen.verenigingen.doctype.member_contact_request import (
            contact_request_automation as auto,
        )

        self.assertGreater(self._seeded_cooldown_2383("contact_request_assigned"), 0)
        active = self.member
        # membership_status is computed from Memberships; the request validates it (probe shortcut, stated)
        frappe.db.set_value("Member", active.name, "membership_status", "Active")
        names = []
        for _ in range(2):
            request = frappe.get_doc(
                {
                    "doctype": "Member Contact Request",
                    "member": active.name,
                    "subject": f"S{frappe.generate_hash(length=6)}",
                    "message": "m",
                }
            ).insert()
            names.append(request.name)
        due = add_days(today(), -1)

        def make_due(*request_names):
            for name in request_names:
                frappe.db.set_value(
                    "Member Contact Request",
                    name,
                    {"assigned_to": self.holder, "follow_up_date": due, "status": "Open"},
                )

        make_due(*names)
        auto.send_follow_up_reminders()
        self.assertEqual(self._mails_to_2383(self.holder), 2, "both requests are reminded")
        make_due(names[0])
        auto.send_follow_up_reminders()
        self.assertEqual(self._mails_to_2383(self.holder), 2, "the SAME request again is suppressed (control)")
