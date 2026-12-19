# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt
"""Integration tests for the MijnRood event-application dispatcher.

Drives MijnRoodEventApplicationService.apply_event end-to-end against the real
database: builds a MijnRood Sync Event doc, approves it, applies it, and asserts
the resulting Member/Chapter records and event status transitions.

No business logic is mocked. frappe.enqueue / frappe.publish_realtime (the only
true I/O boundaries) are patched in the batch tests purely to assert they are
called and to run the worker loop synchronously.

Covers:
- _dispatch routing for each table + the reference-only branch.
- _sync_division_to_chapter: ID-match, name fallback, first-time linking,
  ID-conflict error, published-flag update, already-up-to-date, auto-create.
- _apply_deleted (records, never auto-applies) and _apply_approved (promotion).
- apply_event guards (only Approved events apply; exception path records error).
- batch_approve, batch_apply/batch_approve_and_apply enqueue, _batch_event_worker.
"""

import json
from unittest.mock import patch

import frappe
from frappe.utils import now_datetime

from verenigingen.mijnrood_sync.services.event_application.dispatcher import (
    _batch_event_worker,
    batch_apply,
    batch_approve,
    batch_approve_and_apply,
    get_event_application_service,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


def _next_id():
    """Return a process-unique MijnRood row id to avoid member_id collisions."""
    _next_id.counter += 1
    return 900000 + _next_id.counter


_next_id.counter = 0


class TestDispatcherBase(EnhancedTestCase):
    """Shared helpers for building and applying sync events."""

    def _make_event(
        self,
        event_type,
        mijnrood_table,
        new_data=None,
        old_data=None,
        changed_fields=None,
        status="Pending",
        linked_member=None,
        row_id=None,
    ):
        ev = frappe.new_doc("MijnRood Sync Event")
        ev.event_type = event_type
        ev.status = status
        ev.mijnrood_table = mijnrood_table
        ev.mijnrood_row_id = row_id if row_id is not None else _next_id()
        ev.detected_at = now_datetime()
        if new_data is not None:
            ev.new_data = json.dumps(new_data)
        if old_data is not None:
            ev.old_data = json.dumps(old_data)
        if changed_fields is not None:
            ev.changed_fields = json.dumps(changed_fields)
        if linked_member:
            ev.linked_member = linked_member
        ev.insert(ignore_permissions=True)
        return ev

    def _apply(self, ev):
        """Approve (if pending) and apply an event, returning the result dict.

        The approval is committed before applying, as both production callers do
        (``_batch_event_worker`` and ``MijnRoodSyncEvent.approve_and_apply``).
        apply_event() rolls back on failure, so an uncommitted approval here would
        be discarded by that rollback — a harness artifact, not the real flow.
        """
        if ev.status == "Pending":
            ev.approve()
            frappe.db.commit()
        result = get_event_application_service().apply_event(ev.name)
        ev.reload()
        return result


class TestApplyEventGuards(TestDispatcherBase):
    """apply_event status guards + exception recording."""

    def test_non_approved_event_is_not_applied(self):
        ev = self._make_event(
            "New",
            "admin_member",
            new_data={"id": _next_id(), "first_name": "Guard", "last_name": "Test"},
            status="Pending",
        )
        # Pending — apply_event must refuse without touching the record.
        result = get_event_application_service().apply_event(ev.name)
        self.assertFalse(result["success"])
        self.assertIn("Only Approved", result["message"])
        ev.reload()
        self.assertEqual(ev.status, "Pending")
        self.assertIsNone(ev.linked_member)

    def test_approved_new_member_applies_and_transitions_to_applied(self):
        mid = _next_id()
        ev = self._make_event(
            "New",
            "admin_member",
            new_data={
                "id": mid,
                "first_name": "Applied",
                "last_name": "Member",
                "email": f"applied.{mid}@example.com",
                "current_membership_status_id": 1,
            },
        )
        result = self._apply(ev)
        self.assertTrue(result["success"], result)
        self.assertEqual(ev.status, "Applied")
        self.assertIsNotNone(ev.applied_at)
        self.assertIsNone(ev.error_message)
        # A real Member was created with the MijnRood id and Active status.
        member = frappe.get_doc("Member", ev.linked_member)
        self.assertEqual(str(member.member_id), str(mid))
        self.assertEqual(member.status, "Active")

    def test_exception_path_records_error_message(self):
        # An unmapped status id forces map_member_fields to raise ValueError,
        # which apply_event catches and records on error_message. The catch
        # path deliberately writes an Error Log — mark it expected.
        self.expectErrorLog("MijnRood Event Application Failed")
        ev = self._make_event(
            "New",
            "admin_member",
            new_data={
                "id": _next_id(),
                "first_name": "Boom",
                "last_name": "Error",
                "current_membership_status_id": 99999,  # no mapping
            },
        )
        result = self._apply(ev)
        self.assertFalse(result["success"])
        self.assertIn("99999", result["message"])
        # Status stays Approved (not Applied) and the error is persisted.
        self.assertEqual(ev.status, "Approved")
        self.assertTrue(ev.error_message)
        self.assertIn("99999", ev.error_message)

    def test_failed_event_rolls_back_what_it_wrote_before_failing(self):
        """An un-Applied event must not leave its own writes committed.

        The except block ends in ``event.save()`` + ``frappe.db.commit()``, which
        commits *everything* still open on the transaction — including whatever the
        handler wrote before it raised. Recording "re-run me" while leaving those
        writes durable makes the re-run replay them onto half-applied state.

        Mock justified: fault injection at the dispatch boundary. ``_apply_changed``
        is replaced with a stand-in that performs one write and then raises, because
        the property under test is the transaction boundary in ``apply_event``, not
        any particular handler's failure mode. No business logic is stubbed out.
        """
        self.expectErrorLog("MijnRood Event Application Failed")
        member = self.factory.create_member(
            first_name="Rollback",
            last_name="Probe",
            email=f"rollback-probe-{frappe.generate_hash(length=6)}@example.org",
        )
        self.addCleanup(self._cleanup_member_and_customer, member.name)
        marker = f"rollback-marker-{frappe.generate_hash(length=6)}"
        ev = self._make_event(
            "Changed",
            "admin_member",
            new_data={"id": _next_id(), "first_name": "Rollback"},
            linked_member=member.name,
        )
        ev.approve()
        frappe.db.commit()

        service = get_event_application_service()

        def _write_then_fail(_event):
            frappe.db.set_value("Member", member.name, "contact_number", marker, update_modified=False)
            raise frappe.ValidationError("handler raised after writing")

        with patch.object(service, "_apply_changed", side_effect=_write_then_fail):
            result = service.apply_event(ev.name)

        self.assertFalse(result["success"])
        ev.reload()
        self.assertEqual(ev.status, "Approved")
        self.assertTrue(ev.error_message)
        self.assertNotEqual(
            frappe.db.get_value("Member", member.name, "contact_number"),
            marker,
            "a failed event committed the write it made before failing",
        )

    def test_non_resumable_db_error_is_recorded_then_reraised(self):
        """A deadlock must reach the transaction owner *and* leave a record.

        ``NON_RESUMABLE_DB_ERRORS`` clauses further down the stack (e.g.
        ``_end_team_membership``, ``_ensure_chapter_board_membership``) re-raise
        precisely so the run is abandoned, so this frame must not swallow one.
        But recording is safe once ``frappe.db.rollback()`` has run — the
        discarded transaction is gone — and it is necessary: the only production
        caller (``_batch_event_worker``) catches this, appends a truncated string
        to an ephemeral realtime payload and continues. Without a record, a
        deadlock during a privilege revocation leaves an Error-Log-less,
        error_message-less event and a toast.

        Mock justified: fault injection — a real MariaDB 1213 cannot be provoked
        deterministically from a single-connection test.
        """
        self.expectErrorLog("MijnRood Event Application Failed")
        ev = self._make_event(
            "Changed",
            "admin_member",
            new_data={"id": _next_id(), "first_name": "Deadlock"},
        )
        ev.approve()
        frappe.db.commit()

        service = get_event_application_service()
        with patch.object(service, "_apply_changed", side_effect=frappe.QueryDeadlockError("Deadlock found")):
            with self.assertRaises(frappe.QueryDeadlockError):
                service.apply_event(ev.name)

        ev.reload()
        self.assertEqual(ev.status, "Approved")
        self.assertTrue(ev.error_message, "deadlock left no durable record on the event")
        self.assertIn("Deadlock found", ev.error_message)

    def test_approve_and_apply_leaves_the_event_approved_when_apply_raises(self):
        """The approval must survive apply_event's rollback.

        ``approve_and_apply`` saves the approval and then applies in the same
        request. ``apply_event`` now rolls back on failure, which would also
        discard an uncommitted approval and silently put the event back to
        Pending — losing the reviewer's decision and the audit fields with it.
        The commit between the two steps is what prevents that, so it needs a
        test of its own rather than being covered by accident.

        Mock justified: fault injection at the dispatch boundary; no business
        logic is stubbed out.
        """
        self.expectErrorLog("MijnRood Event Application Failed")
        ev = self._make_event(
            "Changed",
            "admin_member",
            new_data={"id": _next_id(), "first_name": "Approved"},
        )
        service = get_event_application_service()

        with patch.object(service, "_apply_changed", side_effect=frappe.QueryDeadlockError("Deadlock found")):
            with self.assertRaises(frappe.QueryDeadlockError):
                ev.approve_and_apply()

        ev.reload()
        self.assertEqual(ev.status, "Approved")
        self.assertTrue(ev.reviewed_by)

    def _cleanup_member_and_customer(self, member_name):
        for cust in frappe.get_all("Customer", filters={"member": member_name}, pluck="name"):
            try:
                frappe.db.set_value("Customer", cust, "member", None, update_modified=False)
                frappe.delete_doc("Customer", cust, ignore_permissions=True, force=True)
            except Exception:
                pass
        try:
            if frappe.db.exists("Member", member_name):
                frappe.delete_doc("Member", member_name, ignore_permissions=True, force=True)
        except Exception:
            pass
        frappe.db.commit()

    def test_every_event_type_option_has_a_dispatch_branch(self):
        """apply_event()'s "Unknown event type" guard cannot be reached by a document.

        event_type is a required Select, so a persisted event always carries one of
        its declared options; and the guard's own failure path calls event.save(),
        which would itself be rejected for a value the Select does not accept. The
        old test only reached the guard by writing "Frobnicate" past validation with
        db.set_value, which in_import then let the recording save through.

        What the guard is really there for is an option gaining no handler, so assert
        that invariant directly instead: it fails the moment someone adds a fifth
        event_type without extending the dispatch chain.
        """
        import inspect
        import re

        source = inspect.getsource(type(get_event_application_service()).apply_event)
        handled = set(re.findall(r'event\.event_type == "([^"]+)"', source))
        self.assertTrue(handled, "dispatch chain moved; update this test")

        declared = [
            option.strip()
            for option in frappe.get_meta("MijnRood Sync Event").get_field("event_type").options.split("\n")
            if option.strip()
        ]
        self.assertEqual(set(declared), handled)


class TestDispatchRouting(TestDispatcherBase):
    """_dispatch table routing + reference-only branch."""

    def test_unknown_table_recorded_for_reference_only(self):
        ev = self._make_event(
            "New",
            "admin_support_member",  # not in _TABLE_HANDLERS
            new_data={"id": _next_id(), "first_name": "Ref"},
        )
        result = self._apply(ev)
        self.assertTrue(result["success"])
        self.assertIn("recorded for reference only", result["message"])
        self.assertEqual(ev.status, "Applied")
        # No member was linked for a reference-only table.
        self.assertIsNone(ev.linked_member)

    def test_changed_routes_to_member_handler(self):
        # Create a member first via a New event, then a Changed event updating it.
        mid = _next_id()
        new = self._make_event(
            "New",
            "admin_member",
            new_data={
                "id": mid,
                "first_name": "Orig",
                "last_name": "Name",
                "email": f"orig.{mid}@example.com",
                "current_membership_status_id": 1,
            },
        )
        self._apply(new)
        member_name = new.linked_member
        self.assertTrue(member_name)

        changed = self._make_event(
            "Changed",
            "admin_member",
            new_data={
                "id": mid,
                "first_name": "Changed",
                "last_name": "Name",
                "email": f"orig.{mid}@example.com",
                "current_membership_status_id": 1,
            },
            old_data={"id": mid, "first_name": "Orig", "email": f"orig.{mid}@example.com"},
            changed_fields=[{"field": "first_name", "old": "Orig", "new": "Changed"}],
            linked_member=member_name,
        )
        result = self._apply(changed)
        self.assertTrue(result["success"], result)
        member = frappe.get_doc("Member", member_name)
        self.assertEqual(member.first_name, "Changed")


class TestChangedMemberEventIsAllOrNothing(TestDispatcherBase):
    """#2067: a Changed event carrying a division change AND a field the member
    update refuses must leave the member exactly as it was (old chapter, old
    fields), and re-applying must not repeat a transfer."""

    BAD_IBAN = "NL00BANK0000000000"  # fails the IBAN checksum -> member save refused

    def _member_in_old_chapter(self):
        from verenigingen.services.chapter.chapter_assignment_service import ChapterAssignmentService

        mid = _next_id()
        email = f"atomic.{mid}@example.com"
        new = self._make_event(
            "New",
            "admin_member",
            new_data={
                "id": mid,
                "first_name": "Atomic",
                "last_name": "Before",
                "email": email,
                "current_membership_status_id": 1,
            },
        )
        self.assertTrue(self._apply(new)["success"])
        member_name = new.linked_member
        old_chapter = self.create_test_chapter()
        new_chapter = self.create_test_chapter()
        new_div = _next_id()
        frappe.db.set_value("Chapter", new_chapter.name, "mijnrood_division_id", new_div)
        ChapterAssignmentService().assign_with_cleanup(member=member_name, chapter=old_chapter.name)
        # No commit here: _apply() commits the approval, which also makes this setup durable.
        return mid, email, member_name, old_chapter.name, new_chapter.name, new_div

    def _chapters_of(self, member_name):
        return sorted(
            frappe.get_all("Chapter Member", filters={"member": member_name, "enabled": 1}, pluck="parent")
        )

    def _changed_event(self, mid, email, member_name, new_div, iban):
        return self._make_event(
            "Changed",
            "admin_member",
            new_data={
                "id": mid,
                "first_name": "Atomic",
                "last_name": "After",
                "email": email,
                "iban": iban,
                "division_id": new_div,
                "current_membership_status_id": 1,
            },
            old_data={"id": mid, "last_name": "Before", "email": email},
            changed_fields=[
                {"field": "last_name", "old": "Before", "new": "After"},
                {"field": "division_id", "old": 1, "new": new_div},
            ],
            linked_member=member_name,
        )

    def test_failed_member_update_rolls_back_the_chapter_transfer(self):
        mid, email, member_name, old_chapter, new_chapter, new_div = self._member_in_old_chapter()
        self.assertEqual(self._chapters_of(member_name), [old_chapter])

        event = self._changed_event(mid, email, member_name, new_div, self.BAD_IBAN)
        result = self._apply(event)

        self.assertFalse(result["success"], result)
        self.assertEqual(event.status, "Approved")
        self.assertTrue(event.error_message, "the failure must still be recorded on the event")
        self.assertEqual(frappe.db.get_value("Member", member_name, "last_name"), "Before")
        self.assertEqual(self._chapters_of(member_name), [old_chapter])

    def _chapter_member_rows(self, member_name):
        return frappe.db.count("Chapter Member", {"member": member_name})

    def test_reapplying_a_failed_event_does_not_repeat_the_transfer(self):
        mid, email, member_name, old_chapter, new_chapter, new_div = self._member_in_old_chapter()
        rows_before = self._chapter_member_rows(member_name)
        event = self._changed_event(mid, email, member_name, new_div, self.BAD_IBAN)

        self._apply(event)
        rows_after_first = self._chapter_member_rows(member_name)
        first_error = event.error_message
        self.assertTrue(first_error)
        self._apply(event)

        # Two failed attempts leave the Chapter Member table exactly as it was: no row for the
        # new chapter, none added per attempt, and the old seat still enabled.
        self.assertEqual(rows_after_first, rows_before)
        self.assertEqual(self._chapter_member_rows(member_name), rows_before)
        self.assertFalse(frappe.db.exists("Chapter Member", {"parent": new_chapter, "member": member_name}))
        self.assertEqual(self._chapters_of(member_name), [old_chapter])
        self.assertEqual(event.status, "Approved")
        self.assertEqual(event.error_message, first_error)

    def test_failure_rollback_is_a_savepoint_not_a_full_rollback(self):
        """Uncommitted state written BEFORE the transfer must survive the failure.

        Probe shortcut: the unrelated write is injected by wrapping the termination check
        (the step that runs before the savepoint) with a Chapter field write; it stands in for
        whatever the caller had pending.
        """
        from verenigingen.mijnrood_sync.services.event_application.termination_sync_service import (
            MijnRoodTerminationSyncService,
        )

        mid, email, member_name, old_chapter, new_chapter, new_div = self._member_in_old_chapter()
        event = self._changed_event(mid, email, member_name, new_div, self.BAD_IBAN)
        event.approve()  # left uncommitted on purpose, like the unrelated write below
        marker = frappe.db.get_value("Chapter", old_chapter, "introduction")
        unrelated = f"pending-before-transfer-{mid}"

        def _write_then_continue(*args, **kwargs):
            frappe.db.set_value("Chapter", old_chapter, "introduction", unrelated)
            return None

        # Mock justified: injects a pending, unrelated write ahead of the savepoint
        with patch.object(
            MijnRoodTerminationSyncService, "_check_and_handle_termination", side_effect=_write_then_continue
        ):
            result = get_event_application_service().apply_event(event.name)

        self.assertFalse(result["success"], result)
        self.assertEqual(self._chapters_of(member_name), [old_chapter])
        self.assertEqual(frappe.db.get_value("Chapter", old_chapter, "introduction"), unrelated)
        self.assertNotEqual(marker, unrelated)

    def test_transfer_that_cannot_be_undone_abandons_the_event(self):
        """If the savepoint is gone (a commit slipped in), the transfer is durable: fail closed."""
        mid, email, member_name, old_chapter, new_chapter, new_div = self._member_in_old_chapter()
        event = self._changed_event(mid, email, member_name, new_div, self.BAD_IBAN)

        # Mock justified: reproduces rollback_to_savepoint's "savepoint already gone" return
        # (what a nested commit causes) without a bare commit in the test.
        with patch(
            "verenigingen.mijnrood_sync.services.event_application.member_sync_service."
            "rollback_to_savepoint",
            return_value=False,
        ):
            result = self._apply(event)

        self.assertFalse(result["success"], result)
        self.assertIn("already committed", result["message"])
        self.assertIn("already committed", event.error_message)
        # The harm itself: the savepoint rollback was a no-op here, so it is apply_event's
        # full rollback that must have taken the transfer back out.
        self.assertEqual(self._chapters_of(member_name), [old_chapter])
        self.assertEqual(event.status, "Approved")

    def test_successful_event_still_transfers_and_updates(self):
        mid, email, member_name, old_chapter, new_chapter, new_div = self._member_in_old_chapter()
        event = self._changed_event(mid, email, member_name, new_div, "")
        result = self._apply(event)

        self.assertTrue(result["success"], result)
        self.assertEqual(event.status, "Applied")
        self.assertEqual(frappe.db.get_value("Member", member_name, "last_name"), "After")
        self.assertEqual(self._chapters_of(member_name), [new_chapter])


class TestApplyDeleted(TestDispatcherBase):
    """Deleted events are recorded, never auto-applied."""

    def test_deleted_member_records_only(self):
        ev = self._make_event(
            "Deleted",
            "admin_member",
            old_data={"id": _next_id(), "first_name": "Gone"},
        )
        result = self._apply(ev)
        self.assertTrue(result["success"])
        self.assertIn("manual review", result["message"])
        self.assertEqual(ev.status, "Applied")
        # Crucially: no member deleted/created.
        self.assertIsNone(ev.linked_member)


class TestApplyApproved(TestDispatcherBase):
    """Correlator-synthesized Approved promotion path (the promotion itself is covered end to end in
    tests/services/event_application/test_application_sync_service.py)."""

    def test_approved_no_new_data_fails(self):
        ev = self._make_event(
            "Approved",
            "admin_member",
            old_data={"id": _next_id()},
        )
        result = self._apply(ev)
        self.assertFalse(result["success"])
        self.assertIn("No new data", result["message"])


class TestSyncDivisionToChapter(TestDispatcherBase):
    """Rich branch coverage for _sync_division_to_chapter."""

    def _division_event(self, name, div_id=None, selectable=True, event_type="New"):
        return self._make_event(
            event_type,
            "admin_division",
            new_data={
                "id": div_id,
                "name": name,
                "can_be_selected_on_application": 1 if selectable else 0,
            },
        )

    def test_auto_create_chapter_stores_division_id(self):
        div_id = _next_id()
        name = f"AutoChapter {div_id}"
        ev = self._division_event(name, div_id=div_id, selectable=True)
        result = self._apply(ev)
        self.assertTrue(result["success"], result)
        self.assertIn("created from MijnRood division", result["message"])
        self.assertTrue(frappe.db.exists("Chapter", name))
        self.assertEqual(str(frappe.db.get_value("Chapter", name, "mijnrood_division_id")), str(div_id))
        self.assertEqual(frappe.db.get_value("Chapter", name, "published"), 1)

    def test_division_no_name_fails(self):
        ev = self._make_event(
            "New",
            "admin_division",
            new_data={"id": _next_id(), "can_be_selected_on_application": 1},
        )
        result = self._apply(ev)
        self.assertFalse(result["success"])
        self.assertIn("no name", result["message"].lower())

    def test_first_time_linking_stores_id_on_existing_chapter(self):
        # Chapter exists by name but has no mijnrood_division_id yet.
        chapter = self.create_test_chapter()
        div_id = _next_id()
        ev = self._division_event(chapter.name, div_id=div_id, selectable=True)
        result = self._apply(ev)
        self.assertTrue(result["success"], result)
        self.assertEqual(
            str(frappe.db.get_value("Chapter", chapter.name, "mijnrood_division_id")),
            str(div_id),
        )

    def test_match_by_division_id_after_rename(self):
        # Chapter already linked to div_id; division name differs (rename).
        chapter = self.create_test_chapter()
        div_id = _next_id()
        frappe.db.set_value("Chapter", chapter.name, "mijnrood_division_id", div_id)
        frappe.db.commit()

        ev = self._make_event(
            "Changed",
            "admin_division",
            new_data={
                "id": div_id,
                "name": f"Renamed Division {div_id}",  # different from chapter name
                "can_be_selected_on_application": 0,
            },
        )
        result = self._apply(ev)
        self.assertTrue(result["success"], result)
        # Resolved by ID (not by the new name) and published flag updated to 0.
        self.assertEqual(frappe.db.get_value("Chapter", chapter.name, "published"), 0)

    def test_published_flag_update_when_changed(self):
        chapter = self.create_test_chapter()
        div_id = _next_id()
        frappe.db.set_value("Chapter", chapter.name, {"mijnrood_division_id": div_id, "published": 0})
        frappe.db.commit()
        ev = self._division_event(chapter.name, div_id=div_id, selectable=True)
        result = self._apply(ev)
        self.assertTrue(result["success"])
        self.assertIn("updated", result["message"])
        self.assertEqual(frappe.db.get_value("Chapter", chapter.name, "published"), 1)

    def test_already_up_to_date_is_noop(self):
        chapter = self.create_test_chapter()
        div_id = _next_id()
        frappe.db.set_value("Chapter", chapter.name, {"mijnrood_division_id": div_id, "published": 1})
        frappe.db.commit()
        ev = self._division_event(chapter.name, div_id=div_id, selectable=True)
        result = self._apply(ev)
        self.assertTrue(result["success"])
        self.assertIn("already up to date", result["message"])

    def test_division_id_conflict_returns_error(self):
        # Chapter linked to one div id; incoming event carries a different id
        # but matches the chapter by NAME -> conflict.
        chapter = self.create_test_chapter()
        existing_id = _next_id()
        incoming_id = _next_id()
        frappe.db.set_value("Chapter", chapter.name, "mijnrood_division_id", existing_id)
        frappe.db.commit()

        ev = self._make_event(
            "Changed",
            "admin_division",
            new_data={
                "id": incoming_id,
                "name": chapter.name,  # name match
                "can_be_selected_on_application": 1,
            },
        )
        result = self._apply(ev)
        self.assertFalse(result["success"])
        self.assertIn("conflict", result["message"].lower())
        # Existing link untouched.
        self.assertEqual(
            str(frappe.db.get_value("Chapter", chapter.name, "mijnrood_division_id")),
            str(existing_id),
        )

    def test_changed_division_no_new_data_fails(self):
        ev = self._make_event("Changed", "admin_division", old_data={"id": _next_id()})
        result = self._apply(ev)
        self.assertFalse(result["success"])
        self.assertIn("No new data", result["message"])


class TestBatchApprove(TestDispatcherBase):
    """batch_approve whitelist endpoint."""

    def test_batch_approve_counts_pending_only(self):
        e1 = self._make_event("New", "admin_member", new_data={"id": _next_id()})
        e2 = self._make_event("New", "admin_member", new_data={"id": _next_id()})
        # e3 is already Approved -> not counted, not re-approved.
        e3 = self._make_event("New", "admin_member", new_data={"id": _next_id()}, status="Pending")
        e3.approve()

        result = batch_approve(json.dumps([e1.name, e2.name, e3.name]))
        self.assertEqual(result["approved"], 2)
        self.assertEqual(result["errors"], [])
        self.assertEqual(frappe.db.get_value("MijnRood Sync Event", e1.name, "status"), "Approved")
        self.assertEqual(frappe.db.get_value("MijnRood Sync Event", e2.name, "status"), "Approved")

    def test_batch_approve_captures_errors_for_missing_event(self):
        e1 = self._make_event("New", "admin_member", new_data={"id": _next_id()})
        result = batch_approve(json.dumps([e1.name, "NONEXISTENT-EVENT-ZZZ"]))
        self.assertEqual(result["approved"], 1)
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("NONEXISTENT-EVENT-ZZZ", result["errors"][0])

    def test_batch_approve_accepts_list_argument(self):
        e1 = self._make_event("New", "admin_member", new_data={"id": _next_id()})
        result = batch_approve([e1.name])
        self.assertEqual(result["approved"], 1)


class TestBatchEnqueue(TestDispatcherBase):
    """batch_apply / batch_approve_and_apply enqueue at the I/O boundary."""

    def test_batch_apply_enqueues_worker(self):
        e1 = self._make_event("New", "admin_member", new_data={"id": _next_id()})
        with patch(
            "verenigingen.mijnrood_sync.services.event_application.dispatcher.frappe.enqueue"
        ) as mock_enqueue:
            result = batch_apply([e1.name])
        self.assertEqual(result["total"], 1)
        self.assertIn("batch_id", result)
        mock_enqueue.assert_called_once()
        # Worker target is _batch_apply_worker, queued long.
        args, kwargs = mock_enqueue.call_args
        self.assertEqual(kwargs.get("queue"), "long")
        self.assertEqual(kwargs.get("event_names"), [e1.name])

    def test_batch_approve_and_apply_enqueues_worker(self):
        e1 = self._make_event("New", "admin_member", new_data={"id": _next_id()})
        with patch(
            "verenigingen.mijnrood_sync.services.event_application.dispatcher.frappe.enqueue"
        ) as mock_enqueue:
            result = batch_approve_and_apply([e1.name])
        self.assertEqual(result["total"], 1)
        mock_enqueue.assert_called_once()


class TestBatchEventWorker(TestDispatcherBase):
    """_batch_event_worker loop: table-priority sort, approve_first, counting."""

    def test_worker_sorts_by_table_priority_and_applies(self):
        # A member event and a division event; division (priority 0) must be
        # processed before the member (priority 1). Both already approved.
        div_id = _next_id()
        div_name = f"WorkerDiv {div_id}"
        div_ev = self._make_event(
            "New",
            "admin_division",
            new_data={
                "id": div_id,
                "name": div_name,
                "can_be_selected_on_application": 1,
            },
        )
        div_ev.approve()

        mid = _next_id()
        mem_ev = self._make_event(
            "New",
            "admin_member",
            new_data={
                "id": mid,
                "first_name": "Worker",
                "last_name": "Member",
                "email": f"worker.{mid}@example.com",
                "current_membership_status_id": 1,
                "division_id": div_id,  # references the chapter created above
            },
        )
        mem_ev.approve()

        processed_order = []
        real_apply = get_event_application_service().apply_event

        def _tracking_apply(name):
            processed_order.append(frappe.db.get_value("MijnRood Sync Event", name, "mijnrood_table"))
            return real_apply(name)

        with (
            patch("verenigingen.mijnrood_sync.services.event_application.dispatcher.frappe.publish_realtime"),
            patch.object(get_event_application_service(), "apply_event", side_effect=_tracking_apply),
        ):
            # Pass member first to prove the worker re-sorts to division-first.
            _batch_event_worker([mem_ev.name, div_ev.name], batch_id="testbatch")

        self.assertEqual(processed_order, ["admin_division", "admin_member"])
        self.assertTrue(frappe.db.exists("Chapter", div_name))
        self.assertEqual(frappe.db.get_value("MijnRood Sync Event", mem_ev.name, "status"), "Applied")

    def test_worker_approve_first_approves_pending(self):
        mid = _next_id()
        ev = self._make_event(
            "New",
            "admin_member",
            new_data={
                "id": mid,
                "first_name": "ApproveFirst",
                "last_name": "Member",
                "email": f"af.{mid}@example.com",
                "current_membership_status_id": 1,
            },
            status="Pending",
        )
        with patch(
            "verenigingen.mijnrood_sync.services.event_application.dispatcher.frappe.publish_realtime"
        ):
            _batch_event_worker([ev.name], batch_id="b2", approve_first=True)
        self.assertEqual(frappe.db.get_value("MijnRood Sync Event", ev.name, "status"), "Applied")

    def test_worker_approve_first_skips_already_applied(self):
        # An already-Applied event must be skipped (status not in Pending/Approved).
        mid = _next_id()
        ev = self._make_event(
            "New",
            "admin_member",
            new_data={
                "id": mid,
                "first_name": "Skip",
                "last_name": "Member",
                "email": f"skip.{mid}@example.com",
                "current_membership_status_id": 1,
            },
        )
        # Apply it once.
        self._apply(ev)
        self.assertEqual(ev.status, "Applied")

        with (
            patch("verenigingen.mijnrood_sync.services.event_application.dispatcher.frappe.publish_realtime"),
            patch.object(get_event_application_service(), "apply_event") as mock_apply,
        ):
            _batch_event_worker([ev.name], batch_id="b3", approve_first=True)
            # apply_event must NOT be called for an already-Applied event.
            mock_apply.assert_not_called()


class TestOrchestratorStepsReraiseNonResumableDbErrors(TestDispatcherBase):
    """#3750: a 1213/1205 from a related-records step must not be turned into a failure string.

    ``_create_related_records`` runs six independent steps. Each step wraps its DB writes in a broad
    ``except Exception`` that logs, calls ``alert_step_failed`` and returns a failure string, after which
    the next step writes into a transaction MariaDB has already discarded (1213) or half-applied (1205).
    The #3002 ruling is that NON_RESUMABLE_DB_ERRORS propagate to the transaction owner.

    Fault injection (a real 1213 cannot be provoked from one connection): the error is raised by the
    COLLABORATOR each step delegates its write to, so the step's own handler is what is under test.
    The membership step is also driven through the real ``apply_event`` with a real, committed event row.
    """

    def _orchestrator_3750(self):
        from verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator import (
            get_related_records_orchestrator,
        )

        return get_related_records_orchestrator()

    def _member_3750(self):
        member = self.factory.create_member(
            first_name="Orch",
            last_name="Nonres",
            email=f"orch-nonres-{frappe.generate_hash(length=8)}@example.org",
        )
        self.addCleanup(self._cleanup_member_3750, member.name)
        return member

    def _cleanup_member_3750(self, member_name):
        for cust in frappe.get_all("Customer", filters={"member": member_name}, pluck="name"):
            frappe.db.set_value("Customer", cust, "member", None, update_modified=False)
            frappe.delete_doc("Customer", cust, ignore_permissions=True, force=True)
        if frappe.db.exists("Member", member_name):
            frappe.delete_doc("Member", member_name, ignore_permissions=True, force=True)
        frappe.db.commit()

    def _create_approved_member_event_3750(self):
        mid = _next_id()
        ev = self._make_event(
            "New",
            "admin_member",
            new_data={
                "id": mid,
                "first_name": "Orch",
                "last_name": "Event",
                "email": f"orch-event-{mid}@example.com",
                "current_membership_status_id": 1,
                "contribution_per_period_in_cents": 1500,
                "contribution_period": 1,
            },
        )
        ev.approve()
        frappe.db.commit()
        return ev

    def _membership_service_3750(self):
        from verenigingen.services.csv_import.membership_import_service import (
            get_membership_import_service,
        )

        return get_membership_import_service()

    def _row_3750(self):
        return {"dues_rate": 15.0, "payment_period": "Per kwartaal"}

    # --- the named site, through the real event flow ---------------------------------------------

    def _assert_event_reraises_3750(self, error):
        self.expectErrorLog("MijnRood Event Application Failed")
        ev = self._create_approved_member_event_3750()
        orch = self._orchestrator_3750()
        calls = []

        def _raise(*args, **kwargs):
            calls.append(args)
            raise error

        with (
            patch.object(self._membership_service_3750(), "create_membership_from_csv", side_effect=_raise),
            patch.object(orch, "alert_step_failed", wraps=orch.alert_step_failed) as alert,
        ):
            with self.assertRaises(type(error)):
                get_event_application_service().apply_event(ev.name)

        self.assertTrue(calls, "the injection point was never reached; the test proves nothing")
        # #4540 (maintainer ruling 2026-12-18): the abandoned event still tells staff, but only AFTER the
        # rollback, so the alert goes on the post-rollback queue and is never the ordinary (discarded) one.
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], "membership")
        self.assertTrue(alert.call_args.kwargs.get("after_rollback"))
        ev.reload()
        self.assertEqual(ev.status, "Approved")
        self.assertTrue(ev.error_message, "the abandoned event left no durable record")

    def test_membership_step_reraises_deadlock_through_apply_event(self):
        self._assert_event_reraises_3750(frappe.QueryDeadlockError("Deadlock found"))

    def test_membership_step_reraises_lock_timeout_through_apply_event(self):
        self._assert_event_reraises_3750(frappe.QueryTimeoutError("Lock wait timeout exceeded"))

    def test_membership_step_returns_no_failure_string_on_deadlock(self):
        member = self._member_3750()
        self.assertFalse(
            frappe.db.exists("Membership", {"member": member.name, "status": "Active", "docstatus": 1}),
            "fixture already has a membership, so the creation branch would be skipped",
        )
        orch = self._orchestrator_3750()
        with patch.object(
            self._membership_service_3750(),
            "create_membership_from_csv",
            side_effect=frappe.QueryDeadlockError("Deadlock found"),
        ):
            with self.assertRaises(frappe.QueryDeadlockError):
                orch._ensure_membership_and_dues(member.name, self._row_3750())

    def test_membership_step_still_logs_alerts_and_returns_for_an_ordinary_error(self):
        """Control: an ordinary failure keeps the degrade-and-continue behaviour."""
        self.expectErrorLog("MijnRood Sync - Membership Creation Failed")
        member = self._member_3750()
        orch = self._orchestrator_3750()
        with (
            patch.object(
                self._membership_service_3750(),
                "create_membership_from_csv",
                side_effect=RuntimeError("ordinary failure"),
            ) as create,
            patch.object(orch, "alert_step_failed") as alert,
            self.assertErrorLog("MijnRood Sync - Membership Creation Failed"),
        ):
            msg = orch._ensure_membership_and_dues(member.name, self._row_3750())

        create.assert_called_once()
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], "membership")
        self.assertIn("ordinary failure", msg)

    # --- the sibling steps in the same file (class sweep) ----------------------------------------

    def _assert_step_reraises_3750(self, step, error, alert_step=None):
        """``alert_step``: the step name the (post-rollback, #4540) staff alert must carry; None for the chapter
        move, which alerts through its own path (#2199) and never through ``alert_step_failed``."""
        orch = self._orchestrator_3750()
        with (
            patch.object(orch, "alert_step_failed") as alert,
            patch.object(orch, "_alert_chapter_move_failed") as chapter_alert,
        ):
            with self.assertRaises(type(error)):
                step(orch)
        if alert_step is None:
            alert.assert_not_called()
        else:
            alert.assert_called_once()
            self.assertEqual(alert.call_args.args[0], alert_step)
            self.assertTrue(alert.call_args.kwargs.get("after_rollback"), "must survive the rollback")
        chapter_alert.assert_not_called()

    def _errors_3750(self):
        return (
            frappe.QueryDeadlockError("Deadlock found"),
            frappe.QueryTimeoutError("Lock wait timeout exceeded"),
        )

    def test_address_step_reraises(self):
        from verenigingen.services.csv_import.address_import_service import get_address_import_service

        member = self._member_3750()
        row = {"address_line1": "Straat 1", "city": "Utrecht"}
        for error in self._errors_3750():
            with self.subTest(error=type(error).__name__):
                with patch.object(
                    get_address_import_service(), "create_or_update_address", side_effect=error
                ):
                    self._assert_step_reraises_3750(
                        lambda o: o._ensure_address(member.name, row), error, "address"
                    )

    def test_mollie_step_reraises(self):
        from verenigingen.services.csv_import.mollie_sync_service import get_mollie_sync_service

        member = self._member_3750()
        row = {"custom_mollie_customer_id": "cst_3750"}
        for error in self._errors_3750():
            with self.subTest(error=type(error).__name__):
                with patch.object(get_mollie_sync_service(), "sync_mollie_data", side_effect=error):
                    self._assert_step_reraises_3750(
                        lambda o: o._ensure_mollie_data(member.name, row), error, "mollie"
                    )

    def test_chapter_assignment_step_reraises(self):
        from verenigingen.services.chapter.chapter_assignment_service import ChapterAssignmentService

        member = self._member_3750()
        chapter = self.create_test_chapter()
        div_id = _next_id()
        frappe.db.set_value("Chapter", chapter.name, "mijnrood_division_id", div_id)
        ev = self._make_event("New", "admin_member", new_data={"id": _next_id()})
        for error in self._errors_3750():
            with self.subTest(error=type(error).__name__):
                with patch.object(ChapterAssignmentService, "assign_with_cleanup", side_effect=error):
                    self._assert_step_reraises_3750(
                        lambda o: o._assign_chapter_from_division(member.name, div_id, ev), error
                    )

    def test_member_account_step_reraises(self):
        member = self._member_3750()
        setting = "MijnRood Sync Settings"
        previous = frappe.db.get_single_value(setting, "create_member_accounts")
        frappe.db.set_single_value(setting, "create_member_accounts", 1)
        self.addCleanup(frappe.db.set_single_value, setting, "create_member_accounts", previous)
        self.assertFalse(frappe.db.get_value("Member", member.name, "user"), "fixture already has a user")
        for error in self._errors_3750():
            with self.subTest(error=type(error).__name__):
                orch = self._orchestrator_3750()
                orch.reset_acr_dedup()
                with patch.object(orch, "_queue_account_request", side_effect=error):
                    self._assert_step_reraises_3750(
                        lambda o: o._ensure_user_account(member.name), error, "account"
                    )

    def test_volunteer_account_step_reraises(self):
        member = self._member_3750()
        self.assertFalse(frappe.db.get_value("Member", member.name, "user"), "fixture already has a user")
        for error in self._errors_3750():
            with self.subTest(error=type(error).__name__):
                orch = self._orchestrator_3750()
                orch.reset_acr_dedup()
                with patch.object(orch, "_queue_account_request", side_effect=error):
                    self._assert_step_reraises_3750(
                        lambda o: o._ensure_user_account_for_volunteer(member.name), error, "account"
                    )

    def test_dues_backfill_step_reraises(self):
        from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule import (
            MembershipDuesSchedule,
        )

        member = self._member_3750()
        resolver = "verenigingen.utils.csv.data_transformers.get_dues_schedule_template_from_payment_period"
        for error in self._errors_3750():
            with self.subTest(error=type(error).__name__):
                with (
                    patch(resolver, return_value="Template-3750"),
                    patch.object(MembershipDuesSchedule, "create_from_template", side_effect=error),
                ):
                    self._assert_step_reraises_3750(
                        lambda o: o._backfill_dues_schedule(member, "MEM-3750", self._row_3750()),
                        error,
                        "dues_backfill",
                    )

    def test_address_step_still_degrades_for_an_ordinary_error(self):
        """Control for the sibling steps: an ordinary error is still logged, alerted and returned."""
        from verenigingen.services.csv_import.address_import_service import get_address_import_service

        self.expectErrorLog("MijnRood Sync - Address Creation Failed")
        member = self._member_3750()
        orch = self._orchestrator_3750()
        with (
            patch.object(
                get_address_import_service(), "create_or_update_address", side_effect=RuntimeError("plain")
            ),
            patch.object(orch, "alert_step_failed") as alert,
            self.assertErrorLog("MijnRood Sync - Address Creation Failed"),
        ):
            msg = orch._ensure_address(member.name, {"address_line1": "Straat 1", "city": "Utrecht"})
        alert.assert_called_once()
        self.assertIn("plain", msg)
