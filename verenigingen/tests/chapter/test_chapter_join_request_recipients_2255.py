"""#2255: ``notify_chapter_board`` mails the requested chapter's ACTIVE board plus the configured national set.

Maintainer ruling (2026-12-02): the audience is the requested chapter's active board members PLUS a
configurable national recipient set resolved through the key-first notification registry
(``chapter_join_request_national``, Administrator excluded). The old site-wide
``role_profile_name LIKE '%Chapter%'`` fan-out (and #2255's second-profile widening of it) is gone: a
board member of ANOTHER chapter, or any holder of a Chapter profile who is not on this board, must not
learn who asked to join.

Fixtures are real flows: a board seat on the request's chapter or on ANOTHER chapter (which grants the
board role profile), a staff Team membership for the second-profile holder. Probe shortcuts: ``Member.user``
set with ``db_set`` (the link an account request writes), the seat's ``is_active`` flipped on a saved
Chapter row, and the national key's row policy edited on the Verenigingen Email Configuration (the
admin's own configuration step). Recipients are read from the Email Queue rows the real send writes.
"""

import frappe

from verenigingen.services.member.account.user_role_profile_calculator import (
    PROFILE_BOARD_MEMBER,
    get_user_role_profiles,
    sync_user_role_profile,
)
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.notification_state import own_notification_keys
from verenigingen.tests.utils.reminder_mail_state import (
    ensure_outgoing_email_account,
)

STAFF = "Verenigingen Staff"


