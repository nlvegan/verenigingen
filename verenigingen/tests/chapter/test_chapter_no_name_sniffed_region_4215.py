# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""#4215: a Chapter with no region must not get one guessed from its NAME.

``ChapterValidationService.auto_fix_required_fields`` used to give any new
chapter whose name contained "test" the Region coded ``TR`` (or the literal
"test-region"). A chapter named like any other regionless chapter is refused
with "Field 'region' is required"; a chapter whose name happens to contain
"test" (here "Testament") must be refused the same way.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestChapterNoNameSniffedRegion4215(EnhancedTestCase):
    def _insert_regionless_chapter_4215(self, name):
        chapter = frappe.get_doc({"doctype": "Chapter", "name": name, "status": "Active"})
        with self.assertRaises(frappe.ValidationError) as ctx:
            chapter.insert(ignore_permissions=True)
        self.assertFalse(frappe.db.exists("Chapter", name), "a refused chapter must not be saved")
        return str(ctx.exception)

    def test_regionless_chapter_named_testament_is_refused_not_given_a_region_4215(self):
        # Real flow: Chapter.insert -> validate -> auto_fix_required_fields.
        message = self._insert_regionless_chapter_4215(f"Testament Chapter {frappe.generate_hash(length=6)}")
        self.assertIn("region", message.lower())

    def test_regionless_test_named_chapter_is_refused_like_any_other_4215(self):
        # Control with a real row: the non-"test" name is refused today, and the
        # "test" name must produce the identical refusal.
        plain = self._insert_regionless_chapter_4215(f"Plainville Chapter {frappe.generate_hash(length=6)}")
        for name in ("Test Chapter", "Latest Chapter", "contest chapter"):
            sniffed = self._insert_regionless_chapter_4215(f"{name} {frappe.generate_hash(length=6)}")
            self.assertEqual(plain, sniffed, name)
        self.assertIn("Field 'region' is required", plain)
