"""#868: Member.volunteer_record must follow Volunteer.member (the authoritative, unique side).

Writers of the pair, all driven for real here as Administrator: Volunteer insert (the
factory creates it directly, which is not one of the two hand-written call sites), a staff
re-link of ``member``, clearing ``member``, and deleting the Volunteer. The members' ``user``
stays empty and account creation is skipped so no User/queue noise.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestMemberVolunteerRecordSync868(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._skip_868 = frappe.flags.get("skip_volunteer_account_creation")
        frappe.flags.skip_volunteer_account_creation = True
        self.member_a = self.create_test_member(first_name="Sync868a", last_name="Vol")
        self.member_b = self.create_test_member(first_name="Sync868b", last_name="Vol")

    def tearDown(self):
        frappe.flags.skip_volunteer_account_creation = self._skip_868
        super().tearDown()

    def _seed_pointer_868(self, member, volunteer):
        """Probe shortcut, stated: write the pointer the way the two hand-written call sites
        do (db.set_value), so the clear/delete tests start from the pre-fix real-world state
        whether or not insert already maintains it."""
        frappe.db.set_value("Member", member.name, "volunteer_record", volunteer.name, update_modified=False)

    def _record_868(self, member):
        return frappe.db.get_value("Member", member.name, "volunteer_record")

    def test_a_directly_created_volunteer_is_back_linked(self):
        volunteer = self.create_test_volunteer(member_name=self.member_a.name)
        self.assertEqual(self._record_868(self.member_a), volunteer.name)
        self.assertIsNone(self._record_868(self.member_b))  # control: a bystander stays empty

    def test_relinking_moves_the_back_link(self):
        volunteer = self.create_test_volunteer(member_name=self.member_a.name)
        volunteer.member = self.member_b.name
        volunteer.save()
        self.assertIsNone(self._record_868(self.member_a), "old member must be cleared")
        self.assertEqual(self._record_868(self.member_b), volunteer.name)

    def test_clearing_member_clears_the_back_link(self):
        volunteer = self.create_test_volunteer(member_name=self.member_a.name)
        self._seed_pointer_868(self.member_a, volunteer)
        volunteer.member = None
        volunteer.save()
        self.assertIsNone(self._record_868(self.member_a))

    def test_deleting_the_volunteer_clears_the_back_link(self):
        volunteer = self.create_test_volunteer(member_name=self.member_a.name)
        self._seed_pointer_868(self.member_a, volunteer)
        frappe.delete_doc("Volunteer", volunteer.name, force=False)
        self.assertFalse(frappe.db.exists("Volunteer", volunteer.name))
        self.assertIsNone(self._record_868(self.member_a))

    def test_a_delete_refused_by_another_link_leaves_the_back_link_intact(self):
        """on_trash runs before Frappe's link check; a refused delete must not strip the pointer."""
        volunteer = self.create_test_volunteer(member_name=self.member_a.name)
        activity = frappe.get_doc(
            {
                "doctype": "Volunteer Activity",
                "volunteer": volunteer.name,
                "activity_type": "Other",
                "role": "Helper868",
                "status": "Active",
                "start_date": frappe.utils.today(),
            }
        ).insert()
        self.factory.track_document("Volunteer Activity", activity.name, priority=0)
        with self.assertRaises(frappe.LinkExistsError):
            frappe.delete_doc("Volunteer", volunteer.name)
        self.assertTrue(frappe.db.exists("Volunteer", volunteer.name))
        self.assertEqual(self._record_868(self.member_a), volunteer.name)

    def test_a_forced_delete_past_another_link_clears_the_back_link(self):
        """force=True skips the link check, so on_trash sees a blocker and keeps the pointer;
        after_delete must then clear it, or the Member names a Volunteer that no longer exists."""
        volunteer = self.create_test_volunteer(member_name=self.member_a.name)
        activity = frappe.get_doc(
            {
                "doctype": "Volunteer Activity",
                "volunteer": volunteer.name,
                "activity_type": "Other",
                "role": "Helper868f",
                "status": "Active",
                "start_date": frappe.utils.today(),
            }
        ).insert()
        self.factory.track_document("Volunteer Activity", activity.name, priority=0)
        self._seed_pointer_868(self.member_a, volunteer)
        frappe.delete_doc("Volunteer", volunteer.name, force=True)
        self.assertFalse(frappe.db.exists("Volunteer", volunteer.name))
        self.assertIsNone(self._record_868(self.member_a))

    def test_a_pointer_naming_a_different_volunteer_is_not_cleared(self):
        """Control: a member whose pointer names ANOTHER volunteer keeps it when this one moves/dies.

        Probe shortcut, stated: the stale pointer is planted with db.set_value (it is the state
        a pre-fix site holds); it cannot be reached through the flows while member is unique.
        """
        other = self.create_test_volunteer(member_name=self.member_b.name)
        victim = self.create_test_volunteer(member_name=self.member_a.name)
        frappe.db.set_value("Member", self.member_a.name, "volunteer_record", other.name, update_modified=False)
        victim.member = None
        victim.save()
        self.assertEqual(self._record_868(self.member_a), other.name, "re-link must not clear another's pointer")
        frappe.delete_doc("Volunteer", victim.name)
        self.assertEqual(self._record_868(self.member_a), other.name, "delete must not clear another's pointer")
