#!/usr/bin/env python3
"""
Tests for verenigingen.email.email_group_sync.

This module keeps Frappe Email Groups (the newsletter distribution lists) in step
with Member status and consent. Two entrypoints matter:

  * `scheduled_email_group_sync` - daily scheduler job
    (verenigingen/hooks/scheduler.py:26), gated behind the
    `enable_email_group_sync` flag on Verenigingen Settings.
  * `sync_member_on_change` - Member document hook
    (verenigingen/hooks/doc_events.py:66).

The privacy-relevant property is symmetric: a member who is Active AND accepts
optional communications must be IN the list, and a member who is not must be OUT
of it - and an explicit newsletter unsubscribe must survive both directions.

`sync_email_groups_manually()` calls frappe.db.commit(), so the tests that go
through it rely on EnhancedTestCase's insert-capture teardown to drain the
committed rows rather than on transaction rollback.
"""

import unittest
from unittest.mock import patch

import frappe

from verenigingen.email.email_group_sync import (
    add_to_email_group,
    get_email_group_stats,
    remove_from_email_group,
    scheduled_email_group_sync,
    sync_email_groups_manually,
    sync_member_on_change,
)
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_history_manager_row_lock import row_is_locked_from_another_connection
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

ACTIVE_MEMBERS_GROUP_TITLE = "Active Members"


class EmailGroupMixin:
    def _setup_groups(self):
        self.marker = f"egs{self.uid}"
        self.group = self._ensure_group(f"EGS Test Group {self.uid}", track=True)

    def _ensure_group(self, title, track=False):
        existing = frappe.db.get_value("Email Group", {"title": title}, "name")
        if existing:
            return existing
        doc = frappe.get_doc({"doctype": "Email Group", "title": title})
        doc.insert()
        if track:
            self.track_doc("Email Group", doc.name)
        return doc.name

    def _member(self, tag, **kwargs):
        kwargs.setdefault("accepts_optional_communications", 1)
        email = f"{tag}.{self.marker}@example.com"
        member = self.create_test_member(
            first_name=tag.replace(".", "").title(), last_name=f"Egs{self.uid}", email=email, **kwargs
        )
        self.assertEqual(member.email, email, "factory mangled the test email")
        return member

    def _everywhere_4731(self, tag):
        """A member who belongs in all three kinds of synced group."""
        chapter = self.create_test_chapter(chapter_name=f"EGS {tag} {self.uid}")
        chapter_group = self._ensure_group(f"{chapter.name} - All Members", track=True)
        volunteers = self._ensure_group("All Volunteers")
        member = self._member(tag)
        frappe.get_doc(
            {
                "doctype": "Chapter Member",
                "parenttype": "Chapter",
                "parentfield": "members",
                "parent": chapter.name,
                "member": member.name,
                "enabled": 1,
                "status": "Active",
            }
        ).db_insert()
        self.create_test_volunteer(member_name=member.name, status="Active")
        return member, (self.active_group, chapter_group, volunteers)

    def _rows(self, group=None):
        return frappe.get_all(
            "Email Group Member",
            filters={"email_group": group or self.group},
            fields=["name", "email", "unsubscribed"],
        )

    def _emails_in_group(self, group=None):
        return {r.email for r in self._rows(group)}


