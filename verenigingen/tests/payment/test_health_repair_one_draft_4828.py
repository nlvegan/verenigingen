"""#4828: the membership health repair makes at most one draft membership per member, and says what it did.

Every run used to insert a new draft for a member without an Active membership (twice in one run: once for the
membership and once more on the way to the dues schedule), and pointed `current_membership_plan` at the newest.

The repair commits per member, so these tests commit too and remove their own rows. Two REAL sessions run the
races, with `innodb_snapshot_isolation` OFF (MariaDB 10.6, CI) and ON (the 11.6+ default): with ON the server may
refuse the second session itself (1020, raised as QueryDeadlockError), which the repair reports as a lock error.
"""

import threading
from itertools import combinations_with_replacement, product
from unittest import mock

import MySQLdb
from rq.timeouts import JobTimeoutException

import frappe
import frappe.client
from frappe.desk.form.save import savedocs
from frappe.utils import add_days, add_months, today

from verenigingen.services.billing.dues_schedule_health_manager import (
    comprehensive_dues_health_maintenance,
    comprehensive_dues_schedule_health_check,
    sync_all_member_fields,
)
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.membership import test_member_check_then_insert_4630 as _sessions_4630
from verenigingen.verenigingen.doctype.membership.membership import Membership
from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule_hooks import (
    delete_dues_schedule_with_backlink_cleanup,
)

SCHEDULE = "Membership Dues Schedule"
WAIT = 40
WAITING = "draft_memberships_waiting"
NOT_MADE = "memberships_not_made"
MAKE_A_NEW_ONE = "make a new membership with the start date you want and submit it, then delete"
SUBMIT_THE_RIGHT_ONE = "first submit the one that is right, then delete the others"
LOCK_LOG_TITLE = "Dues Health Check Lock Error"


