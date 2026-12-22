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
    def _untrack_4154(self, doctype, name, keep_captured=False):
        """Take a record off the tracking lists, IN PLACE: the insert-capture closure and the
        factory hold the original list objects, so rebinding would hide later inserts from the drain."""
        keep = lambda d: (d["doctype"], d["name"]) != (doctype, name)  # noqa: E731
        self.factory.created_documents[:] = [d for d in self.factory.created_documents if keep(d)]
        self.factory.core.created_records[:] = [d for d in self.factory.core.created_records if keep(d)]
        if not keep_captured:
            self._captured_inserts[:] = [k for k in self._captured_inserts if tuple(k) != (doctype, name)]

    def _clear_tracking_4154(self):
        """Empty both tracking lists IN PLACE (captured inserts stay), so the tracked drain has
        nothing and returns early. What was tracked is removed by cleanup instead."""
        records = self.factory.created_documents + self.factory.core.created_records
        for d in reversed(records):
            self.addCleanup(force_delete, d["doctype"], d["name"])
        self.factory.created_documents[:] = []
        self.factory.core.created_records[:] = []

    def _create_4154_volunteer_from_member(self, label):
        from verenigingen.verenigingen.doctype.volunteer.volunteer import create_volunteer_from_member

        member = self.factory.create_member(
            first_name="Drain4154",
            last_name=label,
            email=f"drain4154.{label.lower()}.{frappe.generate_hash(length=8)}@example.org",
        )
        result = create_volunteer_from_member(member_name=member.name, create_user_account=False)
        return member.name, result.get("volunteer_name") or result.get("volunteer")

    def _seat_volunteer_4154(self, chapter_name, role_name, volunteer_name):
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

    def _create_scenario(self, own="tracked"):
        """``own``: "tracked" (track_doc), "captured" (insert capture only), "captured_only" (the
        Member too: nothing is tracked at all). A tracked Volunteer and a bystander Volunteer, both seated on an UNtracked Chapter."""
        chapter = self.factory.create_chapter()
        self._untrack_4154("Chapter", chapter.name)
        role_name = f"Drain4154 Role {frappe.generate_hash(length=6)}"
        frappe.get_doc(
            {"doctype": "Chapter Role", "role_name": role_name, "permissions_level": "Basic", "is_active": 1}
        ).insert(ignore_permissions=True)
        self._untrack_4154("Chapter Role", role_name)
        own_member, own_volunteer = self._create_4154_volunteer_from_member("Own")
        if own == "tracked":
            self.track_doc("Volunteer", own_volunteer)
        else:
            self._untrack_4154("Volunteer", own_volunteer, keep_captured=True)
        other_member, other_volunteer = self._create_4154_volunteer_from_member("Other")
        for doctype, name in (("Member", other_member), ("Volunteer", other_volunteer)):
            self._untrack_4154(doctype, name)
        self._seat_volunteer_4154(chapter.name, role_name, own_volunteer)
        self._seat_volunteer_4154(chapter.name, role_name, other_volunteer)
        # The seats were inserted through the capture hook; this test models seats that
        # pre-date it, so the drain must find them by their Volunteer, not by capture order.
        for seat in frappe.get_all("Chapter Board Member", filters={"parent": chapter.name}, pluck="name"):
            self._untrack_4154("Chapter Board Member", seat)
        if own == "captured_only":
            self._clear_tracking_4154()
        frappe.db.commit()
        self.addCleanup(self._cleanup_scenario, chapter.name, role_name, other_member, other_volunteer)
        return chapter.name, own_member, own_volunteer, other_volunteer

    def _cleanup_scenario(self, chapter_name, role_name, other_member, other_volunteer):
        stuck_seats = vacate_board_seats_of_chapters([chapter_name])
        for doctype, name in (
            ("Volunteer", other_volunteer),
            ("Member", other_member),
            ("Chapter", chapter_name),
            ("Chapter Role", role_name),
        ):
            force_delete(doctype, name)
        frappe.db.commit()
        self.assertEqual(stuck_seats, [], "#4392: a seat this scenario's cleanup could not vacate")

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

    def _assert_own_volunteer_removed(self, own):
        chapter_name, own_member, own_volunteer, _other = self._create_scenario(own=own)
        self.assertIn(
            ("Volunteer", own_volunteer),
            [tuple(k) for k in self._captured_inserts],
            "precondition: the Volunteer was captured by the insert hook",
        )
        if own == "captured_only":
            self.assertEqual(
                (self.factory.created_documents, self.factory.core.created_records),
                ([], []),
                "precondition: nothing tracked, so _drain_tracked_documents returns early",
            )

        with patch.object(Volunteer, "on_trash", _refuse_while_seated):
            self._drain_tracked_documents()
            self._drain_captured_inserts()

        self.assertEqual(self.leaked_records, [])
        self.assertFalse(frappe.db.exists("Volunteer", own_volunteer))
        self.assertFalse(frappe.db.exists("Chapter Board Member", {"volunteer": own_volunteer}))

    def test_a_captured_only_volunteer_on_an_untracked_chapter_is_removed_with_no_leak(self):
        self._assert_own_volunteer_removed("captured")

    def test_a_volunteer_is_removed_when_nothing_at_all_is_tracked(self):
        self._assert_own_volunteer_removed("captured_only")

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
