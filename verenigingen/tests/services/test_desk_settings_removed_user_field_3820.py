# Copyright (c) 2026, Veganisme.org and contributors
# For license information, please see license.txt

"""#3820: frappe version-16 dropped ``User.list_sidebar``; a ``db_set`` on a column the
User table no longer has raises 1054 from the on_update hook and kills ``before_tests``.

Fault injection (stated, per the brief): the local frappe still HAS ``list_sidebar``, so
the removed column is simulated by adding a name the User meta does not have
(``DESK_PROPERTIES`` in ``verenigingen.utils.user_desk_settings`` is patched, nothing in
frappe). The flow itself is real: a real User save fires the real on_update hook.
"""

from unittest.mock import patch

import frappe

from verenigingen.services.member.account.user_role_profile_calculator import PROFILE_VOLUNTEER
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils import user_desk_settings

REMOVED_PROPERTY = "removed_in_v16_desk_property"


def _columns_the_user_table_has():
    # Independent of the fix under test, so the module also runs against unfixed code.
    meta = frappe.get_meta("User")
    return [p for p in user_desk_settings.DESK_PROPERTIES if meta.has_field(p)]


class TestDeskSettingsSkipRemovedUserFields(VereningingenTestCase):
    def _make_user_without_desk_settings(self):
        email = f"desk3820.{frappe.generate_hash(length=8)}@test.invalid"
        user = self.create_test_user(email, roles=["Verenigingen Member"])
        self.track_doc("User", user.name)
        for prop in _columns_the_user_table_has():
            frappe.db.set_value("User", user.name, prop, 0, update_modified=False)
        return user.name

    def test_save_survives_a_desk_property_the_user_table_no_longer_has(self):
        self.assertFalse(frappe.get_meta("User").has_field(REMOVED_PROPERTY), "fixture: absent field")
        user = self._make_user_without_desk_settings()
        props = tuple(_columns_the_user_table_has()) + (REMOVED_PROPERTY,)
        with patch.object(user_desk_settings, "DESK_PROPERTIES", props):
            # Filtered out by the meta check, not swallowed after a failed write.
            self.assertNotIn(REMOVED_PROPERTY, user_desk_settings.existing_desk_properties())
            doc = frappe.get_doc("User", user)
            doc.set("role_profiles", [{"role_profile": PROFILE_VOLUNTEER}])
            doc.save()  # 1054 Unknown column before the fix
        # Control: every property the table still has was enabled.
        existing = [p for p in props if p != REMOVED_PROPERTY]
        self.assertTrue(existing)
        for prop in existing:
            self.assertEqual(frappe.db.get_value("User", user, prop), 1, prop)

    def test_patch_query_survives_a_removed_property(self):
        from verenigingen.patches.v2_1 import enable_desk_settings_for_volunteers as patch_module

        user = self._make_user_without_desk_settings()
        doc = frappe.get_doc("User", user)
        doc.set("role_profiles", [{"role_profile": PROFILE_VOLUNTEER}])
        doc.flags.ignore_validate = True
        doc.save()
        for prop in _columns_the_user_table_has():
            frappe.db.set_value("User", user, prop, 0, update_modified=False)
        props = tuple(_columns_the_user_table_has()) + (REMOVED_PROPERTY,)
        # create=True: the unfixed patch module binds DESK_PROPERTIES at import and reads it
        # from there; the fixed one reads the helper in user_desk_settings and has no such name.
        with patch.object(user_desk_settings, "DESK_PROPERTIES", props), patch.object(
            patch_module, "DESK_PROPERTIES", props, create=True
        ):
            patch_module.execute()  # 1054 on get_all(fields=...) before the fix
        for prop in props[:-1]:
            self.assertEqual(frappe.db.get_value("User", user, prop), 1, prop)