class _HealthRepairCase4828(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.membership_type = self.create_test_membership_type().name
        self.member = self._create_member_4828("Repair")
        self.other_member = self._create_member_4828("Bystander")
        self._create_committed_rows_4828()

    def tearDown(self):
        frappe.db.rollback()
        members = (self.member, self.other_member)
        frappe.db.set_value(
            "Member", {"name": ["in", members]}, {"current_membership_plan": None, "current_dues_schedule": None}
        )
        for name in frappe.get_all("Membership", filters={"member": ["in", members]}, pluck="name"):
            frappe.db.set_value("Membership", name, "docstatus", 2, update_modified=False)
            frappe.delete_doc("Membership", name, force=True, ignore_permissions=True)
        self._create_committed_rows_4828()
        super().tearDown()

    def _create_committed_rows_4828(self):
        """`_create_*` keeps this commit a recognised fixture-helper commit."""
        frappe.db.commit()

    def _create_member_4828(self, last_name):
        return self.create_test_member(
            first_name="Draft4828",
            last_name=last_name,
            status="Active",
            selected_membership_type=self.membership_type,
            member_since=today(),
        ).name

    def _create_member_values_4828(self, **values):
        frappe.db.set_value("Member", self.member, values)
        self._create_committed_rows_4828()

    def _create_draft_4828(self, member=None, membership_type=None, start_date=None):
        doc = frappe.get_doc(
            {
                "doctype": "Membership",
                "member": member or self.member,
                "membership_type": membership_type or self.membership_type,
                "start_date": start_date or today(),
            }
        ).insert()
        self._create_committed_rows_4828()
        return doc.name

    def _repair(self, *members):
        return comprehensive_dues_schedule_health_check(
            member_filter=list(members) or [self.member], fix_issues=True
        )

    def _memberships(self, member=None):
        """What is COMMITTED: a fresh snapshot, so nothing pending counts."""
        frappe.db.rollback()
        return frappe.get_all(
            "Membership",
            filters={"member": member or self.member},
            fields=["name", "status", "docstatus", "modified"],
            order_by="name asc",
        )

    def _names(self, member=None):
        return [row.name for row in self._memberships(member)]

    def _delete_memberships(self, *members):
        frappe.db.rollback()
        filters = {"member": ["in", members or [self.member]]}
        for name in frappe.get_all("Membership", filters=filters, pluck="name"):
            frappe.db.set_value("Membership", name, "docstatus", 2, update_modified=False)
            frappe.delete_doc("Membership", name, force=True, ignore_permissions=True)
        self._create_committed_rows_4828()

    def _assert_waiting(self, results, drafts, member=None):
        """Nothing made, nothing refused, and one line that names the member and every draft."""
        self.assertEqual(results["memberships_reconstructed"], 0)
        self.assertEqual(results["schedules_created"], 0)
        self.assertEqual(results["actions_taken"], [])
        self.assertEqual(results["errors"], [])
        self.assertEqual(results[NOT_MADE], [])
        self.assertEqual(len(results[WAITING]), 1, results[WAITING])
        for expected in (member or self.member, *drafts):
            self.assertIn(expected, results[WAITING][0])


class TestHealthRepairOneDraft4828(_HealthRepairCase4828):
    def test_a_second_run_changes_nothing(self):
        first = self._repair()
        rows = self._memberships()
        self.assertEqual([(r.status, r.docstatus) for r in rows], [("Draft", 0)])
        draft = rows[0].name
        self.assertEqual(first["memberships_reconstructed"], 1)
        self.assertEqual(len(first["actions_taken"]), 1, first["actions_taken"])
        for expected in ("draft", draft, self.member):
            self.assertIn(expected, first["actions_taken"][0])
        self.assertEqual((first["errors"], first[WAITING]), ([], []))
        member_before = frappe.db.get_value("Member", self.member, "*")

        second = self._repair()

        self.assertEqual(self._memberships(), rows)
        self.assertEqual(frappe.db.get_value("Member", self.member, "*"), member_before)
        self._assert_waiting(second, [draft])
        self.assertEqual(second["processing_summary"]["total_operations"], 0)

    def test_the_member_points_at_the_membership_only_once_it_is_submitted(self):
        self._repair()
        self.assertFalse(frappe.db.get_value("Member", self.member, "current_membership_plan"))

        (draft,) = self._names()
        frappe.get_doc("Membership", draft).submit()
        self._create_committed_rows_4828()

        plan, schedule = frappe.db.get_value(
            "Member", self.member, ["current_membership_plan", "current_dues_schedule"]
        )
        self.assertEqual(plan, draft)
        self.assertTrue(schedule, "the submit makes the dues schedule that the repair leaves out")
        after = self._repair()
        self.assertEqual((after[WAITING], after["errors"], after["memberships_reconstructed"]), ([], [], 0))

    def test_a_draft_that_somebody_else_made_is_reused(self):
        other_type = self.create_test_membership_type().name
        self.assertNotEqual(other_type, self.membership_type)
        draft = self._create_draft_4828(membership_type=other_type)
        self._assert_waiting(self._repair(), [draft])
        self.assertEqual(self._names(), [draft])

    def test_a_draft_of_another_member_does_not_count(self):
        foreign = self._create_draft_4828(member=self.other_member)
        results = self._repair()
        self.assertEqual(results["memberships_reconstructed"], 1)
        self.assertEqual(results[WAITING], [])
        self.assertEqual(len(self._names()), 1)
        self.assertEqual(self._names(self.other_member), [foreign])

    def test_several_drafts_are_kept_and_all_reported(self):
        drafts = [self._create_draft_4828() for _ in range(3)]
        results = self._repair()
        self._assert_waiting(results, drafts)
        self.assertIn(SUBMIT_THE_RIGHT_ONE, results[WAITING][0])
        self.assertNotIn("Expired", results[WAITING][0])
        self.assertEqual(self._names(), sorted(drafts))

    def test_drafts_left_next_to_an_active_membership_are_reported(self):
        active, leftover = self._create_draft_4828(), self._create_draft_4828()
        frappe.get_doc("Membership", active).submit()
        self._create_committed_rows_4828()
        results = self._repair()
        self._assert_waiting(results, [leftover, active])
        self.assertEqual(self._names(), sorted([active, leftover]))
        self.assertEqual(frappe.db.get_value("Member", self.member, "current_membership_plan"), active)

    def test_a_leftover_draft_does_not_stop_the_dues_schedule_repair(self):
        active, leftover = self._create_draft_4828(), self._create_draft_4828()
        frappe.get_doc("Membership", active).submit()
        frappe.db.set_value("Membership Dues Schedule", {"member": self.member}, "status", "Cancelled")
        minimum = frappe.db.get_value("Membership Type", self.membership_type, "minimum_amount")
        frappe.db.set_value("Member", self.member, "dues_rate", minimum)
        self._create_committed_rows_4828()
        results = self._repair()
        self.assertEqual((results["schedules_created"], results["errors"]), (1, []))
        self.assertEqual(len(results[WAITING]), 1, results[WAITING])
        self.assertIn(leftover, results[WAITING][0])

    def test_a_cancelled_membership_is_not_a_waiting_draft(self):
        cancelled = self._create_draft_4828()
        frappe.db.set_value("Membership", cancelled, {"docstatus": 2, "status": "Cancelled"})
        self._create_committed_rows_4828()
        results = self._repair()
        self.assertEqual((results["memberships_reconstructed"], results[WAITING]), (1, []))
        self.assertEqual(len(self._names()), 2)

    def test_a_refusal_is_reported_once_with_its_reason(self):
        frappe.db.set_value("Member", self.member, "selected_membership_type", None)
        self._create_committed_rows_4828()
        results = self._repair()
        self.assertEqual(len(results["errors"]), 1, results["errors"])
        self.assertIn(self.member, results["errors"][0])
        self.assertIn("no membership type", results["errors"][0])
        self.assertEqual((results[WAITING], results["actions_taken"], self._names()), ([], [], []))

    def test_a_refused_insert_is_reported_once_with_its_reason(self):
        pending = self._create_draft_4828()
        frappe.db.set_value("Membership", pending, {"docstatus": 1, "status": "Pending"})
        self._create_committed_rows_4828()
        results = self._repair()
        self.assertEqual(len(results["errors"]), 1, results["errors"])
        self.assertIn(self.member, results["errors"][0])
        self.assertIn("already has an active membership", results["errors"][0])
        self.assertEqual((results[WAITING], results["actions_taken"], self._names()), ([], [], [pending]))

    def test_a_draft_that_was_rolled_back_is_not_reported_as_made(self):
        with driver_fault(
            1064,
            predicate=lambda text, args: text.lower().startswith("release savepoint health_check_"),
            error_class=MySQLdb.ProgrammingError,
            message="injected ordinary error",
        ) as fired:
            results = self._repair(self.member, self.other_member)
        self.assertTrue(fired, "the fault never fired")
        self.assertEqual(self._names(), [])
        self.assertEqual(len([e for e in results["errors"] if self.member in e]), 1, results["errors"])
        # CONTROL: the next member is repaired, and only that one is reported.
        (made,) = self._names(self.other_member)
        self.assertEqual(results["memberships_reconstructed"], 1)
        self.assertEqual(len(results["actions_taken"]), 1, results["actions_taken"])
        self.assertIn(made, results["actions_taken"][0])


class TestHealthRepairLeavesTheDecisionToStaff4828(_HealthRepairCase4828):
    """No draft for a member who should not have one, and none that would be Expired once it is submitted:
    the member would keep no membership and no dues schedule, and the next run would make another draft."""

    def _assert_not_made(self, results, *expected):
        self.assertEqual((results["memberships_reconstructed"], results["actions_taken"]), (0, []))
        self.assertEqual((results["errors"], results[WAITING]), ([], []))
        self.assertEqual(len(results[NOT_MADE]), 1, results[NOT_MADE])
        for text in (self.member, *expected):
            self.assertIn(text, results[NOT_MADE][0])

    def _statuses(self):
        statuses = frappe.get_meta("Member").get_field("status").options.split("\n")
        self.assertIn("Active", statuses)
        self.assertGreater(len(statuses), 5)
        return statuses

    def test_only_an_active_member_gets_a_draft(self):
        for status in self._statuses():
            with self.subTest(status=status):
                self._delete_memberships()
                self._create_member_values_4828(status=status)
                results = self._repair()
                if status == "Active":
                    self.assertEqual((results["memberships_reconstructed"], results[NOT_MADE]), (1, []))
                    self.assertEqual(len(self._names()), 1)
                else:
                    self._assert_not_made(results, status)
                    self.assertEqual(self._names(), [])

    def test_staff_are_not_told_to_submit_the_draft_of_a_member_who_is_not_active(self):
        draft = self._create_draft_4828()
        for status in self._statuses():
            with self.subTest(status=status):
                self._create_member_values_4828(status=status)
                results = self._repair()
                self._assert_waiting(results, [draft])
                told = "check it and submit it" in results[WAITING][0]
                self.assertEqual(told, status == "Active", results[WAITING])
                self.assertEqual(f"status {status}" in results[WAITING][0], status != "Active")

    def test_no_draft_that_would_be_expired_once_it_is_submitted(self):
        member_since = add_months(today(), -30)
        self._create_member_values_4828(member_since=member_since)
        for _run in range(2):
            self._assert_not_made(self._repair(), self.membership_type, member_since, "Expired", "start date")
            self.assertEqual(self._names(), [])

    def test_the_draft_is_made_exactly_as_long_as_its_submit_gives_an_active_membership(self):
        last_day = add_months(today(), -12)
        self._create_member_values_4828(member_since=add_days(last_day, -1))
        self._assert_not_made(self._repair(), "Expired")

        self._create_member_values_4828(member_since=last_day)
        self.assertEqual(self._repair()["memberships_reconstructed"], 1)
        (name,) = self._names()
        doc = frappe.get_doc("Membership", name)
        doc.submit()
        self.assertEqual(doc.status, "Active")

    def test_the_period_of_the_membership_type_decides(self):
        """An old date is no problem for a lifetime membership without a minimum period."""
        frappe.db.set_value(
            "Membership Type", self.membership_type, {"billing_period": "Lifetime", "enforce_minimum_period": 0}
        )
        self._create_member_values_4828(member_since=add_months(today(), -30))
        self.assertEqual(self._repair()["memberships_reconstructed"], 1)

    def test_a_member_without_a_date_gets_a_draft_from_today(self):
        self._create_member_values_4828(member_since=None)
        self.assertEqual(self._repair()["memberships_reconstructed"], 1)
        (name,) = self._names()
        self.assertEqual(str(frappe.db.get_value("Membership", name, "start_date")), today())

    def test_a_waiting_draft_with_an_old_date_is_reported_as_such(self):
        old_date = add_months(today(), -30)
        old = self._create_draft_4828(start_date=old_date)
        results = self._repair()
        self._assert_waiting(results, [old])
        self.assertIn(f"submitting {old} gives a membership with status Expired", results[WAITING][0])
        self.assertIn(old_date, results[WAITING][0])
        self.assertIn(f"{MAKE_A_NEW_ONE} {old}", results[WAITING][0])
        self.assertNotIn("check it and submit it", results[WAITING][0])
        # CONTROL: that is what a submit does.
        doc = frappe.get_doc("Membership", old)
        doc.submit()
        self.assertEqual(doc.status, "Expired")

    def test_only_the_old_one_of_two_drafts_is_reported_as_old(self):
        old = self._create_draft_4828(start_date=add_months(today(), -30))
        good = self._create_draft_4828()
        results = self._repair()
        self._assert_waiting(results, [old, good])
        self.assertIn(f"submitting {old} gives a membership with status Expired", results[WAITING][0])
        self.assertNotIn(f"submitting {good}", results[WAITING][0])
        self.assertIn(SUBMIT_THE_RIGHT_ONE, results[WAITING][0])
        self.assertNotIn(MAKE_A_NEW_ONE, results[WAITING][0])

    def test_staff_are_not_told_to_submit_one_of_two_drafts_that_are_both_too_old(self):
        drafts = [self._create_draft_4828(start_date=add_months(today(), -30)) for _ in range(2)]
        results = self._repair()
        self._assert_waiting(results, drafts)
        self.assertIn(f"{MAKE_A_NEW_ONE} {', '.join(sorted(drafts))}", results[WAITING][0])
        self.assertNotIn(SUBMIT_THE_RIGHT_ONE, results[WAITING][0])

    def test_the_steps_for_a_draft_that_is_too_old_work_on_the_form(self):
        """Follows the line literally, with the calls of the form's own buttons, for a member who still points
        at the draft (as every run before #4828 left them)."""
        old = self._create_draft_4828(start_date=add_months(today(), -30))
        self._create_member_values_4828(current_membership_plan=old)
        self.assertIn(
            "make a new membership with the start date you want and submit it, then delete " + old,
            self._repair()[WAITING][0],
        )
        # CONTROL: why the line gives this order.
        with self.assertRaises(frappe.LinkExistsError):
            frappe.client.delete("Membership", old)
        frappe.db.rollback()

        form = {
            "doctype": "Membership",
            "name": "new-membership-4828",
            "__islocal": 1,
            "docstatus": 0,
            "member": self.member,
            "membership_type": self.membership_type,
            "start_date": today(),
        }
        savedocs(frappe.as_json(form), "Save")
        (new,) = [name for name in self._pending_names_4828() if name != old]
        savedocs(frappe.get_doc("Membership", new).as_json(), "Submit")
        frappe.client.delete("Membership", old)
        self._create_committed_rows_4828()

        self.assertEqual([(m.name, m.status, m.docstatus) for m in self._memberships()], [(new, "Active", 1)])
        self.assertEqual(frappe.db.get_value("Member", self.member, "current_membership_plan"), new)
        after = self._repair()
        self.assertEqual(
            [after[key] for key in (WAITING, NOT_MADE, "actions_taken", "errors")], [[], [], [], []]
        )

    def _pending_names_4828(self):
        """The member's memberships in this transaction, committed or not."""
        return frappe.get_all("Membership", filters={"member": self.member}, pluck="name")

    def test_a_waiting_draft_with_a_cancellation_date_is_reported_as_such(self):
        """`set_status` looks at the cancellation date first; only one that has come makes it Cancelled."""
        for days, status in ((-1, "Cancelled"), (0, "Cancelled"), (1, "Active")):
            with self.subTest(days=days):
                self._delete_memberships()
                draft = self._create_draft_4828()
                date = add_days(today(), days)
                frappe.db.set_value("Membership", draft, "cancellation_date", date)
                self._create_committed_rows_4828()
                results = self._repair()
                self._assert_waiting(results, [draft])
                line = results[WAITING][0]
                self.assertEqual("check it and submit it" in line, status == "Active", line)
                self.assertEqual(
                    f"submitting {draft} gives a membership with status Cancelled (cancellation date {date})" in line,
                    status == "Cancelled",
                    line,
                )
                self.assertEqual(f"{MAKE_A_NEW_ONE} {draft}" in line, status == "Cancelled", line)
                # CONTROL: that is what a submit does.
                doc = frappe.get_doc("Membership", draft)
                doc.submit()
                self.assertEqual(doc.status, status)

    def test_a_waiting_draft_that_cannot_be_submitted_because_of_its_type_is_named(self):
        gone = f"Deleted type {frappe.generate_hash(length=8)}"
        inactive = self.create_test_membership_type().name
        frappe.db.set_value("Membership Type", inactive, "is_active", 0)
        self._create_committed_rows_4828()
        for membership_type, reason, error in (
            (gone, "no longer exists", frappe.LinkValidationError),
            (inactive, "is not active", frappe.ValidationError),
        ):
            with self.subTest(reason):
                self._delete_memberships()
                draft = self._create_draft_4828()
                frappe.db.set_value("Membership", draft, "membership_type", membership_type)
                self._create_committed_rows_4828()
                results = self._repair()
                self._assert_waiting(results, [draft])
                line = results[WAITING][0]
                self.assertIn(f"{draft} cannot be submitted: membership type {membership_type} {reason}", line)
                self.assertIn(f"{MAKE_A_NEW_ONE} {draft}", line)
                self.assertNotIn("check it and submit it", line)
                # CONTROL: that is what a submit does.
                with self.assertRaises(error):
                    frappe.get_doc("Membership", draft).submit()

    def test_looking_at_a_draft_shows_no_messages_about_its_period(self):
        frappe.db.set_value("Membership Type", self.membership_type, "billing_period", "Monthly")
        self._create_draft_4828()
        frappe.clear_messages()
        frappe.flags.pop("renewal_message_new", None)
        self._repair()
        self.assertEqual(frappe.get_message_log(), [])
        self.assertFalse(frappe.flags.mute_messages)
        # A caller that had muted the messages itself keeps them muted.
        self.addCleanup(frappe.flags.pop, "mute_messages", None)
        frappe.flags.mute_messages = True
        self._repair()
        self.assertIs(frappe.flags.mute_messages, True)

    def _submit_and_cancel_4828(self, name):
        """A cancelled membership whose status is still Active, as the Cancel button left it before #4855."""
        doc = frappe.get_doc("Membership", name)
        doc.submit()
        doc.reload()
        doc.cancel()
        frappe.db.set_value("Membership", name, "status", "Active")
        self.assertEqual(frappe.db.get_value("Membership", name, ["status", "docstatus"]), ("Active", 2))

    def test_the_member_keeps_pointing_at_the_active_membership_and_not_at_a_cancelled_one(self):
        """The invoice run copies `current_membership_plan` to the next invoice."""
        older, newer = self._create_draft_4828(), self._create_draft_4828()
        self._submit_and_cancel_4828(newer)
        frappe.get_doc("Membership", older).submit()
        self._create_committed_rows_4828()
        self.assertEqual(frappe.db.get_value("Member", self.member, "current_membership_plan"), older)

        results = self._repair()

        self.assertEqual(frappe.db.get_value("Member", self.member, "current_membership_plan"), older)
        self.assertEqual((results["actions_taken"], results["errors"]), ([], []))
        # CONTROL: the sync still corrects a member who points at the cancelled one.
        self._create_member_values_4828(current_membership_plan=newer)
        self.assertEqual(self._repair()["fields_synchronized"], 1)
        self.assertEqual(frappe.db.get_value("Member", self.member, "current_membership_plan"), older)

    def test_a_membership_cancelled_on_its_form_is_not_active(self):
        """Cancelling on the form leaves the status at Active; only the docstatus says it is over."""
        cancelled = self._create_draft_4828()
        self._submit_and_cancel_4828(cancelled)
        self._create_committed_rows_4828()
        results = self._repair()
        self.assertEqual((results["memberships_reconstructed"], results[WAITING]), (1, []))
        self.assertEqual(len(self._names()), 2)


class TestHealthRepairAndLifetime4828(_HealthRepairCase4828):
    """A Lifetime membership has no dues schedule (#4450), and an amount of which it is not certain what may
    be billed gives none either (#4903). The repair makes no draft and no schedule in place of them."""

    def setUp(self):
        super().setUp()
        self.lifetime = self.create_test_membership_type().name
        frappe.db.set_value("Membership Type", self.lifetime, "billing_period", "Lifetime")
        self._create_committed_rows_4828()

    def tearDown(self):
        frappe.db.rollback()
        self._delete_schedules()
        super().tearDown()

    def _create_submitted_4828(self, membership_type):
        with mock.patch.dict(frappe.flags, {"allow_multiple_memberships": True}):
            doc = frappe.get_doc("Membership", self._create_draft_4828(membership_type=membership_type))
            doc.submit()
        self.assertEqual(doc.status, "Active")
        self._create_committed_rows_4828()
        return doc.name

    def _live_schedules(self):
        filters = {"member": self.member, "is_template": 0, "status": ["!=", "Cancelled"]}
        return frappe.get_all(SCHEDULE, filters=filters, fields=["membership", "dues_rate"])

    def _assert_nothing_to_do(self, results):
        self.assertEqual((results["errors"], results[WAITING], results[NOT_MADE]), ([], [], []))
        self.assertEqual((results["memberships_reconstructed"], results["schedules_created"]), (0, 0))

    def test_an_active_lifetime_membership_needs_no_repair(self):
        active = self._create_submitted_4828(self.lifetime)
        self._assert_nothing_to_do(self._repair())
        self.assertEqual((self._names(), self._live_schedules()), ([active], []))

    def test_a_missing_lifetime_membership_gets_one_draft_and_never_a_schedule(self):
        """Member for ten years. With a minimum period the app ends a Lifetime membership after a year, so
        such a draft is of no use; without one it lasts 50 years."""
        self._create_member_values_4828(
            selected_membership_type=self.lifetime, member_since=add_months(today(), -120)
        )
        frappe.db.set_value("Membership Type", self.lifetime, "enforce_minimum_period", 1)
        self._create_committed_rows_4828()
        results = self._repair()
        self.assertIn("would be Expired", results[NOT_MADE][0])
        self.assertEqual((self._names(), results["schedules_created"]), ([], 0))

        frappe.db.set_value("Membership Type", self.lifetime, "enforce_minimum_period", 0)
        self._create_committed_rows_4828()
        self.assertEqual(self._repair()["memberships_reconstructed"], 1)
        (draft,) = self._names()
        self._assert_waiting(self._repair(), [draft])
        frappe.get_doc("Membership", draft).submit()
        self._create_committed_rows_4828()
        self._assert_nothing_to_do(self._repair())
        self.assertEqual([(m.name, m.status) for m in self._memberships()], [(draft, "Active")])
        self.assertEqual(self._live_schedules(), [])

    def test_the_schedule_comes_from_the_billable_one_of_two_active_memberships(self):
        for lifetime_first in (True, False):
            with self.subTest(lifetime_first=lifetime_first):
                order = [self.lifetime, self.membership_type]
                names = {t: self._create_submitted_4828(t) for t in (order if lifetime_first else order[::-1])}
                self._delete_schedules()
                results = self._repair()
                self.assertEqual((results["errors"], results["schedules_created"]), ([], 1))
                (schedule,) = self._live_schedules()
                self.assertEqual(schedule.membership, names[self.membership_type])
                self.assertEqual(len(self._names()), 2)
                self._delete_schedules()
                self._create_member_values_4828(current_membership_plan=None)
                self._delete_memberships()

    def _delete_schedules(self):
        for name in frappe.get_all(SCHEDULE, filters={"member": self.member}, pluck="name"):
            delete_dues_schedule_with_backlink_cleanup(name, self.member)
        self._create_committed_rows_4828()

    def test_an_amount_that_was_agreed_for_lifetime_is_a_question_and_no_new_draft(self):
        self._create_submitted_4828(self.lifetime)
        frappe.db.set_value("Membership", {"member": self.member}, "status", "Expired")
        active = self._create_submitted_4828(self.membership_type)
        self._delete_schedules()
        self._create_member_values_4828(
            selected_membership_type=self.lifetime, application_custom_fee=500, dues_rate=500
        )
        for _run in range(2):
            results = self._repair()
            self.assertEqual(len(results["errors"]), 1, results["errors"])
            self.assertIn("500", results["errors"][0])
            self.assertEqual((results["memberships_reconstructed"], results[WAITING]), (0, []))
        self.assertEqual((len(self._names()), self._live_schedules()), (2, []))
        self.assertIn(active, self._names())


class TestHealthRepairErrorsAndRaces4828(_HealthRepairCase4828):
    def setUp(self):
        super().setUp()
        self.expectErrorLog(LOCK_LOG_TITLE)

    def _modes(self):
        known = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
        return ["OFF", "ON"] if known else [None]

    def _session(self, body, mode=None):
        return _sessions_4630._Session4630(frappe.local.site, body, mode)

    def _assert_one_draft(self, a, b, mode):
        for session in (a, b):
            session.join(WAIT)
            self.assertFalse(session.is_alive(), "a session hangs")
            self.assertIsNone(session.error, repr(session.error))
        drafts = self._names()
        self.assertEqual(len(drafts), 1, f"A: {a.result}\nB: {b.result}")
        self.assertIn(drafts[0], a.result["actions_taken"][0])
        if mode == "ON" and b.result["errors"]:
            self.assertEqual(len(b.result["errors"]), 1)
            self.assertIn("skipped after a database lock error", b.result["errors"][0])
            self.assertEqual(b.result["actions_taken"], [])
        else:
            self._assert_waiting(b.result, drafts)

    def _repair_with_older_snapshot(self, body_a, mode, make_first=None):
        """B fixes its snapshot, A runs and commits, and only then B repairs."""
        self._delete_memberships()
        if make_first:
            make_first()
        b_ready, a_done = threading.Event(), threading.Event()

        def run_b(_session):
            frappe.get_all("Membership", filters={"member": self.member})  # fixes B's snapshot
            b_ready.set()
            assert a_done.wait(WAIT)
            return self._repair()

        a, b = self._session(lambda _s: body_a(), mode), self._session(run_b, mode)
        b.start()
        self.assertTrue(b_ready.wait(WAIT), repr(b.error))
        a.start()
        a.join(WAIT)
        a_done.set()
        b.join(WAIT)
        self.assertFalse(a.is_alive() or b.is_alive(), "a session hangs")
        self.assertIsNone(a.error, repr(a.error))
        self.assertIsNone(b.error, repr(b.error))
        return a, b

    def test_a_run_whose_snapshot_is_older_than_the_other_runs_commit(self):
        for mode in self._modes():
            with self.subTest(innodb_snapshot_isolation=mode):
                a, b = self._repair_with_older_snapshot(self._repair, mode)
                self._assert_one_draft(a, b, mode)

    def _assert_locked_or(self, results, mode):
        """True when the server itself refused the second session (snapshot isolation ON)."""
        if mode == "ON" and results["errors"]:
            self.assertIn("skipped after a database lock error", results["errors"][0])
            return True
        self.assertEqual((results["errors"], results["memberships_reconstructed"]), ([], 0))
        return False

    def test_a_membership_that_became_active_meanwhile_is_seen(self):
        def submit_membership():
            names = frappe.get_all("Membership", filters={"member": self.member}, pluck="name")
            frappe.get_doc("Membership", names[0] if names else self._create_draft_4828()).submit()

        # The repair's own snapshot shows no membership at all, or the same one still as a draft.
        for mode, make_first in product(self._modes(), (None, self._create_draft_4828)):
            with self.subTest(innodb_snapshot_isolation=mode, draft_first=bool(make_first)):
                self._create_member_values_4828(current_membership_plan=None)
                _a, b = self._repair_with_older_snapshot(submit_membership, mode, make_first)
                self.assertEqual([(m.status, m.docstatus) for m in self._memberships()], [("Active", 1)])
                self._assert_locked_or(b.result, mode)
                self.assertEqual((b.result[WAITING], b.result[NOT_MADE]), ([], []))

    def test_a_member_who_left_meanwhile_gets_no_draft(self):
        for mode in self._modes():
            with self.subTest(innodb_snapshot_isolation=mode):
                self._create_member_values_4828(status="Active")
                _a, b = self._repair_with_older_snapshot(
                    lambda: frappe.db.set_value("Member", self.member, "status", "Quit"), mode
                )
                self.assertEqual(self._names(), [])
                if not self._assert_locked_or(b.result, mode):
                    self.assertIn("status Quit", b.result[NOT_MADE][0])

    def test_what_a_lock_error_undid_is_not_reported(self):
        """The line of a member who is skipped goes with the rollback; the error is what remains."""
        draft = self._create_draft_4828()
        for report, status in ((WAITING, "Active"), (NOT_MADE, "Quit")):
            with self.subTest(report=report):
                self._create_member_values_4828(status=status)
                with driver_fault(
                    1213,
                    predicate=lambda text, args: text.lower().startswith("release savepoint health_check_"),
                    rollback_sql="ROLLBACK",
                ) as fired:
                    results = self._repair(self.member, self.other_member)
                self.assertTrue(fired, "the fault never fired")
                self.assertEqual(results[report], [])
                self.assertEqual(len(results["errors"]), 1, results["errors"])
                self.assertIn(f"{self.member} skipped after a database lock error", results["errors"][0])
            if report == WAITING:
                self.assertEqual(self._names(), [draft])
                self._delete_memberships()

    def test_two_runs_at_the_same_time(self):
        """A has looked for a draft and is making one when B starts."""
        real = Membership.set_renewal_date
        for mode in self._modes():
            with self.subTest(innodb_snapshot_isolation=mode):
                self._delete_memberships()
                a_inserts, resume_a = threading.Event(), threading.Event()

                def set_renewal_date(doc):
                    if threading.current_thread() is a and not a_inserts.is_set():
                        a_inserts.set()
                        assert resume_a.wait(WAIT)
                    return real(doc)

                a = self._session(lambda _s: self._repair(), mode)
                b = self._session(lambda _s: self._repair(), mode)
                # Mock justified: call-through spy that only pauses one session; the real code runs.
                with mock.patch.object(Membership, "set_renewal_date", set_renewal_date):
                    a.start()
                    self.assertTrue(a_inserts.wait(WAIT), repr(a.error))
                    b.start()
                    b.join(2)
                    self.assertTrue(b.is_alive(), "B did not wait for A: the race was not run")
                    resume_a.set()
                    self._assert_one_draft(a, b, mode)

    def _repair_after_a_failed_invoice(self, member):
        schedule = frappe.new_doc("Membership Dues Schedule")
        schedule.member = member
        schedule._trigger_health_reconstruction("membership_type is missing")

    def _insert_on_the_form(self, member):
        frappe.get_doc(
            {
                "doctype": "Membership",
                "member": member,
                "membership_type": self.membership_type,
                "start_date": today(),
            }
        ).insert()

    def test_repairs_of_different_members_do_not_hinder_each_other(self):
        """Both have looked for a membership before either asks for the naming counter.

        A locking read of the memberships of a member who has none locks the gap in the index, and the other
        member's new row goes into that same gap: 1213. Without snapshot isolation only: with it the server
        refuses whoever is second at the naming counter (1020), also between two forms.
        """
        mode = self._modes()[0]
        real = Membership.before_insert
        routes = (self._repair, self._repair_after_a_failed_invoice, self._insert_on_the_form)
        for route_a, route_b in combinations_with_replacement(routes, 2):
            with self.subTest(a=route_a.__name__, b=route_b.__name__):
                self._delete_memberships(self.member, self.other_member)
                both = threading.Barrier(2)

                def before_insert(doc):
                    real(doc)
                    both.wait(WAIT)

                a = self._session(lambda _s: route_a(self.member), mode)
                b = self._session(lambda _s: route_b(self.other_member), mode)
                # Mock justified: call-through spy that only lines the sessions up; the real code runs.
                with mock.patch.object(Membership, "before_insert", before_insert):
                    for session in (a, b):
                        session.start()
                    for session in (a, b):
                        session.join(WAIT)
                for session in (a, b):
                    self.assertFalse(session.is_alive(), "a session hangs")
                    self.assertIsNone(session.error, repr(session.error))
                    if session.result:
                        self.assertEqual(session.result["errors"], [])
                self.assertEqual((len(self._names()), len(self._names(self.other_member))), (1, 1))

    def test_a_repair_after_a_failed_invoice_sees_what_was_committed_meanwhile(self):
        """That run cannot commit first: its transaction also holds the failure of the invoice."""
        mode = self._modes()[0]
        seen, committed = threading.Event(), threading.Event()

        def after_a_failed_invoice(_session):
            frappe.get_all("Membership", filters={"member": self.member})  # fixes the snapshot
            seen.set()
            assert committed.wait(WAIT)
            self._repair_after_a_failed_invoice(self.member)

        session = self._session(after_a_failed_invoice, mode)
        session.start()
        self.assertTrue(seen.wait(WAIT), repr(session.error))
        self._repair()
        (draft,) = self._names()
        committed.set()
        session.join(WAIT)
        self.assertFalse(session.is_alive(), "the session hangs")
        self.assertIsNone(session.error, repr(session.error))
        self.assertEqual(self._names(), [draft])

    def test_a_draft_of_the_same_transaction_is_seen(self):
        """The invoice run may repair a member twice before it commits."""
        for _attempt in range(2):
            self._repair_after_a_failed_invoice(self.member)
        drafts = frappe.get_all("Membership", filters={"member": self.member})
        self.assertEqual(len(drafts), 1)

    def test_a_draft_that_somebody_is_working_on_is_reported_without_waiting(self):
        """A form Submit holds the draft's row while it waits for the Member, which the repair holds. The
        repair only reads that row, so neither waits for the other."""
        draft = self._create_draft_4828()
        held, release = threading.Event(), threading.Event()

        def hold(_session):
            frappe.db.sql("SELECT name FROM `tabMembership` WHERE name = %s FOR UPDATE", draft)
            held.set()
            release.wait(WAIT)

        holder = self._session(hold)
        holder.start()
        self.assertTrue(held.wait(WAIT), repr(holder.error))
        try:
            with mock.patch("time.sleep", side_effect=AssertionError("the repair waited")):
                results = self._repair()
            self.assertTrue(holder.is_alive(), "the row was no longer held")
        finally:
            release.set()
            holder.join(WAIT)
        self._assert_waiting(results, [draft])
        self.assertEqual(self._names(), [draft])

    # -- job timeouts and lock errors reach whoever owns the run --------------------------

    def _job_timeout_in(self, frame, match=None):
        return driver_fault(0, frames={frame}, match=match, error_class=JobTimeoutException, message="300s")

    def test_a_job_timeout_stops_the_run(self):
        """RQ raises it once. Recorded as one member's error, the job runs on past its limit."""
        for frame, match in (
            ("sync_member_fields", None),
            ("reconstruct_missing_membership", None),
            ("reconstruct_missing_membership", "INSERT INTO `tabMembership`"),
            ("process_member_with_transaction", None),
        ):
            with self.subTest(frame=frame, match=match), self._job_timeout_in(frame, match) as fired:
                with self.assertRaises(JobTimeoutException):
                    self._repair(self.member, self.other_member)
                self.assertTrue(fired, "the timeout never fired")
                self.assertEqual(self._names(self.other_member), [])

    def test_a_job_timeout_while_the_dues_schedule_is_made_stops_the_run(self):
        frappe.get_doc("Membership", self._create_draft_4828()).submit()
        frappe.db.set_value("Membership Dues Schedule", {"member": self.member}, "status", "Cancelled")
        self._create_committed_rows_4828()
        for match in (None, "INSERT INTO `tabMembership Dues Schedule`"):
            with self.subTest(match=match), self._job_timeout_in("reconstruct_dues_schedule", match) as fired:
                with self.assertRaises(JobTimeoutException):
                    self._repair()
                self.assertTrue(fired, "the timeout never fired")

    def test_a_job_timeout_stops_the_field_sync_and_the_maintenance(self):
        for run in (sync_all_member_fields, comprehensive_dues_health_maintenance):
            with self.subTest(run=run.__name__), self._job_timeout_in("sync_member_fields") as fired:
                with self.assertRaises(JobTimeoutException):
                    run()
                self.assertTrue(fired, "the timeout never fired")

    def test_the_repair_started_by_a_failed_invoice_passes_these_errors_on(self):
        schedule = frappe.new_doc("Membership Dues Schedule")
        schedule.member = self.member
        faults = (
            (frappe.QueryDeadlockError, {"code": 1213, "rollback_sql": "ROLLBACK"}),
            (frappe.QueryTimeoutError, {"code": 1205}),
            (JobTimeoutException, {"code": 0, "error_class": JobTimeoutException}),
        )
        for expected, fault in faults:
            with self.subTest(expected.__name__), driver_fault(
                frames={"reconstruct_missing_membership"}, **fault
            ) as fired:
                with self.assertRaises(expected):
                    schedule._trigger_health_reconstruction("membership_type is missing")
                self.assertTrue(fired, "the fault never fired")

    def test_the_repair_started_by_a_failed_invoice_makes_one_draft(self):
        schedule = frappe.new_doc("Membership Dues Schedule")
        schedule.member = self.member
        for _attempt in range(2):
            schedule._trigger_health_reconstruction("membership_type is missing")
            self._create_committed_rows_4828()
        self.assertEqual(len(self._names()), 1)
