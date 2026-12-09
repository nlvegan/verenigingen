"""#3204: an approval whose Pending chapter row cannot be WRITTEN FAILS and rolls back.

Maintainer ruling (2026-12-02): the #2975 "fail the approval" ruling also covers the Pending row write, for
the applied chapter (materialise_member) and the reviewer's chapter (#2943). Before, the writer
(create_pending_chapter_membership) swallowed the failure and returned None, both callers ignored that, and the
approval succeeded with the member Active, billed, and no chapter row.

Real flow: submit_application -> confirm -> approve_application. The refusal is REAL: right before approving,
the chapter is left with a Default Board Role Profile that no longer exists (the stale profile of #738), so the
real Chapter.validate refuses the Pending-row save. PROBE SHORTCUT, stated: the stale profile is written with
db.set_value (the way #2975's module does); nothing is mocked except the deadlock test.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.integration.test_application_record_approval import SUBMISSION, ApprovalCase
from verenigingen.utils import secure_operations

STALE_PROFILE = "No Such Role Profile 3204"
PENDING_WRITE = "pending member addition to chapter"


class TestApprovalChapterRowWriteFails3204(ApprovalCase):
    def _corrupt_chapter_3204(self, chapter):
        frappe.db.set_value("Chapter", chapter, "default_board_role_profile", STALE_PROFILE, update_modified=False)

    def _counts_3204(self):
        return {
            "members": frappe.db.count("Member", {"email": self.email}),
            "memberships": frappe.db.count("Membership", {"creation": [">=", self._t0]}),
            "invoices": frappe.db.count("Sales Invoice", {"creation": [">=", self._t0]}),
            "schedules": frappe.db.count(
                "Membership Dues Schedule", {"creation": [">=", self._t0], "is_template": 0}
            ),
            "chapter_rows": frappe.db.count("Chapter Member", {"creation": [">=", self._t0]}),
        }

    def _approve_and_expect_refusal_3204(self, application, chapter, broken):
        self._t0 = frappe.utils.add_to_date(frappe.utils.now_datetime(), seconds=-1)
        self.expectErrorLog("Chapter Setup Error")
        self.expectErrorLog("Secure Operation Failed")
        self._corrupt_chapter_3204(broken)
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._approve_as(
                application, membership_type=self.membership_type.name, chapter=chapter, create_invoice=True
            )
        self.assertEqual(frappe.db.get_value(SUBMISSION, application, "status"), "Pending Review")
        self.assertEqual(
            self._counts_3204(),
            {"members": 0, "memberships": 0, "invoices": 0, "schedules": 0, "chapter_rows": 0},
            "nothing the approval wrote survives: no member, membership, invoice, schedule or chapter row",
        )
        return ctx.exception

    def test_control_without_the_fault_the_approval_succeeds_and_writes_the_row(self):
        application = self._stage_and_confirm(selected_chapter=self.chapter.name)

        result = self._approve_as(application, membership_type=self.membership_type.name, create_invoice=True)

        self.assertTrue(result["success"], result)
        self.assertEqual(
            frappe.get_all("Chapter Member", {"parent": self.chapter.name, "member": result["member"]}, pluck="status"),
            ["Active"],
        )

    def test_control_an_applicant_with_no_chapter_is_unaffected_by_a_broken_chapter(self):
        self._corrupt_chapter_3204(self.chapter.name)
        application = self._stage_without_chapter()

        result = self._approve_as(application, membership_type=self.membership_type.name, create_invoice=True)

        self.assertTrue(result["success"], result)
        self.assertFalse(frappe.db.exists("Chapter Member", {"member": result["member"]}))

    def test_the_applied_chapter_row_failing_to_write_fails_the_approval(self):
        application = self._stage_and_confirm(selected_chapter=self.chapter.name)

        error = self._approve_and_expect_refusal_3204(application, None, broken=self.chapter.name)

        self.assertIn("Failed to save chapter membership", str(error))
        self.assertIn(STALE_PROFILE, str(error), "the real Chapter.validate refusal reached the approver")

    def test_the_reviewer_chapter_row_failing_to_write_fails_the_approval(self):
        application = self._stage_without_chapter()

        error = self._approve_and_expect_refusal_3204(application, self.chapter.name, broken=self.chapter.name)

        self.assertIn(STALE_PROFILE, str(error))

    def test_the_reviewer_chapter_failing_fails_the_approval_although_the_applied_row_was_written(self):
        """Wrong fix: raise for the applied chapter only."""
        other = self.create_test_chapter(published=1)
        application = self._stage_and_confirm(selected_chapter=self.chapter.name)

        self._approve_and_expect_refusal_3204(application, other.name, broken=other.name)

    def test_the_applied_chapter_failing_fails_the_approval_although_the_reviewer_chapter_is_fine(self):
        """Wrong fix: raise for the reviewer chapter only."""
        other = self.create_test_chapter(published=1)
        application = self._stage_and_confirm(selected_chapter=self.chapter.name)

        self._approve_and_expect_refusal_3204(application, other.name, broken=self.chapter.name)

    def test_the_failure_is_logged_with_the_chapter_setup_error_title(self):
        application = self._stage_and_confirm(selected_chapter=self.chapter.name)
        self._approve_and_expect_refusal_3204(application, None, broken=self.chapter.name)

        logged = frappe.get_all(
            "Error Log",
            filters={"creation": [">=", self._t0], "method": "Chapter Setup Error"},
            pluck="error",
        )
        self.assertTrue(any(STALE_PROFILE in text for text in logged), logged)

    def test_a_deadlock_while_writing_the_row_propagates_as_a_deadlock(self):
        """1213 must not be swallowed into a log line and a None. Raised by a wrapper at the save boundary, so
        the server's own transaction discard is not simulated and the rollback is not asserted here."""
        application = self._stage_and_confirm(selected_chapter=self.chapter.name)
        real = secure_operations.secure_document_operation

        def wrapper(*args, **kwargs):
            if kwargs.get("justification") == PENDING_WRITE:
                raise frappe.QueryDeadlockError("deadlock")
            return real(*args, **kwargs)

        # Mock justified: fault injection at the save boundary; a real 1213 cannot be provoked deterministically.
        with patch.object(secure_operations, "secure_document_operation", side_effect=wrapper):
            with self.assertRaises(frappe.QueryDeadlockError):
                self._approve_as(application, membership_type=self.membership_type.name, create_invoice=True)
