"""
#3906: ``Verenigingen Settings.enable_chapter_management`` was read by six helpers; five
failed OPEN on a failed read and one failed closed. Maintainer ruling 2026-12-05: every
reader fails CLOSED and logs. There is now ONE reader,
``verenigingen.utils.settings_utils.read_chapter_management_flag`` /
``is_chapter_management_enabled``.

The fault is injected at the real read, ``frappe.db.get_single_value`` for this one field;
every caller then runs for real.

Run on test_site_4:
    bench --site test_site_4 run-tests --app verenigingen \
        --module verenigingen.tests.services.test_3906_chapter_management_flag_one_helper
"""

from contextlib import contextmanager
from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.settings_utils import is_chapter_management_enabled, read_chapter_management_flag

FLAG = "enable_chapter_management"
FAIL_TITLE = "Failed to check chapter management setting (treated as disabled)"


@contextmanager
def flag_read_fails(exc=None):
    """Fail ONLY the read of the flag; every other get_single_value runs for real."""
    real = frappe.db.get_single_value
    exc = exc or RuntimeError("settings read failed")

    def _read(doctype, fieldname, *args, **kwargs):
        if doctype == "Verenigingen Settings" and fieldname == FLAG:
            raise exc
        return real(doctype, fieldname, *args, **kwargs)

    with patch.object(frappe.db, "get_single_value", side_effect=_read):
        yield


def _fail_rows():
    return frappe.db.count("Error Log", {"method": FAIL_TITLE})