class TestEmailGroupMembershipPrimitives(EmailGroupMixin, EnhancedTestCase):
    """add_to_email_group / remove_from_email_group - the two write primitives."""

    def setUp(self):
        super().setUp()
        self._setup_groups()

    def test_adding_creates_a_subscribed_row(self):
        add_to_email_group(f"new.{self.marker}@example.com", self.group)

        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].email, f"new.{self.marker}@example.com")
        self.assertEqual(rows[0].unsubscribed, 0)

    def test_adding_twice_does_not_duplicate_the_recipient(self):
        """A repeated sync must not make the member receive two copies."""
        email = f"dup.{self.marker}@example.com"

        add_to_email_group(email, self.group)
        add_to_email_group(email, self.group)

        self.assertEqual(len(self._rows()), 1)

    def test_re_adding_does_not_resurrect_an_explicit_unsubscribe(self):
        """Someone who hit 'unsubscribe' must stay unsubscribed across syncs."""
        email = f"unsub.{self.marker}@example.com"
        add_to_email_group(email, self.group)
        row = self._rows()[0]
        frappe.db.set_value("Email Group Member", row.name, "unsubscribed", 1)

        add_to_email_group(email, self.group)

        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].unsubscribed, 1, "a sync re-subscribed someone who had unsubscribed")

    def test_removing_deletes_the_membership(self):
        email = f"rm.{self.marker}@example.com"
        add_to_email_group(email, self.group)

        remove_from_email_group(email, self.group)

        self.assertEqual(self._rows(), [])

    def test_removing_keeps_a_row_that_records_an_unsubscribe(self):
        """The row IS the unsubscribe: deleting it lets the next add subscribe the address again (#4731)."""
        email = f"rmunsub.{self.marker}@example.com"
        add_to_email_group(email, self.group)
        frappe.db.set_value("Email Group Member", self._rows()[0].name, "unsubscribed", 1)

        remove_from_email_group(email, self.group)

        self.assertEqual([(r.email, r.unsubscribed) for r in self._rows()], [(email, 1)])

    def test_removing_a_non_member_is_a_silent_no_op(self):
        """Sync loops call remove blindly; it must not raise or log."""
        with self.assertNoErrorLog():
            remove_from_email_group(f"ghost.{self.marker}@example.com", self.group)

        self.assertEqual(self._rows(), [])

    def test_membership_is_scoped_to_one_group(self):
        other_group = self._ensure_group(f"EGS Other Group {self.uid}", track=True)
        email = f"scoped.{self.marker}@example.com"
        add_to_email_group(email, self.group)

        self.assertEqual(self._emails_in_group(self.group), {email})
        self.assertNotIn(email, self._emails_in_group(other_group))


class TestSyncMemberOnChange(EmailGroupMixin, EnhancedTestCase):
    """The per-member reconciliation called from the Member hook."""

    def setUp(self):
        super().setUp()
        self._setup_groups()
        self.active_group = self._ensure_group(ACTIVE_MEMBERS_GROUP_TITLE)

    def test_active_consenting_member_is_added(self):
        member = self._member("syncin")

        result = sync_member_on_change(member)

        self.assertTrue(result["success"])
        self.assertIn(member.email, self._emails_in_group(self.active_group))

    def test_opting_out_removes_the_member_from_the_list(self):
        """The core privacy path: withdrawing consent must take effect."""
        member = self._member("syncout")
        sync_member_on_change(member)
        self.assertIn(member.email, self._emails_in_group(self.active_group))

        member.accepts_optional_communications = 0
        sync_member_on_change(member)

        self.assertNotIn(member.email, self._emails_in_group(self.active_group))

    def test_non_active_member_is_removed_from_the_list(self):
        member = self._member("syncquit")
        sync_member_on_change(member)

        member.status = "Quit"
        sync_member_on_change(member)

        self.assertNotIn(member.email, self._emails_in_group(self.active_group))

    def test_member_without_an_email_is_skipped_without_error(self):
        member = self._member("syncnomail")
        member.email = None

        with self.assertNoErrorLog():
            result = sync_member_on_change(member)

        self.assertTrue(result["success"])
        self.assertEqual(result["message"], "No email address")

    def test_chapter_group_membership_follows_the_members_chapters(self):
        """A member of a chapter that has a group is added to that group too."""
        chapter = self.create_test_chapter(chapter_name=f"EGS Chapter {self.uid}")
        chapter_group = self._ensure_group(f"{chapter.name} - All Members", track=True)
        member = self._member("syncchapter")
        chapter.append("members", {"member": member.name, "enabled": 1})
        chapter.save()
        member.reload()

        sync_member_on_change(member)

        self.assertIn(member.email, self._emails_in_group(chapter_group))

        member.accepts_optional_communications = 0
        sync_member_on_change(member)

        self.assertNotIn(
            member.email,
            self._emails_in_group(chapter_group),
            "opting out did not remove the member from their chapter list",
        )