class TestChapterJoinRequestRecipients2255(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        suffix = frappe.generate_hash(length=6)
        self.request_chapter = self.create_test_chapter(
            chapter_name=f"Req2255 {suffix}", postal_codes="5000-5499", published=1
        )
        self.other_chapter = self.create_test_chapter(
            chapter_name=f"Other2255 {suffix}", postal_codes="5500-5999", published=1
        )
        self.applicant = self.create_test_member(
            first_name="Applicant", last_name="S2255", status="Active"
        )
        # A fresh CI site has no default outgoing account, so EmailService would refuse to queue
        # anything; without this the module passed only on sites that carry a leaked one.
        ensure_outgoing_email_account(self)
        own_notification_keys(self, "chapter_join_request_submitted", "chapter_join_request_national")
        # Anchor: a real seat on the request's own chapter, so every send provably reaches someone.
        self.anchor = self._person_2255("Anchor")
        self.add_board_member_to_chapter(
            frappe.get_doc("Chapter", self.request_chapter.name),
            self.anchor.volunteer,
            self._chapter_role_2255(),
            email=self.anchor.email,
        )

    def tearDown(self):
        for user in [d["name"] for d in self._test_docs if d["doctype"] == "User"]:
            for employee in frappe.get_all("Employee", filters={"user_id": user}, pluck="name"):
                self.track_doc("Employee", employee)
        super().tearDown()

    # ------------------------------------------------------------------ helpers

    def _person_2255(self, label):
        email = f"jr2255.{label.lower()}.{frappe.generate_hash(length=8)}@test.invalid"
        user = self.create_test_user(email)
        self.track_doc("User", user.name)
        member = self.create_test_member(first_name=label, last_name="S2255", email=email, status="Active")
        member.db_set("user", user.name, update_modified=False)
        volunteer = self.create_test_volunteer(member=member.name)
        return frappe._dict(user=user.name, volunteer=volunteer.name, email=email)

    def _chapter_role_2255(self):
        name = f"Secretary {frappe.generate_hash(length=6)}"
        frappe.get_doc(
            {"doctype": "Chapter Role", "role_name": name, "permissions_level": "Basic", "is_active": 1}
        ).insert()
        self.track_doc("Chapter Role", name)
        return name

    def _staffer_2255(self, label):
        from verenigingen.setup import create_default_team_roles

        person = self._person_2255(label)
        sync_user_role_profile(person.user)
        create_default_team_roles()
        team = frappe.get_doc(
            {
                "doctype": "Team",
                "team_name": f"J2255 Staff {frappe.generate_hash(length=6)}",
                "status": "Active",
                "team_type": "Project Team",
                "start_date": frappe.utils.today(),
                "default_role_profile": STAFF,
                "is_association_wide": 1,
            }
        )
        team.insert()
        self.track_doc("Team", team.name)
        team.append(
            "team_members",
            {
                "volunteer": person.volunteer,
                "team_role": "Team Member",
                "from_date": frappe.utils.today(),
                "status": "Active",
            },
        )
        team.save()
        sync_user_role_profile(person.user)
        return person

    def _seat_on_other_chapter_2255(self, person):
        self.add_board_member_to_chapter(
            frappe.get_doc("Chapter", self.other_chapter.name),
            person.volunteer,
            self._chapter_role_2255(),
            email=person.email,
        )

    def _second_profile_holder_2255(self, label="Second"):
        person = self._staffer_2255(label)
        self._seat_on_other_chapter_2255(person)
        rows = frappe.get_all(
            "User Role Profile",
            filters={"parent": person.user, "parenttype": "User"},
            pluck="role_profile",
            order_by="idx asc",
        )
        self.assertEqual(rows[0], STAFF, "fixture: Staff is the FIRST profile")
        self.assertIn(PROFILE_BOARD_MEMBER, rows[1:], "fixture: the board profile is a LATER profile")
        self.assertEqual(frappe.db.get_value("User", person.user, "role_profile_name"), STAFF)
        return person

    @staticmethod
    def _drop_queue_2255(names):
        if names:
            frappe.db.delete("Email Queue Recipient", {"parent": ["in", names]})
            frappe.db.delete("Email Queue", {"name": ["in", names]})

    def _notified_2255(self):
        """Recipients of the Email Queue rows the real notify_chapter_board send wrote."""
        request = frappe.get_doc(
            {
                "doctype": "Chapter Join Request",
                "member": self.applicant.name,
                "chapter": self.request_chapter.name,
                "introduction": "2255",
            }
        )
        request.insert()
        self.track_doc("Chapter Join Request", request.name)
        queued = frappe.get_all(
            "Email Queue",
            filters={"reference_doctype": "Chapter Join Request", "reference_name": request.name},
            pluck="name",
        )
        self._drop_queue_2255(queued)
        request.notify_chapter_board()
        queued = frappe.get_all(
            "Email Queue",
            filters={"reference_doctype": "Chapter Join Request", "reference_name": request.name},
            pluck="name",
        )
        recipients = set(
            frappe.get_all("Email Queue Recipient", filters={"parent": ["in", queued or [""]]}, pluck="recipient")
        )
        self._drop_queue_2255(queued)
        self.assertIn(self.anchor.email, recipients, "control: the chapter's own board member got the mail")
        return recipients

    def _configure_national_2255(self, policy, **values):
        """Edit the national key's row the way an admin does in Verenigingen Email Configuration."""
        config = frappe.get_single("Verenigingen Email Configuration")
        row = next(r for r in config.notification_types if r.notification_key == "chapter_join_request_national")
        row.recipient_policy = policy
        for field, value in values.items():
            row.set(field, value)
        config.save()

    # ------------------------------------------------------------------ tests

    def test_other_chapter_board_member_is_not_notified(self):
        """RED on develop: the LIKE '%Chapter%' fan-out mailed every board seat holder site-wide."""
        other = self._person_2255("Other")
        self._seat_on_other_chapter_2255(other)
        self.assertEqual(get_user_role_profiles(other.user)[0], PROFILE_BOARD_MEMBER, "fixture: real seat")
        self.assertNotIn(other.email, self._notified_2255())

    def test_second_profile_chapter_holder_not_on_this_board_is_not_notified(self):
        holder = self._second_profile_holder_2255()
        self.assertNotIn(holder.email, self._notified_2255())

    def test_active_board_member_of_this_chapter_is_notified(self):
        """Control: the anchor (a real active seat on THIS chapter) is asserted inside _notified_2255."""
        second = self._person_2255("Second")
        self.add_board_member_to_chapter(
            frappe.get_doc("Chapter", self.request_chapter.name),
            second.volunteer,
            self._chapter_role_2255(),
            email=second.email,
        )
        self.assertIn(second.email, self._notified_2255())

    def test_inactive_board_member_of_this_chapter_is_not_notified(self):
        gone = self._person_2255("Gone")
        chapter = self.add_board_member_to_chapter(
            frappe.get_doc("Chapter", self.request_chapter.name),
            gone.volunteer,
            self._chapter_role_2255(),
            email=gone.email,
        )
        row = next(r for r in chapter.board_members if r.volunteer == gone.volunteer)
        row.is_active = 0
        row.to_date = frappe.utils.today()
        chapter.save()
        self.assertEqual(
            frappe.db.get_value("Chapter Board Member", row.name, "is_active"), 0, "fixture: seat is inactive"
        )
        self.assertNotIn(gone.email, self._notified_2255())

    def test_configured_national_recipient_is_notified_and_administrator_is_not(self):
        national = self._person_2255("National")
        self._configure_national_2255("Fixed", fixed_recipients=f"Administrator, {national.email}")
        notified = self._notified_2255()
        self.assertIn(national.email, notified)
        self.assertNotIn("Administrator", notified)
        self.assertNotIn(frappe.db.get_value("User", "Administrator", "email"), notified)

    def test_national_set_follows_the_configuration(self):
        """The audience is the KEY's row, not a hard-coded role: repointing it moves who is mailed."""
        first, second = self._person_2255("NatA"), self._person_2255("NatB")
        self._configure_national_2255("Fixed", fixed_recipients=first.email)
        notified = self._notified_2255()
        self.assertIn(first.email, notified)
        self.assertNotIn(second.email, notified)

    def test_registry_declares_the_national_key(self):
        from verenigingen.notification_registry import NOTIFICATION_KEYS

        self.assertIn("chapter_join_request_national", NOTIFICATION_KEYS)
