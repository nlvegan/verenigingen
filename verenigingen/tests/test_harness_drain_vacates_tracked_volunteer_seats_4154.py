"""#4154: the harness drains vacate a tracked Volunteer's board seat on an UNtracked Chapter.

Since #2471/#3480 a Volunteer delete is refused while a Chapter Board Member row references
it. ``vacate_board_seats_of_chapters`` only reached seats whose ``parent`` was a tracked
Chapter, so a tracked Volunteer seated on a Chapter the test did not track kept its seat,
its delete was refused, and it leaked. The seats of volunteers the test did NOT track must
survive: only the test's own rows are removed.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.force_delete import force_delete, vacate_board_seats_of_chapters
from verenigingen.verenigingen.doctype.volunteer.volunteer import Volunteer


def _refuse_while_seated(self):
    """Stand-in for the #2471/#3480 refusal (open PR #3250, not on develop yet): a Volunteer
    delete raises while a Chapter Board Member row still references it, force included."""
    if frappe.db.exists("Chapter Board Member", {"volunteer": self.name}):
        frappe.throw("Volunteer still holds a board seat", frappe.LinkExistsError)


class TestDrainVacatesTrackedVolunteerSeats4154(EnhancedTestCase):
    def _untrack(self, doctype, name):
        """Take a record off every tracking list, as if the test never tracked it."""
        self.factory.created_documents = [
            d for d in self.factory.created_documents if (d["doctype"], d["name"]) != (doctype, name)
        ]
        self.factory.core.created_records = [
            d for d in self.factory.core.created_records if (d["doctype"], d["name"]) != (doctype, name)
        ]
        self._captured_inserts = [key for key in self._captured_inserts if tuple(key) != (doctype, name)]

    def _make_volunteer(self, label):
        from verenigingen.verenigingen.doctype.volunteer.volunteer import create_volunteer_from_member

        member = self.factory.create_member(
            first_name="Drain4154",
            last_name=label,
            email=f"drain4154.{label.lower()}.{frappe.generate_hash(length=8)}@example.org",
        )
        result = create_volunteer_from_member(member_name=member.name, create_user_account=False)
        return member.name, result.get("volunteer_name") or result.get("volunteer")

    def _seat(self, chapter_name, role_name, volunteer_name):
        chapter_doc = frappe.get_doc("Chapter", chapter_name)
        chapter_doc.append(
            "board_members",
            {
                "volunteer": volunteer_name,
                "chapter_role": role_name,
                "from_date": frappe.utils.today(),
                "is_active": 1,
            },
        )
        chapter_doc.save()

    def _create_scenario(self):
        """A tracked Volunteer and a bystander Volunteer, both seated on an UNtracked Chapter."""
        chapter = self.factory.create_chapter()
        self._untrack("Chapter", chapter.name)
        role_name = f"Drain4154 Role {frappe.generate_hash(length=6)}"
        frappe.get_doc(
            {"doctype": "Chapter Role", "role_name": role_name, "permissions_level": "Basic", "is_active": 1}
        ).insert(ignore_permissions=True)
        self._untrack("Chapter Role", role_name)
        own_member, own_volunteer = self._make_volunteer("Own")
        self.track_doc("Volunteer", own_volunteer)
        other_member, other_volunteer = self._make_volunteer("Other")
        for doctype, name in (("Member", other_member), ("Volunteer", other_volunteer)):
            self._untrack(doctype, name)
        self._seat(chapter.name, role_name, own_volunteer)
        self._seat(chapter.name, role_name, other_volunteer)
        frappe.db.commit()
        self.addCleanup(self._cleanup_scenario, chapter.name, role_name, other_member, other_volunteer)
        return chapter.name, own_member, own_volunteer, other_volunteer

    def _cleanup_scenario(self, chapter_name, role_name, other_member, other_volunteer):
        vacate_board_seats_of_chapters([chapter_name])
        for doctype, name in (
            ("Volunteer", other_volunteer),
            ("Member", other_member),
            ("Chapter", chapter_name),
            ("Chapter Role", role_name),
        ):
            force_delete(doctype, name)
        frappe.db.commit()

    def test_a_tracked_volunteer_seated_on_an_untracked_chapter_is_removed_with_no_leak(self):
        chapter_name, own_member, own_volunteer, _other = self._create_scenario()
        self.assertTrue(
            frappe.db.exists("Chapter Board Member", {"parent": chapter_name, "volunteer": own_volunteer}),
            "precondition: the seat exists",
        )

        with patch.object(Volunteer, "on_trash", _refuse_while_seated):
            self._drain_tracked_documents()
            self._drain_captured_inserts()

        self.assertEqual(self.leaked_records, [])
        self.assertFalse(frappe.db.exists("Volunteer", own_volunteer))
        self.assertFalse(frappe.db.exists("Member", own_member))
        self.assertFalse(
            frappe.db.exists("Chapter Board Member", {"volunteer": own_volunteer}),
            "no orphaned seat may be left on the untracked Chapter",
        )

    def test_a_seat_whose_volunteer_and_chapter_are_both_untracked_survives_the_drain(self):
        """Control: only the test's OWN volunteers lose their seats."""
        chapter_name, _member, _own, other_volunteer = self._create_scenario()

        self._drain_tracked_documents()
        self._drain_captured_inserts()

        self.assertTrue(frappe.db.exists("Volunteer", other_volunteer))
        self.assertTrue(
            frappe.db.exists("Chapter Board Member", {"parent": chapter_name, "volunteer": other_volunteer}),
            "the bystander's seat must not be vacated",
        )