class TestOptOutKeepsTheUnsubscribeRecord(EmailGroupMixin, EnhancedTestCase):
    """An opt-out/opt-in round trip must not re-subscribe someone (#4731).

    The Email Group Member row is where Frappe records an explicit newsletter
    unsubscribe, so `sync_member_on_change` may not delete a row that holds one:
    the opt-in would insert a fresh row with `unsubscribed: 0`.
    """

    def setUp(self):
        super().setUp()
        self._setup_groups()
        self.active_group = self._ensure_group(ACTIVE_MEMBERS_GROUP_TITLE)

    def test_explicit_unsubscribe_survives_an_opt_out_opt_in_round_trip(self):
        member = self._member("roundtrip")
        sync_member_on_change(member)
        row = frappe.db.get_value(
            "Email Group Member", {"email": member.email, "email_group": self.active_group}, "name"
        )
        frappe.db.set_value("Email Group Member", row, "unsubscribed", 1)

        member.accepts_optional_communications = 0
        sync_member_on_change(member)
        member.accepts_optional_communications = 1
        sync_member_on_change(member)

        unsubscribed = frappe.db.get_value(
            "Email Group Member",
            {"email": member.email, "email_group": self.active_group},
            "unsubscribed",
        )
        self.assertEqual(unsubscribed, 1, "an explicit newsletter unsubscribe was silently reversed")


class TestMemberHookNeverFires(EmailGroupMixin, EnhancedTestCase):
    """Member email-group sync does not run on save — now by explicit decision.

    Originally this handler was registered under a Member `after_save` event that
    Frappe never dispatches (Document.run_post_save_methods() runs `on_update` and
    `on_change` only), so it silently never ran. That dead event key has since been
    removed from hooks/doc_events.py and is blocked by
    tests/test_hooks_modules.py::TestDocEventNamesAreDispatched.

    `sync_member_on_change` was deliberately NOT re-registered under the working
    events: unlike its scheduled twin, it is not behind `enable_email_group_sync`,
    so it would add unconditional DB writes to every Member save. It also still
    removes subscribers that were added by hand (#4731). (The other reason, that it
    cleared an explicit unsubscribe, is fixed: TestOptOutKeepsTheUnsubscribeRecord.)

    Consequence is unchanged for now: email-group membership is not maintained on
    member status/consent change, and the daily `scheduled_email_group_sync` is
    itself gated behind `enable_email_group_sync` (default 0).
    """

    def setUp(self):
        super().setUp()
        self._setup_groups()
        self.active_group = self._ensure_group(ACTIVE_MEMBERS_GROUP_TITLE)

    def test_handler_is_not_wired_to_any_member_event(self):
        """Guard: pins the deliberate non-registration.

        This fails the moment someone wires the handler up — which is the point:
        the open defects above must be fixed in the same change.
        """
        from verenigingen.hooks.doc_events import doc_events

        wired = [
            event
            for event, handlers in doc_events["Member"].items()
            if "verenigingen.email.email_group_sync.sync_member_on_change"
            in ([handlers] if isinstance(handlers, str) else handlers)
        ]
        self.assertEqual(
            [],
            wired,
            f"sync_member_on_change is now wired to Member {wired} — fix the "
            "open defects in the class docstring before enabling it, then update this test.",
        )

    # NOTE: an @unittest.expectedFailure test asserting that saving a Member syncs
    # their email group used to live here. It has been removed: the non-registration
    # is a deliberate decision (see class docstring), not a defect, so an xfail
    # asserting the opposite is misleading — the moment someone "fixed" it, the xfail
    # would report an unexpected success that reads as a regression.
    # test_handler_is_not_wired_to_any_member_event above is the correct pin.


