"""
#2572 (ruling #2218, as applied in #2196 / #2492): audit/notice Comments written through
``secure_document_operation(... required_permissions=["Comment:create"])`` checked the ACTING
user, and only System Manager / Website Manager hold Comment:create, so the record was dropped
for every other staff actor. Three of the four sites are covered here; the fourth (the
schedule-maintenance admin tool) is in ``tests/api/test_schedule_maintenance.py``.

Actors are REAL scratch users holding the role that reaches the site (``as_admin_role``: the
Verenigingen Administrator role plus its Role Profile), never Administrator.

PROBE SHORTCUT: the SEPA notification Comment is written by a background job that runs as the
enqueuing user (``execute_job`` calls ``frappe.set_user(user)``); the test calls the job function
directly under ``set_user`` instead of through RQ.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


STAFF_PROFILE = "Verenigingen Treasurer"


class TestAuditCommentsWrittenForStaff2572(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.chapter = self.create_test_chapter()
        uid = frappe.generate_hash(length=6)
        self.member = self.create_test_member(
            first_name="Audit",
            last_name=f"Comment2572{uid}",
            email=f"audit.2572.{uid}@test.invalid",
            birth_date="1990-01-01",
        )
        self.member.db_set("status", "Active")

    def _comments(self, doctype, name, like):
        return frappe.get_all(
            "Comment",
            filters={"reference_doctype": doctype, "reference_name": name, "content": ["like", like]},
            fields=["owner", "comment_type", "content"],
        )

    def _assert_actor_cannot_comment_directly(self):
        self.assertNotIn("System Manager", frappe.get_roles())
        self.assertFalse(frappe.has_permission("Comment", "create"))

    # --- chapter_assignment_service._create_assignment_comment ---------------------------
    def test_staff_chapter_move_writes_the_assignment_note_comment(self):
        from verenigingen.verenigingen.doctype.chapter.chapter import assign_member_to_chapter

        note = "moved by staff 2572"
        with self.as_role(STAFF_PROFILE):
            self._assert_actor_cannot_comment_directly()
            actor = frappe.session.user
            result = assign_member_to_chapter(self.member.name, self.chapter.name, note)
        self.assertTrue(result.get("success"), result)
        rows = self._comments("Member", self.member.name, "Changed chapter to%")
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].owner, actor)
        self.assertIn(note, rows[0].content)

    def test_assignment_note_markup_is_escaped_in_the_elevated_comment(self):
        from verenigingen.verenigingen.doctype.chapter.chapter import assign_member_to_chapter

        evil = '<span class="mention" data-id="Administrator">x</span>'
        with self.as_role(STAFF_PROFILE):
            assign_member_to_chapter(self.member.name, self.chapter.name, evil)
        rows = self._comments("Member", self.member.name, "Changed chapter to%")
        self.assertEqual(len(rows), 1, rows)
        self.assertNotIn("<span", rows[0].content)
        self.assertIn("&lt;span", rows[0].content)

    def test_actor_without_chapter_rights_still_cannot_comment_through_assignment(self):
        """Control: a plain member (no admin tier) is refused at the endpoint and nothing is written."""
        from verenigingen.verenigingen.doctype.chapter.chapter import assign_member_to_chapter

        self.expectErrorLog()
        with self.as_role("Verenigingen Member"):
            with self.assertRaises(frappe.PermissionError):
                assign_member_to_chapter(self.member.name, self.chapter.name, "forged note 2572")
        self.assertEqual(self._comments("Member", self.member.name, "Changed chapter to%"), [])

    # --- chapter_role.update_chapters_with_role ------------------------------------------
    def test_staff_chair_role_flip_writes_the_head_change_comment(self):
        role = frappe.get_doc(
            {
                "doctype": "Chapter Role",
                "role_name": f"Chair 2572 {frappe.generate_hash(length=6)}",
                "permissions_level": "Admin",
                "is_chair": 0,
                "is_active": 1,
            }
        )
        role.insert()
        from verenigingen.verenigingen.doctype.chapter_role.chapter_role import update_chapters_with_role

        self.factory.track_document("Chapter Role", role.name, priority=3)
        board = self.create_test_board_member(
            self.chapter.name, permissions_level="Admin", role_name=role.name
        )
        with self.as_role(STAFF_PROFILE):
            self._assert_actor_cannot_comment_directly()
            actor = frappe.session.user
            # The "Update Affected Chapters" button path (chapter_role.js): a Treasurer cannot save
            # a Chapter Role, but can reach this HIGH endpoint directly.
            frappe.db.set_value("Chapter Role", role.name, "is_chair", 1)
            update_chapters_with_role(role.name)
        self.assertEqual(frappe.db.get_value("Chapter", self.chapter.name, "chapter_head"), board.member)
        rows = self._comments("Chapter", self.chapter.name, "Chapter Head changed from%")
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].owner, actor)

    # --- sepa_notifications.log_notification_comment -------------------------------------
    def test_portal_member_triggered_sepa_notice_is_not_dropped(self):
        """The enqueuing user is whoever triggered the mandate event. A plain portal member holds
        neither Comment:create nor an escalation role, so today the notice Comment is DROPPED; the
        only signal is an Error Log row ("SEPA Comment Log")."""
        from verenigingen.verenigingen_payments.utils.sepa_notifications import log_notification_comment

        subject = f"SEPA Mandate member 2572 {frappe.generate_hash(length=6)}"
        self.expectErrorLog()
        with self.as_role("Verenigingen Member"):
            self._assert_actor_cannot_comment_directly()
            actor = frappe.session.user
            log_notification_comment(self.member.name, subject)
        rows = self._comments("Member", self.member.name, f"Notification sent: {subject}")
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].owner, actor)

    def test_staff_triggered_sepa_notice_writes_the_member_comment(self):
        from verenigingen.verenigingen_payments.utils.sepa_notifications import log_notification_comment

        subject = f"SEPA Mandate 2572 {frappe.generate_hash(length=6)}"
        with self.as_role(STAFF_PROFILE):
            self._assert_actor_cannot_comment_directly()
            actor = frappe.session.user
            log_notification_comment(self.member.name, subject)
        rows = self._comments("Member", self.member.name, f"Notification sent: {subject}")
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].owner, actor)

    def test_sepa_notice_comment_permissions_are_not_widened(self):
        """Control: after the write the staff user still cannot create a Comment directly."""
        from verenigingen.verenigingen_payments.utils.sepa_notifications import log_notification_comment

        with self.as_role("Verenigingen Member"):
            log_notification_comment(self.member.name, "SEPA control 2572")
            self._assert_actor_cannot_comment_directly()
            with self.assertRaises(frappe.PermissionError):
                frappe.get_doc(
                    {
                        "doctype": "Comment",
                        "comment_type": "Info",
                        "reference_doctype": "Member",
                        "reference_name": self.member.name,
                        "content": "direct write 2572",
                    }
                ).insert()
        self.assertFalse(frappe.db.exists("Comment", {"content": "direct write 2572"}))
