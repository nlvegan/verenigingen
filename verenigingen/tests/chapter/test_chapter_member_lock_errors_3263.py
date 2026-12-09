"""#3263: the chapter member siblings of #2652 must not flatten 1213/1205 either.

Maintainer ruling on #3263 (2026-11-25): re-raise ``NON_RESUMABLE_DB_ERRORS`` in
``approve_member_request`` / ``reject_member_request``, ``remove_member``'s audit-comment wrapper and
the notify wrappers (``notify_member_added`` + add_member's wrapper, ``notify_member_removed``,
``notify_board_of_member_left``). Every ordinary error keeps its handling (the controls pin it).

Injection, stated. Where a real write sits under the site, the lock error is injected at the DRIVER
(as test_chapter_assign_lock_errors_2652): the Comment insert for the approve/reject/remove audit
comments. The notify paths end in the email service, whose own swallowing (``send_chapter_email``
catches everything; ``EmailService`` keeps 1205 as a failure result by ruling #2996) is out of this
issue's list, so the fault is injected at the seam just below the swallowing layers that ARE in scope:
``send_chapter_email`` for the member mails and ``EmailService.send_templated_email`` for the board
mail. The real exception class is raised, not a stand-in. Injected, not provoked: the server does not
actually roll back, so these tests pin WHO sees the error.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

LOCK_CODES = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))
COMMENT_INSERT = "`tabComment`"
SEND_CHAPTER_EMAIL = "verenigingen.services.communication.compatibility.send_chapter_email"
BOARD_SEND = "verenigingen.services.communication.email_service.EmailService.send_templated_email"


class TestChapterMemberLockErrors3263(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self.member = self.create_test_member(
            first_name="Lock3263", last_name="Member", birth_date="1990-01-01", status="Active"
        )
        self.chapter = self.create_test_chapter()
        self.expectErrorLog(
            "Error approving member request",
            "Error rejecting member request",
            "Chapter Manager Error",
            "Secure Operation Failed",
        )

    # -- helpers ------------------------------------------------------------------------------

    def _driver_raising_3263(self, code, fragment):
        """``Cursor.execute`` raises OperationalError(code) on an INSERT containing *fragment*."""
        hits = []
        cursor_cls = frappe.db._cursor.__class__
        real_execute = cursor_cls.execute

        def execute(cursor, query, *args, **kwargs):
            if isinstance(query, str) and query.lstrip().upper().startswith("INSERT") and fragment in query:
                hits.append(query)
                raise frappe.db.OperationalError(code, "injected at the driver")
            return real_execute(cursor, query, *args, **kwargs)

        # Mock justified: fault injection at the driver; calls through for every other statement
        return patch.object(cursor_cls, "execute", execute), hits

    @contextmanager
    def _undone_3263(self):
        name = f"t3263_{frappe.generate_hash(length=8)}"
        frappe.db.savepoint(name)
        try:
            yield
        finally:
            frappe.db.rollback(save_point=name)

    def _manager_3263(self):
        return frappe.get_doc("Chapter", self.chapter.name).member_manager

    def _joined_3263(self):
        self.assertTrue(self._manager_3263().add_member(self.member.name, notify=False)["success"])

    def _pending_3263(self):
        self._joined_3263()
        frappe.db.set_value(
            "Chapter Member", {"parent": self.chapter.name, "member": self.member.name}, "status", "Pending"
        )

    def _raising_send_3263(self, error):
        calls = []

        def send(*args, **kwargs):
            calls.append(kwargs)
            raise error("injected below the notify wrappers")

        # Mock justified: fault injection at the email seam; raises the real lock class
        return patch(SEND_CHAPTER_EMAIL, send), calls

    def _with_template_3263(self):
        # Mock justified: the template lookup, so the flow reaches the send step on a bare test site
        return patch(
            "verenigingen.verenigingen.doctype.chapter.managers.communication_manager."
            "CommunicationManager._get_email_template",
            lambda *a, **k: SimpleNamespace(name="x"),
        )

    def _chapter_with_board_3263(self):
        self.create_test_board_member(self.chapter.name)
        chapter = frappe.get_doc("Chapter", self.chapter.name)
        self.assertTrue(
            [row for row in chapter.board_members if row.is_active and row.email],
            "setup must seat an active board member with an email",
        )
        return chapter

    def _board_enabled_3263(self):
        return patch(
            "verenigingen.verenigingen.doctype.chapter.managers.communication_manager."
            "CommunicationManager._board_lifecycle_notifications_enabled",
            staticmethod(lambda: True),
        )

    # -- approve / reject ---------------------------------------------------------------------

    def test_approve_member_request_raises_a_lock_error_on_the_audit_comment(self):
        for code, error in LOCK_CODES:
            with self.subTest(code=code), self._undone_3263():
                self._pending_3263()
                inject, hits = self._driver_raising_3263(code, COMMENT_INSERT)
                with inject, self.assertRaises(error):
                    self._manager_3263().approve_member_request(self.member.name)
                self.assertTrue(hits, "the injection must have fired on the Comment insert")

    def test_reject_member_request_raises_a_lock_error_on_the_audit_comment(self):
        for code, error in LOCK_CODES:
            with self.subTest(code=code), self._undone_3263():
                self._pending_3263()
                inject, hits = self._driver_raising_3263(code, COMMENT_INSERT)
                with inject, self.assertRaises(error):
                    self._manager_3263().reject_member_request(self.member.name, "3263")
                self.assertTrue(hits, "the injection must have fired on the Comment insert")

    def test_control_approve_and_reject_keep_the_failure_dict_for_an_ordinary_error(self):
        for method, args in (("approve_member_request", ()), ("reject_member_request", ("3263",))):
            with self.subTest(method=method), self._undone_3263():
                self._pending_3263()
                boom = ValueError("ordinary failure")
                # Mock justified: the audit-comment helper swallows ordinary errors itself, so the
                # outer handler is only reachable by raising past it
                with patch.object(self._manager_3263().__class__, "create_comment", side_effect=boom):
                    result = getattr(self._manager_3263(), method)(self.member.name, *args)
                self.assertFalse(result["success"], result)
                self.assertIn("ordinary failure", result["message"])

    # -- remove_member ------------------------------------------------------------------------

    def test_remove_member_raises_a_lock_error_on_the_audit_comment(self):
        for code, error in LOCK_CODES:
            with self.subTest(code=code), self._undone_3263():
                self._joined_3263()
                inject, hits = self._driver_raising_3263(code, COMMENT_INSERT)
                with inject, self.assertRaises(error):
                    self._manager_3263().remove_member(self.member.name, "3263", notify=False)
                self.assertTrue(hits, "the injection must have fired on the Comment insert")

    def test_control_remove_member_succeeds_when_the_audit_comment_fails_ordinarily(self):
        self._joined_3263()
        inject, hits = self._driver_raising_3263(1054, COMMENT_INSERT)
        with inject:
            result = self._manager_3263().remove_member(self.member.name, "3263", notify=False)
        self.assertTrue(hits, "the injection must have fired on the Comment insert")
        self.assertTrue(result["success"], result)

    def test_remove_member_raises_a_lock_error_from_notify_member_removed(self):
        for code, error in LOCK_CODES:
            with self.subTest(code=code), self._undone_3263():
                self._joined_3263()
                send, calls = self._raising_send_3263(error)
                with send, self._with_template_3263(), self.assertRaises(error):
                    self._manager_3263().remove_member(self.member.name, "3263", notify=True)
                self.assertTrue(calls, "the injection must have fired at the email seam")

    def test_remove_member_raises_a_lock_error_from_the_board_notification(self):
        for code, error in LOCK_CODES:
            with self.subTest(code=code), self._undone_3263():
                self._joined_3263()
                chapter = self._chapter_with_board_3263()
                calls = []

                def send(*args, **kwargs):
                    calls.append(kwargs)
                    raise error("injected below the board notifier")

                with patch(BOARD_SEND, send), self._board_enabled_3263(), self.assertRaises(error):
                    chapter.member_manager.remove_member(self.member.name, "3263", notify=False)
                self.assertTrue(calls, "the injection must have fired at EmailService.send_templated_email")

    def test_control_remove_member_succeeds_when_a_notification_fails_ordinarily(self):
        self._joined_3263()
        send, calls = self._raising_send_3263(ValueError)
        with send, self._with_template_3263():
            result = self._manager_3263().remove_member(self.member.name, "3263", notify=True)
        self.assertTrue(calls, "the injection must have fired at the email seam")
        self.assertTrue(result["success"], result)

    # -- notify_member_added / add_member -----------------------------------------------------

    def test_notify_member_added_raises_a_lock_error(self):
        for code, error in LOCK_CODES:
            with self.subTest(code=code):
                send, calls = self._raising_send_3263(error)
                with send, self._with_template_3263(), self.assertRaises(error):
                    frappe.get_doc("Chapter", self.chapter.name).communication_manager.notify_member_added(
                        self.member.name
                    )
                self.assertTrue(calls)

    def test_notify_member_removed_raises_a_lock_error(self):
        for code, error in LOCK_CODES:
            with self.subTest(code=code):
                send, calls = self._raising_send_3263(error)
                with send, self._with_template_3263(), self.assertRaises(error):
                    frappe.get_doc("Chapter", self.chapter.name).communication_manager.notify_member_removed(
                        self.member.name, "3263"
                    )
                self.assertTrue(calls)

    def test_notify_board_of_member_left_raises_a_lock_error(self):
        for code, error in LOCK_CODES:
            with self.subTest(code=code):
                chapter = self._chapter_with_board_3263()

                def send(*args, **kwargs):
                    raise error("injected below the board notifier")

                with patch(BOARD_SEND, send), self._board_enabled_3263(), self.assertRaises(error):
                    chapter.communication_manager.notify_board_of_member_left(self.member.name, "3263")

    def test_add_member_with_notify_raises_a_lock_error_instead_of_reporting_success(self):
        for code, error in LOCK_CODES:
            with self.subTest(code=code), self._undone_3263():
                send, calls = self._raising_send_3263(error)
                with send, self._with_template_3263(), self.assertRaises(error):
                    self._manager_3263().add_member(self.member.name, notify=True)
                self.assertTrue(calls, "the injection must have fired at the email seam")

    def test_control_ordinary_notify_errors_keep_their_handling(self):
        send, calls = self._raising_send_3263(ValueError)
        with send, self._with_template_3263():
            result = self._manager_3263().add_member(self.member.name, notify=True)
            self.assertTrue(calls, "the injection must have fired at the email seam")
            self.assertTrue(result["success"], result)
            manager = frappe.get_doc("Chapter", self.chapter.name).communication_manager
            self.assertFalse(manager.notify_member_added(self.member.name))
            self.assertFalse(manager.notify_member_removed(self.member.name, "3263"))

    def test_control_board_joined_notification_keeps_swallowing_a_lock_error(self):
        """notify_board_of_member_joined is NOT in the ruling's list; it shares the dispatcher with
        the left notifier, so the re-raise must not leak into it."""
        chapter = self._chapter_with_board_3263()

        def send(*args, **kwargs):
            raise frappe.QueryDeadlockError("injected")

        with patch(BOARD_SEND, send), self._board_enabled_3263():
            self.assertFalse(chapter.communication_manager.notify_board_of_member_joined(self.member.name))