class TestScheduledEmailGroupSync(EmailGroupMixin, EnhancedTestCase):
    """The daily scheduler job and its feature flag."""

    def setUp(self):
        super().setUp()
        self._setup_groups()
        self.active_group = self._ensure_group(ACTIVE_MEMBERS_GROUP_TITLE)

        # sync_email_groups_manually() calls frappe.db.commit(), which persists this
        # Singles write past the test transaction — and the EnhancedTestCase insert
        # capture does not cover Singles. Left on, the flag makes every later test and
        # every scheduler tick on this database rebuild the whole membership's email
        # groups. Restore whatever the site had.
        original_flag = frappe.db.get_single_value("Verenigingen Settings", "enable_email_group_sync")
        self.addCleanup(self._cleanup_sync_flag_4731, original_flag or 0)

    def _cleanup_sync_flag_4731(self, value):
        frappe.db.set_single_value("Verenigingen Settings", "enable_email_group_sync", value)
        # Committed: this runs after tearDown, so the class rollback would undo it and leave the
        # value the sync itself committed.
        frappe.db.commit()

    def test_entrypoint_is_registered_as_a_daily_scheduler_job(self):
        from verenigingen.hooks.scheduler import scheduler_events

        self.assertIn(
            "verenigingen.email.email_group_sync.scheduled_email_group_sync", scheduler_events["daily"]
        )

    def test_job_does_nothing_while_the_feature_flag_is_off(self):
        """The flag is the only guard against a full-membership list rebuild."""
        frappe.db.set_single_value("Verenigingen Settings", "enable_email_group_sync", 0)
        member = self._member("flagoff")
        before = self._emails_in_group(self.active_group)

        scheduled_email_group_sync()

        self.assertEqual(self._emails_in_group(self.active_group), before)
        self.assertNotIn(member.email, self._emails_in_group(self.active_group))

    def test_job_adds_opted_in_members_and_leaves_opted_out_ones_out(self):
        """With the flag on, the list must reflect status + consent exactly."""
        frappe.db.set_single_value("Verenigingen Settings", "enable_email_group_sync", 1)
        opted_in = self._member("flagin")
        opted_out = self._member("flagout", accepts_optional_communications=0)
        quit_member = self._member("flagquit")
        frappe.db.set_value("Member", quit_member.name, "status", "Quit", update_modified=False)

        scheduled_email_group_sync()

        emails = self._emails_in_group(self.active_group)
        self.assertIn(opted_in.email, emails)
        self.assertNotIn(opted_out.email, emails, "an opted-out member was added to the mailing list")
        self.assertNotIn(quit_member.email, emails, "a member who quit was added to the mailing list")

    def test_job_removes_a_member_who_opts_out_after_being_added(self):
        frappe.db.set_single_value("Verenigingen Settings", "enable_email_group_sync", 1)
        member = self._member("flagremove")
        scheduled_email_group_sync()
        self.assertIn(member.email, self._emails_in_group(self.active_group))

        frappe.db.set_value(
            "Member", member.name, "accepts_optional_communications", 0, update_modified=False
        )
        scheduled_email_group_sync()

        self.assertNotIn(member.email, self._emails_in_group(self.active_group))


