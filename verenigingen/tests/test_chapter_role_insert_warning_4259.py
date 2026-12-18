"""#4259: inserting a chair Chapter Role must not warn that chapters were "NOT updated".

Frappe runs on_update on insert too, where has_value_changed("is_chair") reads True for a new
doc. A brand-new role cannot sit on any board yet, so there is nothing to propagate; but a
writer holding only a bare role (cannot clear the HIGH gate) was told "Chapters using this role
were NOT updated" and an Error Log row was written, for a propagation that has nothing to do.
The warning stays for a real later flip of is_chair (see
test_chapter_role_on_update_permission_gate). Real insert as a bare System Manager.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestChapterRoleInsertWarning4259(EnhancedTestCase):
    def _insert_chair_role_4259(self, **values):
        role = frappe.get_doc(
            {
                "doctype": "Chapter Role",
                "role_name": f"Test Chair Insert 4259 {self.uid}",
                "permissions_level": "Admin",
                "is_chair": 1,
                "is_active": 1,
                **values,
            }
        )
        with self.as_role(["System Manager"]):
            role.insert()
        self.factory.track_document("Chapter Role", role.name, priority=3)
        return role

    def _new_messages_4259(self, before):
        return " ".join(str(m) for m in (frappe.message_log or [])[before:]).lower()

    def test_inserting_a_chair_role_as_a_bare_role_writer_shows_no_not_updated_warning(self):
        before = len(frappe.message_log or [])
        self._insert_chair_role_4259()
        self.assertNotIn("not updated", self._new_messages_4259(before))

    def test_inserting_a_chair_role_as_a_bare_role_writer_logs_no_deferred_error(self):
        errors_before = frappe.db.count("Error Log", {"method": "Chapter Role Update Deferred"})
        self._insert_chair_role_4259()
        self.assertEqual(
            frappe.db.count("Error Log", {"method": "Chapter Role Update Deferred"}), errors_before
        )

    def test_control_flipping_is_chair_later_still_warns_a_bare_role_writer(self):
        self.expectErrorLog("Chapter Role Update Deferred")
        role = self._insert_chair_role_4259(is_chair=0)
        errors_before = frappe.db.count("Error Log", {"method": "Chapter Role Update Deferred"})
        before = len(frappe.message_log or [])
        with self.as_role(["System Manager"]):
            role = frappe.get_doc("Chapter Role", role.name)
            role.is_chair = 1
            role.save()
        self.assertIn("not updated", self._new_messages_4259(before))
        self.assertEqual(
            frappe.db.count("Error Log", {"method": "Chapter Role Update Deferred"}), errors_before + 1
        )
