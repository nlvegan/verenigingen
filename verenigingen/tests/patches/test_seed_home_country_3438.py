"""#3438: the patch seeds Verenigingen Settings.home_country only where it is empty.

Existing-site state is built by writing/deleting the `tabSingles` row; `execute` is called directly (probe
shortcut, stated). Nothing here commits, so the class-level rollback restores the stored value.
"""

import importlib

import frappe
from frappe.modules import patch_handler
from frappe.tests.utils import FrappeTestCase

from verenigingen.setup import patch_fragments

DOCTYPE = "Verenigingen Settings"
PATCH = "verenigingen.patches.v2_2.seed_home_country_3438"


def _stored_home_country():
    return frappe.db.get_value(
        "Singles", {"doctype": DOCTYPE, "field": "home_country"}, "value", order_by=None
    )


def _run_home_country_patch():
    importlib.import_module(PATCH).execute()


class TestSeedHomeCountry3438(FrappeTestCase):
    def test_patch_is_registered_as_a_post_model_sync_fragment(self):
        patch_fragments.install()
        registered = patch_handler.get_patches_from_app("verenigingen")
        self.assertIn(PATCH, registered)

    def test_an_empty_stored_value_is_seeded_with_netherlands(self):
        frappe.db.delete("Singles", {"doctype": DOCTYPE, "field": "home_country"})
        _run_home_country_patch()
        self.assertEqual(_stored_home_country(), "Netherlands")

    def test_a_blank_stored_value_is_seeded_too(self):
        frappe.db.set_single_value(DOCTYPE, "home_country", "")
        _run_home_country_patch()
        self.assertEqual(_stored_home_country(), "Netherlands")

    def test_a_value_already_set_is_never_overwritten(self):
        frappe.db.set_single_value(DOCTYPE, "home_country", "Belgium")
        _run_home_country_patch()
        self.assertEqual(_stored_home_country(), "Belgium")