class TestSyncNeverResubscribes(EmailGroupMixin, EnhancedTestCase):
    """The sync does not add someone who unsubscribed (#4731); its known limits are in the module docstring.

    Runs the admin button's endpoint, which works whatever `enable_email_group_sync` says;
    the scheduled job calls the same function.
    """

    def setUp(self):
        super().setUp()
        self._setup_groups()
        self.active_group = self._ensure_group(ACTIVE_MEMBERS_GROUP_TITLE)

    def _sync_4731(self):
        result = sync_email_groups_manually()
        self.assertFalse([e for e in result["errors"] if self.uid in e], result)
        return result

    def _state_4731(self, email, group=None):
        return frappe.db.get_value(
            "Email Group Member", {"email": email, "email_group": group or self.active_group}, "unsubscribed"
        )

    def _unsubscribe_4731(self, email, group=None):
        row = frappe.db.get_value(
            "Email Group Member", {"email": email, "email_group": group or self.active_group}, "name"
        )
        self.assertTrue(row, f"fixture: {email} is not in the group")
        frappe.db.set_value("Email Group Member", row, "unsubscribed", 1)
        return row

    def _change_email_4731(self, member, new_email):
        member = frappe.get_doc("Member", member.name)
        member.email = new_email
        # Under test Frappe skips the change history unless asked; a real save writes it.
        member.save(ignore_version=False)
        return member

    def test_leaving_and_returning_keeps_the_unsubscribe_in_every_synced_group(self):
        volunteers = self._ensure_group("All Volunteers")
        chapter = self.create_test_chapter(chapter_name=f"EGS Keep {self.uid}")
        chapter_group = self._ensure_group(f"{chapter.name} - All Members", track=True)
        member = self._member("keepunsub")
        # Written directly: a chapter save queues a welcome mail, and the sync commits, so it would stay behind.
        frappe.get_doc(
            {
                "doctype": "Chapter Member",
                "parenttype": "Chapter",
                "parentfield": "members",
                "parent": chapter.name,
                "member": member.name,
                "enabled": 1,
                "status": "Active",
            }
        ).db_insert()
        self.create_test_volunteer(member_name=member.name, status="Active")
        groups = (self.active_group, chapter_group, volunteers)
        self._sync_4731()
        for group in groups:
            self._unsubscribe_4731(member.email, group)

        frappe.db.set_value("Member", member.name, "accepts_optional_communications", 0)
        self._sync_4731()
        while_out = [self._state_4731(member.email, group) for group in groups]
        again = self._sync_4731()
        frappe.db.set_value("Member", member.name, "accepts_optional_communications", 1)
        self._sync_4731()

        self.assertEqual(while_out, [1, 1, 1], "the sync deleted a recorded unsubscribe")
        self.assertEqual([self._state_4731(member.email, group) for group in groups], [1, 1, 1])
        self.assertEqual((again["added"], again["removed"]), (0, 0), "kept rows were counted as changes")

    def test_an_address_that_differs_only_in_case_is_the_same_subscriber(self):
        member = self._member("casediff")
        add_to_email_group(member.email.upper(), self.active_group)
        row = frappe.db.get_value(
            "Email Group Member", {"email": member.email, "email_group": self.active_group}, "name"
        )

        self._sync_4731()

        self.assertTrue(frappe.db.exists("Email Group Member", row), "the sync removed an active member")

    def test_an_unsubscribe_follows_the_member_to_a_new_address(self):
        member = self._member("oldaddress")
        self._sync_4731()
        old_email = member.email
        self._unsubscribe_4731(old_email)
        new_email = f"newaddress.{self.marker}@example.com"
        member = self._change_email_4731(member, new_email)

        self._sync_4731()
        sync_member_on_change(member)

        self.assertIsNone(self._state_4731(new_email), "a changed address was subscribed again")
        self.assertEqual(self._state_4731(old_email), 1)

    def test_a_changed_address_without_an_unsubscribe_is_subscribed(self):
        """Control for the test above."""
        unrelated = self._member("unrelated")
        member = self._member("movesaway")
        self._sync_4731()
        self._unsubscribe_4731(unrelated.email)
        new_email = f"movedto.{self.marker}@example.com"
        member = self._change_email_4731(member, new_email)

        self._sync_4731()

        self.assertEqual(self._state_4731(new_email), 0)

    def test_a_global_email_unsubscribe_is_not_added(self):
        member = self._member("globalout")
        frappe.get_doc(
            {"doctype": "Email Unsubscribe", "email": member.email, "global_unsubscribe": 1}
        ).insert()

        self._sync_4731()

        self.assertIsNone(self._state_4731(member.email))

    def _campaign_4731(self, group):
        """An Email Campaign to a group. Written directly: its controller wants a Campaign with a schedule."""
        campaign = frappe.new_doc("Email Campaign")
        campaign.update({"email_campaign_for": "Email Group", "recipient": group, "status": "In Progress"})
        campaign.name = f"egs-campaign-{frappe.generate_hash(length=10)}"
        campaign.db_insert()
        self.track_doc("Email Campaign", campaign.name)
        return campaign.name

    def _click_unsubscribe_4731(self, email, doctype, name):
        """What the unsubscribe link in a mail does."""
        frappe.get_doc(
            {"doctype": "Email Unsubscribe", "email": email, "reference_doctype": doctype, "reference_name": name}
        ).insert()

    def test_a_campaign_unsubscribe_after_the_row_was_deleted_still_counts(self):
        member = self._member("lateclick")
        campaign = self._campaign_4731(self.active_group)
        self._sync_4731()
        frappe.db.set_value("Member", member.name, "status", "Suspended")
        self._sync_4731()
        self.assertIsNone(self._state_4731(member.email), "fixture: the row should be gone")

        self._click_unsubscribe_4731(member.email, "Email Campaign", campaign)
        frappe.db.set_value("Member", member.name, "status", "Active")
        self._sync_4731()

        self.assertIsNone(self._state_4731(member.email), "subscribed again after the campaign unsubscribe")

    def test_an_unsubscribe_from_something_else_does_not_block(self):
        other_campaign = self._member("othercampaign")
        other_document = self._member("otherdocument")
        other_group = self._member("othergroup")
        self._click_unsubscribe_4731(other_campaign.email, "Email Campaign", self._campaign_4731(self.group))
        self._click_unsubscribe_4731(other_document.email, "Member", other_document.name)
        add_to_email_group(other_group.email, self.group)
        self._unsubscribe_4731(other_group.email, self.group)
        moved = f"othergroupnew.{self.marker}@example.com"
        self._change_email_4731(other_group, moved)

        self._sync_4731()

        states = {e: self._state_4731(e) for e in (other_campaign.email, other_document.email, moved)}
        self.assertEqual(set(states.values()), {0}, states)

    def test_every_earlier_address_counts(self):
        """Oldest and most recent: looking at one Version only fails in one of them."""
        for unsubscribed_at in ("one", "two"):
            with self.subTest(unsubscribed_at=unsubscribed_at):
                one, two, three = (f"{n}of{unsubscribed_at}.{self.marker}@example.com" for n in ("one", "two", "three"))
                member = self._member(f"oneof{unsubscribed_at}")
                self._change_email_4731(member, two)
                self._change_email_4731(member, three)
                former = one if unsubscribed_at == "one" else two
                add_to_email_group(former, self.active_group)
                self._unsubscribe_4731(former)

                self._sync_4731()

                self.assertIsNone(self._state_4731(three))

    def test_every_member_who_shares_an_address_counts(self):
        """Both orders of creation and change, so that looking at one member only fails in one of them."""
        for order in (("mover", "plain"), ("plain", "mover")):
            with self.subTest(order=order):
                shared = f"sharedby{''.join(order)}.{self.marker}@example.com"
                for role in order:
                    member = self._member(f"{role}of{''.join(order)}")
                    if role == "mover":
                        add_to_email_group(member.email, self.active_group)
                        self._unsubscribe_4731(member.email)
                        self._change_email_4731(member, shared)
                    else:
                        frappe.db.set_value("Member", member.name, "email", shared)

                self._sync_4731()

                self.assertIsNone(self._state_4731(shared))

    def test_someone_elses_later_unsubscribe_of_a_former_address_does_not_block(self):
        leaver = self._member("takenover")
        former = leaver.email
        add_to_email_group(former, self.active_group)
        new_email = f"leaver.{self.marker}@example.com"
        self._change_email_4731(leaver, new_email)
        successor = self._member("successor")
        frappe.db.set_value("Member", successor.name, "email", former)
        self._unsubscribe_4731(former)

        self._sync_4731()

        self.assertEqual(self._state_4731(new_email), 0, "blocked by the unsubscribe of the next holder")
        self.assertEqual(self._state_4731(former), 1)

    def test_an_own_unsubscribe_counts_after_someone_else_took_the_address(self):
        leaver = self._member("ownbefore")
        former = leaver.email
        add_to_email_group(former, self.active_group)
        self._unsubscribe_4731(former)
        new_email = f"ownafter.{self.marker}@example.com"
        self._change_email_4731(leaver, new_email)
        successor = self._member("ownsuccessor")
        frappe.db.set_value("Member", successor.name, "email", former)

        self._sync_4731()

        self.assertIsNone(self._state_4731(new_email))

    def test_a_late_click_on_a_former_address_nobody_took_over_counts(self):
        """An old mail in the old mailbox: the click comes after the move, but it is still this person."""
        member = self._member("oldmailbox")
        add_to_email_group(member.email, self.active_group)
        new_email = f"newmailbox.{self.marker}@example.com"
        self._change_email_4731(member, new_email)
        self._unsubscribe_4731(member.email)

        self._sync_4731()

        self.assertIsNone(self._state_4731(new_email))

    def test_keeping_someone_out_for_a_former_address_is_reported_without_the_address(self):
        member = self._member("reported")
        add_to_email_group(member.email, self.active_group)
        self._unsubscribe_4731(member.email)
        self._change_email_4731(member, f"reportednew.{self.marker}@example.com")

        result = self._sync_4731()

        self.assertIn({"member": member.name, "email_group": self.active_group}, result["kept_out"])
        self.assertNotIn(self.marker, frappe.as_json(result["kept_out"]) + result["message"])
        self.assertIn(", 1 not added", result["message"])
        again = self._sync_4731()
        self.assertEqual((again["added"], again["removed"]), (0, 0), "a refusal was counted as a change")

    def test_a_refusal_for_the_current_address_is_reported_once_per_member(self):
        """Staff who re-subscribed someone after a campaign unsubscribe must see why it did not stick."""
        member, groups = self._everywhere_4731("resubscribed")
        for group in groups:
            self._click_unsubscribe_4731(member.email, "Email Campaign", self._campaign_4731(group))

        result = self._sync_4731()

        self.assertEqual(
            sorted(k["email_group"] for k in result["kept_out"] if k["member"] == member.name), sorted(groups)
        )
        self.assertIn(", 1 not added", result["message"], "one member in three groups is one member")

    def test_an_unsubscribe_from_one_synced_group_does_not_block_the_next(self):
        member, groups = self._everywhere_4731("onegroup")
        self._click_unsubscribe_4731(member.email, "Email Campaign", self._campaign_4731(groups[0]))

        self._sync_4731()

        self.assertEqual([self._state_4731(member.email, group) for group in groups], [None, 0, 0])

    def test_the_first_moment_of_an_unsubscribe_counts(self):
        """The row is edited after the address got a new holder; the campaign click was before that."""
        leaver = self._member("firstmoment")
        former = leaver.email
        add_to_email_group(former, self.active_group)
        self._click_unsubscribe_4731(former, "Email Campaign", self._campaign_4731(self.active_group))
        new_email = f"firstmomentnew.{self.marker}@example.com"
        self._change_email_4731(leaver, new_email)
        successor = self._member("firstmomentnext")
        frappe.db.set_value("Member", successor.name, "email", former)
        self._unsubscribe_4731(former)

        self._sync_4731()

        self.assertIsNone(self._state_4731(new_email))

    def test_an_earlier_address_in_capitals_counts(self):
        member = self._member("capitals")
        add_to_email_group(member.email, self.active_group)
        self._unsubscribe_4731(member.email)
        frappe.db.set_value("Member", member.name, "email", member.email.upper())
        new_email = f"capitalsnew.{self.marker}@example.com"
        self._change_email_4731(member, new_email)

        self._sync_4731()

        self.assertIsNone(self._state_4731(new_email))

    def test_an_unreadable_version_is_skipped_and_logged_once(self):
        member = self._member("badversion")
        moved = self._member("goodversion")
        names = []
        for data in ('{"changed": [["email"', '["email"]'):
            version = frappe.get_doc(
                {"doctype": "Version", "ref_doctype": "Member", "docname": member.name, "data": data}
            ).insert()
            names.append(version.name)
        add_to_email_group(moved.email, self.active_group)
        self._unsubscribe_4731(moved.email)
        moved_to = f"goodversionnew.{self.marker}@example.com"
        self._change_email_4731(moved, moved_to)

        with patch.object(frappe, "log_error") as log_error:
            self._sync_4731()

        self.assertEqual(self._state_4731(member.email), 0, "the sync did not go on")
        self.assertIsNone(self._state_4731(moved_to), "the readable history was lost")
        logged = [call for call in log_error.call_args_list if names[0] in str(call)]
        self.assertEqual(len(logged), 1, log_error.call_args_list)
        self.assertIn(names[1], str(logged[0]))


