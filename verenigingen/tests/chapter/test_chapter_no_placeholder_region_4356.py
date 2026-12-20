# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""#4356: Chapter validation must refuse a missing region, not write a placeholder.

``auto_fix_required_fields`` used to write the Region "Unspecified Region" (no such
Region row exists) when an EXISTING chapter was saved regionless. That save passed
(``_validate_links`` runs before ``validate``) and every later save then failed with
LinkValidationError. It also gave a chapter whose name contains "test" the
introduction "This is a test chapter: <name>".

Real flow: ``Chapter.save`` / ``Chapter.insert`` -> ``validate`` -> auto-fix.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

PLACEHOLDER_REGION_4356 = "Unspecified Region"


class TestChapterNoPlaceholderRegion4356(EnhancedTestCase):
    def _existing_chapter_with_region_4356(self, label="Plainville"):
        name = f"{label} Chapter 4356 {frappe.generate_hash(length=6)}"
        self.ensure_test_chapter(name, {"region": f"Region 4356 {frappe.generate_hash(length=6)}"})
        return frappe.get_doc("Chapter", name)

    def test_existing_chapter_saved_regionless_is_refused_not_given_a_placeholder_4356(self):
        chapter = self._existing_chapter_with_region_4356()
        real_region = chapter.region
        self.assertTrue(frappe.db.exists("Region", real_region), "fixture must hold a real Region row")
        chapter.region = None
        with self.assertRaises(frappe.ValidationError) as ctx:
            chapter.save()
        self.assertIn("Field 'region' is required", str(ctx.exception))
        self.assertEqual(frappe.db.get_value("Chapter", chapter.name, "region"), real_region)
        self.assertFalse(frappe.db.exists("Region", PLACEHOLDER_REGION_4356))

    def test_test_named_existing_chapter_saved_regionless_is_refused_4356(self):
        chapter = self._existing_chapter_with_region_4356("Testament")
        chapter.region = None
        with self.assertRaises(frappe.ValidationError):
            chapter.save()

    def test_chapter_with_a_region_is_saved_untouched_4356(self):
        # Control with a real row: a regionless-refusal that refused everything would fail this.
        chapter = self._existing_chapter_with_region_4356()
        real_region = chapter.region
        chapter.save()
        self.assertEqual(frappe.db.get_value("Chapter", chapter.name, "region"), real_region)

    def test_test_named_chapter_gets_no_test_introduction_4356(self):
        chapter = self._existing_chapter_with_region_4356("Testament")
        chapter.introduction = None
        chapter.published = 0
        chapter.save()
        self.assertNotIn("This is a test chapter", chapter.introduction or "")
        # The generic placeholder is deliberately unchanged (needs a ruling, see #4356).
        self.assertEqual(chapter.introduction, "Chapter introduction will be added soon.")

    def test_plain_named_chapter_still_gets_the_generic_introduction_4356(self):
        chapter = self._existing_chapter_with_region_4356()
        chapter.introduction = None
        chapter.published = 0
        chapter.save()
        self.assertEqual(chapter.introduction, "Chapter introduction will be added soon.")
