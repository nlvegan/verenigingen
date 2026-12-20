"""#3603 - merging duplicates must repoint Link references before deleting.

`DuplicateMerger._update_references` asked `frappe.db.table_exists` about
`tab<Doctype>`, but `table_exists` adds the `tab` prefix itself, so the check was
always False and the reference UPDATE never ran. The generic merge path then
deleted the duplicate (`force=True`) and left every Link to it dangling.

Retargeted for #3618: `merge_duplicate_group` now accepts only Sales Invoice, Purchase
Invoice, Customer and Supplier (maintainer ruling 2026-12-03), and none of those reaches
`_update_references` (parties go to `_merge_party`, invoices to `_merge_invoice`). The
reference-repointing helper is therefore exercised directly, with Brand as the doctype and
Item.brand as the referencing Link field, and the entry point is asserted to REFUSE Brand
without touching any row.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.migration.migration_duplicate_detection import (
    DuplicateMerger,
    merge_duplicate_group,
)


class TestDuplicateMergeRepointsReferences(EnhancedTestCase):
    def _brand(self, name):
        doc = frappe.get_doc({"doctype": "Brand", "brand": name}).insert()
        self.track_doc("Brand", doc.name)
        return doc.name

    def _item_linking_to(self, code, brand):
        doc = frappe.get_doc(
            {
                "doctype": "Item",
                "item_code": code,
                "item_name": code,
                "item_group": "All Item Groups",
                "stock_uom": "Nos",
                "is_stock_item": 0,
                "brand": brand,
            }
        ).insert()
        self.track_doc("Item", doc.name)
        return doc.name

    def test_merge_repoints_links_to_survivor_and_spares_other_records(self):
        survivor = self._brand("_T3603 Survivor")
        duplicate = self._brand("_T3603 Duplicate")
        unrelated = self._brand("_T3603 Unrelated")
        pointing_at_duplicate = self._item_linking_to("_T3603-ITEM-DUP", duplicate)
        pointing_at_survivor = self._item_linking_to("_T3603-ITEM-SURV", survivor)
        pointing_at_unrelated = self._item_linking_to("_T3603-ITEM-OTHER", unrelated)

        DuplicateMerger()._update_references("Brand", duplicate, survivor)

        self.assertEqual(frappe.db.get_value("Item", pointing_at_duplicate, "brand"), survivor)
        # Controls: rows that did not point at the duplicate are untouched.
        self.assertEqual(frappe.db.get_value("Item", pointing_at_survivor, "brand"), survivor)
        self.assertEqual(frappe.db.get_value("Item", pointing_at_unrelated, "brand"), unrelated)
        self.assertTrue(frappe.db.exists("Brand", unrelated))

    def test_the_entry_point_refuses_brand_and_leaves_every_row_alone(self):
        survivor = self._brand("_T3603 Refused Survivor")
        duplicate = self._brand("_T3603 Refused Duplicate")
        pointing_at_duplicate = self._item_linking_to("_T3603-ITEM-REFUSED", duplicate)

        with self.assertRaises(frappe.PermissionError):
            merge_duplicate_group("Brand", survivor, [duplicate])

        self.assertTrue(frappe.db.exists("Brand", duplicate))
        self.assertEqual(frappe.db.get_value("Item", pointing_at_duplicate, "brand"), duplicate)