class TestSyncErrors(EmailGroupMixin, EnhancedTestCase):
    """A lost transaction stops the sync; another failure is reported and not counted (#4731)."""

    def setUp(self):
        super().setUp()
        self._setup_groups()
        self.active_group = self._ensure_group(ACTIVE_MEMBERS_GROUP_TITLE)

    def _assert_lock_error_4731(self, call, group, verb, code):
        def on_this_group(text, args):
            statement = text.lower()
            return verb in statement and "tabemail group member" in statement and group in f"{text} {args}"

        with driver_fault(code, predicate=on_this_group, rollback_sql="ROLLBACK") as fired:
            with self.assertRaises(NON_RESUMABLE_DB_ERRORS):
                call()
        self.assertTrue(fired, "the fault never fired")

    def test_a_lock_error_while_adding_leaves_the_sync(self):
        _member, groups = self._everywhere_4731("lockadd")
        for group in groups:
            with self.subTest(group=group):
                self._assert_lock_error_4731(sync_email_groups_manually, group, "insert", 1205)

    def test_a_lock_error_while_removing_leaves_the_sync(self):
        _member, groups = self._everywhere_4731("lockremove")
        for group in groups:
            with self.subTest(group=group):
                add_to_email_group(f"leaves.{self.marker}@example.com", group)
                self._assert_lock_error_4731(sync_email_groups_manually, group, "for update", 1205)

    def test_a_deadlock_leaves_the_scheduled_job(self):
        self._member("deadlockjob")
        with patch.object(frappe.db, "get_single_value", return_value=1):
            self._assert_lock_error_4731(scheduled_email_group_sync, self.active_group, "insert", 1213)

    def test_a_lock_error_leaves_sync_member_on_change(self):
        member = self._member("lockchange")
        self._assert_lock_error_4731(lambda: sync_member_on_change(member), self.active_group, "insert", 1205)

    def test_a_failed_change_is_reported_and_not_counted(self):
        add_to_email_group(f"stays.{self.marker}@example.com", self.group)
        row = self._rows()[0]
        frappe.db.set_value("Email Group Member", row.name, "email_group", self.active_group)

        with patch.object(frappe, "delete_doc", side_effect=frappe.ValidationError("refused")):
            result = sync_email_groups_manually()

        self.assertEqual(result["removed"], 0, result)
        self.assertFalse(result["success"])
        self.assertIn("refused", frappe.as_json(result["errors"]))

    def test_one_failing_address_does_not_stop_the_others(self):
        for tag in ("firstbad", "secondbad"):
            add_to_email_group(f"{tag}.{self.marker}@example.com", self.active_group)
        real, seen = frappe.delete_doc, []

        def fail_once(*args, **kwargs):
            seen.append(args)
            if len(seen) == 1:
                raise frappe.ValidationError("refused")
            return real(*args, **kwargs)

        with patch.object(frappe, "delete_doc", side_effect=fail_once):
            result = sync_email_groups_manually()

        self.assertEqual((len(seen), result["removed"]), (2, 1), result)

    def _create_committed_row_4731(self, email):
        add_to_email_group(email, self.group)
        frappe.db.commit()  # the other connection must see the row; the insert capture removes it
        return self._rows()[0].name

    def test_the_row_is_locked_between_the_check_and_the_delete(self):
        email = f"locked.{self.marker}@example.com"
        row = self._create_committed_row_4731(email)
        seen = []

        def probe(doctype, name, **kwargs):
            seen.append(row_is_locked_from_another_connection(doctype, name))

        with patch.object(frappe, "delete_doc", side_effect=probe):
            remove_from_email_group(email, self.group)

        self.assertFalse(row_is_locked_from_another_connection("Email Group Member", "no-such-row"))
        self.assertEqual(seen, [True], "an unsubscribe could still land between the check and the delete")