class _FlagOn(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        original = frappe.db.get_single_value("Verenigingen Settings", FLAG)
        frappe.db.set_single_value("Verenigingen Settings", FLAG, 1)
        self.addCleanup(frappe.db.set_single_value, "Verenigingen Settings", FLAG, original or 0)


class TestOneHelper(_FlagOn):
    def test_value_passes_through(self):
        for stored, expected in ((1, True), (0, False)):
            frappe.db.set_single_value("Verenigingen Settings", FLAG, stored)
            with self.subTest(stored=stored):
                self.assertIs(is_chapter_management_enabled(), expected)
                self.assertIs(read_chapter_management_flag(), expected)

    def test_never_saved_setting_reads_as_disabled(self):
        """Documented semantic: a successful read that finds no stored value is disabled.

        Real flow: the Singles row is deleted, so get_single_value finds nothing (it does not
        apply the field's default of 1)."""
        frappe.db.delete("Singles", {"doctype": "Verenigingen Settings", "field": FLAG})
        frappe.db.value_cache.pop("Verenigingen Settings", None)
        self.assertFalse(frappe.db.get_single_value("Verenigingen Settings", FLAG))  # 0: no default applied
        self.assertIs(is_chapter_management_enabled(), False)
        self.assertIs(read_chapter_management_flag(), False)  # False, not None: the read succeeded

    def test_failed_read_is_closed_logged_once_and_distinguishable(self):
        self.expectErrorLog(FAIL_TITLE)
        before = _fail_rows()
        with self.assertErrorLog(FAIL_TITLE), flag_read_fails():
            self.assertIs(is_chapter_management_enabled(), False)
            self.assertIsNone(read_chapter_management_flag())
        # two reads above -> two rows; one row per failed read
        self.assertEqual(_fail_rows() - before, 2)

    def test_deadlock_and_timeout_escape_unlogged(self):
        before = _fail_rows()
        for exc in (frappe.QueryDeadlockError("1213"), frappe.QueryTimeoutError("1205")):
            with self.subTest(type(exc).__name__), flag_read_fails(exc):
                with self.assertRaises(type(exc)):
                    is_chapter_management_enabled()
        self.assertEqual(_fail_rows(), before)


class TestCallersFailClosed(_FlagOn):
    """One test per caller family; each caller was fail-OPEN before."""

    def setUp(self):
        super().setUp()
        self.expectErrorLog(FAIL_TITLE)

    def test_member_chapter_management_service(self):
        from verenigingen.services.member.chapter.chapter_management_service import (
            ChapterManagementService,
        )

        svc = ChapterManagementService()
        with self.assertRaises(frappe.ValidationError):  # control: enabled -> validates the member
            svc.get_board_memberships("NONEXISTENT-3906")
        # a SQL error: the old service defaulted to ENABLED here
        with flag_read_fails(frappe.db.ProgrammingError(1064, "You have an error in your SQL syntax")):
            self.assertEqual(svc.get_board_memberships("NONEXISTENT-3906"), [])

    def test_chapter_matching_service(self):
        from verenigingen.services.chapter.chapter_matching_service import get_chapter_matching_service

        svc = get_chapter_matching_service()
        member = self.create_test_member(first_name="Match", last_name="Three9o6")
        with self.as_user("Guest"):
            with self.assertRaises(frappe.PermissionError):  # control: enabled -> member read gate runs
                svc.suggest_chapters_for_member(member.name)
            with flag_read_fails():
                self.assertEqual(svc.suggest_chapters_for_member(member.name), [])

    def test_chapter_module_wrapper(self):
        from verenigingen.verenigingen.doctype.chapter import chapter as chapter_module

        self.assertTrue(chapter_module.is_chapter_management_enabled())  # control
        with flag_read_fails():
            self.assertFalse(chapter_module.is_chapter_management_enabled())

    def test_member_utils_api_and_guest_postal_lookup(self):
        from verenigingen.verenigingen.doctype.member import member_utils

        self.assertTrue(member_utils.is_chapter_management_enabled())  # control
        with flag_read_fails(frappe.db.ProgrammingError(1064, "You have an error in your SQL syntax")):
            self.assertFalse(member_utils.is_chapter_management_enabled())
            result = member_utils.find_chapter_by_postal_code("1000AA")
        self.assertEqual(result, {"success": False, "message": "Chapter management is disabled"})

    def test_member_mixins(self):
        viewer = self.create_test_member(first_name="Viewer", last_name="Three9o6")
        other = self.create_test_member(first_name="Other", last_name="Three9o6")
        frappe.db.set_value("Member", other.name, "permission_category", "Public")
        # The viewer needs a user without System Manager, or the method short-circuits to True.
        user = self.create_test_user_with_roles(
            email=f"viewer3906-{frappe.generate_hash(length=6)}@example.com", roles=["Verenigingen Member"]
        )
        frappe.db.set_value("Member", viewer.name, "user", user.name)
        viewer.reload()
        self.assertTrue(viewer.can_view_member_payments(other.name))  # control: enabled
        with flag_read_fails():
            self.assertFalse(viewer.can_view_member_payments(other.name))  # payment_mixin

    def test_chapter_mixin_reads_fail_closed_for_a_real_chapter_member_and_board_member(self):
        """The member really belongs to a chapter and holds a seat, so [] / False can only come
        from the flag (an unaffiliated member would read [] either way)."""
        chapter = self.create_test_chapter(published=1)
        seat = self.create_test_board_member(chapter.name)
        self.add_member_to_test_chapter(seat.member, chapter.name)
        member = frappe.get_doc("Member", seat.member)

        self.assertTrue(member.get_chapters())  # controls: enabled
        self.assertTrue(member.is_board_member())
        self.assertTrue(member.get_board_roles())
        with flag_read_fails():
            self.assertEqual(member.get_chapters(), [])
            self.assertFalse(member.is_board_member())
            self.assertEqual(member.get_board_roles(), [])

    def test_optimized_lookup_still_closed_and_not_cached(self):
        from verenigingen.services.chapter.optimized_chapter_lookup import OptimizedChapterLookup

        lookup = OptimizedChapterLookup()
        with flag_read_fails():
            self.assertFalse(lookup.is_chapter_management_enabled())
        self.assertTrue(lookup.is_chapter_management_enabled())  # recovered: failure not cached

    def test_donate_page_context(self):
        from verenigingen.templates.pages import donate

        with flag_read_fails():
            context = donate.get_context(frappe._dict())
        self.assertIs(context.settings["enable_chapter_management"], False)
        self.assertEqual(context.chapters, [])