class TestEmailGroupStats(EmailGroupMixin, EnhancedTestCase):
    """get_email_group_stats() - the admin-facing summary."""

    def setUp(self):
        super().setUp()
        self._setup_groups()

    def _my_stats(self):
        groups = get_email_group_stats()["groups"]
        return next(g for g in groups if g["name"] == self.group)

    def test_subscribed_and_unsubscribed_are_counted_separately(self):
        add_to_email_group(f"a.{self.marker}@example.com", self.group)
        add_to_email_group(f"b.{self.marker}@example.com", self.group)
        row = frappe.db.get_value(
            "Email Group Member", {"email": f"b.{self.marker}@example.com", "email_group": self.group}, "name"
        )
        frappe.db.set_value("Email Group Member", row, "unsubscribed", 1)

        stats = self._my_stats()

        self.assertEqual(stats["member_count"], 1, "unsubscribed members must not count as recipients")
        self.assertEqual(stats["unsubscribed_count"], 1)
        self.assertEqual(stats["total_count"], 2)

    def test_an_empty_group_reports_zeroes(self):
        stats = self._my_stats()

        self.assertEqual(
            (stats["member_count"], stats["unsubscribed_count"], stats["total_count"]), (0, 0, 0)
        )

    @unittest.expectedFailure
    def test_group_description_is_reported(self):
        """EXPECTED FAILURE - PRODUCT BUG: description is always None.

        email_group_sync.py:319 selects only ["name", "title"] from Email Group
        but line 334 reads `group.description`. frappe._dict returns None for a
        missing key instead of raising, so the admin summary silently shows no
        descriptions at all.
        """
        frappe.db.set_value("Email Group", self.group, "description", "Coverage probe description")

        self.assertEqual(self._my_stats()["description"], "Coverage probe description")
