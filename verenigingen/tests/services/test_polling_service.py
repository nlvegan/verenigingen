# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
Unit tests for MijnRoodPollingService._poll_division_contacts().

Tests cover:
- No changes detected when current matches previous
- Synthetic Changed events created for new/changed/removed contacts
- Malformed JSON in last_division_contacts_hash handled gracefully
- State persisted after poll
- Empty current data with non-empty previous creates events
"""

import json
import uuid
from unittest.mock import MagicMock, call, patch

import frappe
import pymysql
from frappe.utils import add_days, now_datetime

from verenigingen.mijnrood_sync.services.polling_service import (
    MijnRoodPollingService,
    compute_change_tags,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestPollDivisionContacts(EnhancedTestCase):
    """Tests for _poll_division_contacts()."""

    def setUp(self):
        super().setUp()
        self.service = MijnRoodPollingService()

    def _make_settings(self, last_hash=None):
        """Create a mock settings object."""
        settings = MagicMock()
        settings.last_division_contacts_hash = last_hash
        return settings

    def _make_client(self, current_data):
        """Create a mock client returning given division contact data."""
        client = MagicMock()
        client.fetch_division_contacts.return_value = current_data
        return client

    @patch.object(MijnRoodPollingService, "_find_linked_member", return_value=None)
    @patch.object(MijnRoodPollingService, "_create_sync_event")
    @patch("verenigingen.mijnrood_sync.services.polling_service.frappe")
    def test_no_changes_creates_no_events(self, mock_frappe, mock_create_event, mock_find):
        """No events created when current state matches previous."""
        current = {100: [1, 2], 200: [3]}
        previous = json.dumps({"100": [1, 2], "200": [3]})

        client = self._make_client(current)
        settings = self._make_settings(last_hash=previous)

        count = self.service._poll_division_contacts(client, settings, "run-001")

        self.assertEqual(count, 0)
        mock_create_event.assert_not_called()
        # State still persisted (idempotent)
        settings.db_set.assert_called_once()

    @patch.object(MijnRoodPollingService, "_find_linked_member", return_value=None)
    @patch.object(MijnRoodPollingService, "_create_sync_event")
    @patch("verenigingen.mijnrood_sync.services.polling_service.frappe")
    def test_new_contact_creates_changed_event(self, mock_frappe, mock_create_event, mock_find):
        """A newly appearing member creates a synthetic Changed event."""
        current = {100: [1, 2]}
        # No previous state
        client = self._make_client(current)
        settings = self._make_settings(last_hash=None)

        count = self.service._poll_division_contacts(client, settings, "run-001")

        self.assertEqual(count, 1)
        mock_create_event.assert_called_once()
        # _create_sync_event is always called with event_type as a keyword
        # (polling_service.py). The old chained-`or` fallback could surface
        # "Changed" from an unintended arg slot; assert the kwarg directly so a
        # drift in name/value fails loudly.
        self.assertEqual(mock_create_event.call_args.kwargs["event_type"], "Changed")

    @patch.object(MijnRoodPollingService, "_find_linked_member", return_value=None)
    @patch.object(MijnRoodPollingService, "_create_sync_event")
    @patch("verenigingen.mijnrood_sync.services.polling_service.frappe")
    def test_changed_divisions_creates_event(self, mock_frappe, mock_create_event, mock_find):
        """Changed division assignments create a synthetic Changed event."""
        current = {100: [1, 2, 3]}  # gained division 3
        previous = json.dumps({"100": [1, 2]})

        client = self._make_client(current)
        settings = self._make_settings(last_hash=previous)

        count = self.service._poll_division_contacts(client, settings, "run-001")

        self.assertEqual(count, 1)
        # Verify the event contains correct old/new data
        args, kwargs = mock_create_event.call_args
        # _create_sync_event is called with keyword args
        self.assertEqual(kwargs.get("old_data"), {"managed_division_ids": [1, 2]})
        self.assertEqual(kwargs.get("new_data"), {"managed_division_ids": [1, 2, 3]})

    @patch.object(MijnRoodPollingService, "_find_linked_member", return_value=None)
    @patch.object(MijnRoodPollingService, "_create_sync_event")
    @patch("verenigingen.mijnrood_sync.services.polling_service.frappe")
    def test_removed_contact_creates_event(self, mock_frappe, mock_create_event, mock_find):
        """A member removed from all divisions creates a synthetic Changed event."""
        current = {}  # member 100 gone
        previous = json.dumps({"100": [1, 2]})

        client = self._make_client(current)
        settings = self._make_settings(last_hash=previous)

        count = self.service._poll_division_contacts(client, settings, "run-001")

        self.assertEqual(count, 1)
        args, kwargs = mock_create_event.call_args
        self.assertEqual(kwargs.get("old_data"), {"managed_division_ids": [1, 2]})
        self.assertEqual(kwargs.get("new_data"), {"managed_division_ids": []})

    @patch.object(MijnRoodPollingService, "_find_linked_member", return_value=None)
    @patch.object(MijnRoodPollingService, "_create_sync_event")
    @patch("verenigingen.mijnrood_sync.services.polling_service.frappe")
    def test_malformed_json_treated_as_empty(self, mock_frappe, mock_create_event, mock_find):
        """Malformed last_division_contacts_hash treated as empty (all contacts are 'new')."""
        current = {100: [1], 200: [2]}

        client = self._make_client(current)
        settings = self._make_settings(last_hash="not valid json{{{")

        count = self.service._poll_division_contacts(client, settings, "run-001")

        # Both members appear new
        self.assertEqual(count, 2)

    @patch.object(MijnRoodPollingService, "_find_linked_member", return_value=None)
    @patch.object(MijnRoodPollingService, "_create_sync_event")
    @patch("verenigingen.mijnrood_sync.services.polling_service.frappe")
    def test_state_persisted_as_json(self, mock_frappe, mock_create_event, mock_find):
        """Current state is persisted to settings as sorted JSON with string keys."""
        current = {200: [3, 4], 100: [1, 2]}

        client = self._make_client(current)
        settings = self._make_settings(last_hash=None)

        self.service._poll_division_contacts(client, settings, "run-001")

        persisted = settings.db_set.call_args[0]
        self.assertEqual(persisted[0], "last_division_contacts_hash")
        parsed = json.loads(persisted[1])
        # Keys should be strings (JSON requirement)
        self.assertIn("100", parsed)
        self.assertIn("200", parsed)
        self.assertEqual(parsed["100"], [1, 2])

    @patch.object(MijnRoodPollingService, "_find_linked_member", return_value="MEM-001")
    @patch.object(MijnRoodPollingService, "_create_sync_event")
    @patch("verenigingen.mijnrood_sync.services.polling_service.frappe")
    def test_linked_member_passed_to_event(self, mock_frappe, mock_create_event, mock_find):
        """linked_member from _find_linked_member is passed to _create_sync_event."""
        current = {100: [1]}

        client = self._make_client(current)
        settings = self._make_settings(last_hash=None)

        self.service._poll_division_contacts(client, settings, "run-001")

        args, kwargs = mock_create_event.call_args
        self.assertEqual(kwargs.get("linked_member"), "MEM-001")
        mock_find.assert_called_once_with("admin_member", 100)

    @patch("verenigingen.mijnrood_sync.services.polling_service.frappe")
    def test_fetch_exception_returns_zero(self, mock_frappe):
        """Exception from fetch_division_contacts returns 0, does not propagate."""
        client = MagicMock()
        client.fetch_division_contacts.side_effect = Exception("table not found")

        settings = self._make_settings(last_hash=None)

        count = self.service._poll_division_contacts(client, settings, "run-001")

        self.assertEqual(count, 0)

    @patch.object(MijnRoodPollingService, "_find_linked_member", return_value=None)
    @patch.object(MijnRoodPollingService, "_create_sync_event")
    @patch("verenigingen.mijnrood_sync.services.polling_service.frappe")
    def test_multiple_changes_creates_multiple_events(self, mock_frappe, mock_create_event, mock_find):
        """Multiple changed members each get their own event."""
        current = {100: [1, 2], 200: [3, 4], 300: [5]}
        previous = json.dumps({"100": [1], "200": [3, 4]})  # 100 changed, 200 same, 300 new

        client = self._make_client(current)
        settings = self._make_settings(last_hash=previous)

        count = self.service._poll_division_contacts(client, settings, "run-001")

        # 100 changed (gained div 2), 300 new → 2 events; 200 unchanged
        self.assertEqual(count, 2)
        self.assertEqual(mock_create_event.call_count, 2)


class TestComputeChangeTags(EnhancedTestCase):
    """Tests for compute_change_tags()."""

    def test_approved_event_returns_approved_tag(self):
        """Approved events produce an 'Approved' tag regardless of table or fields."""
        self.assertEqual(
            compute_change_tags("Approved", "admin_member", None),
            "Approved",
        )

    def test_approved_event_ignores_changed_fields(self):
        """Changed fields (which shouldn't normally exist on Approved) don't leak into the tag."""
        self.assertEqual(
            compute_change_tags("Approved", "admin_member", [{"field": "email"}]),
            "Approved",
        )


class TestRunSyncCallsCorrelator(EnhancedTestCase):
    """Verify run_sync invokes the application-approval correlator after polling."""

    def setUp(self):
        super().setUp()
        self.service = MijnRoodPollingService()

    @patch("verenigingen.mijnrood_sync.services.polling_service.ApplicationApprovalCorrelator")
    @patch.object(MijnRoodPollingService, "_poll_division_contacts", return_value=0)
    @patch.object(MijnRoodPollingService, "_poll_table")
    @patch("verenigingen.mijnrood_sync.services.polling_service.MijnRoodDatabaseClient")
    @patch("verenigingen.mijnrood_sync.services.polling_service.frappe")
    def test_run_sync_invokes_correlator_with_sync_run_id(
        self, mock_frappe, mock_client_cls, mock_poll_table, mock_poll_dc, mock_correlator_cls
    ):
        """run_sync calls correlator.correlate(sync_run_id) once all tables are polled,
        and the returned count is reflected in totals."""
        # Arrange settings
        settings = MagicMock()
        settings.tables_to_sync = '["admin_member"]'
        mock_frappe.get_single.return_value = settings
        mock_frappe.db.count.return_value = 0

        # run_sync now guards with acquire_sync_lock(), which reads
        # frappe.cache().get_value(); the mocked frappe would otherwise return a
        # truthy MagicMock and make run_sync short-circuit as "lock_held". Force
        # the lock to be free so the real sync body (and correlator) runs.
        mock_frappe.cache.return_value.get_value.return_value = None

        # Log + client stubs
        log_doc = MagicMock()
        mock_frappe.new_doc.return_value = log_doc
        mock_client_cls.return_value.__enter__.return_value = mock_client_cls.return_value

        mock_poll_table.return_value = {
            "new": 1,
            "changed": 0,
            "deleted": 1,
            "unchanged": 0,
            "rows_scanned": 1,
        }
        mock_correlator = MagicMock()
        mock_correlator.correlate.return_value = 1
        mock_correlator_cls.return_value = mock_correlator

        # Act
        totals = self.service.run_sync()

        # Assert
        mock_correlator.correlate.assert_called_once()
        # sync_run_id is a positional str argument
        call_args = mock_correlator.correlate.call_args
        self.assertEqual(len(call_args.args[0]), 12)  # uuid4().hex[:12]
        self.assertEqual(totals.get("approved"), 1)


class TestComputeChangeTagsFull(EnhancedTestCase):
    """Exhaustive coverage of compute_change_tags() — pure function."""

    def test_new_known_tables(self):
        self.assertEqual(compute_change_tags("New", "admin_member", None), "New Member")
        self.assertEqual(compute_change_tags("New", "admin_membership_application", None), "New Application")
        self.assertEqual(compute_change_tags("New", "admin_division", None), "New Division")

    def test_new_unknown_table_falls_back_to_new(self):
        self.assertEqual(compute_change_tags("New", "admin_support_member", None), "New")

    def test_deleted(self):
        self.assertEqual(compute_change_tags("Deleted", "admin_member", None), "Deleted")

    def test_changed_no_fields_returns_empty(self):
        self.assertEqual(compute_change_tags("Changed", "admin_member", None), "")
        self.assertEqual(compute_change_tags("Changed", "admin_member", []), "")

    def test_changed_unmapped_fields_returns_other(self):
        tags = compute_change_tags("Changed", "admin_member", [{"field": "registration_time"}])
        self.assertEqual(tags, "Other")

    def test_changed_single_mapped_field(self):
        tags = compute_change_tags("Changed", "admin_member", [{"field": "iban"}])
        self.assertEqual(tags, "Financial")

    def test_changed_respects_tag_priority_order(self):
        # email=Contact, current_membership_status_id=Status, iban=Financial.
        # TAG_ORDER puts Status before Financial before Contact.
        tags = compute_change_tags(
            "Changed",
            "admin_member",
            [{"field": "email"}, {"field": "current_membership_status_id"}, {"field": "iban"}],
        )
        self.assertEqual(tags, "Status,Financial,Contact")

    def test_changed_dedups_same_tag(self):
        # first_name, last_name, date_of_birth all map to Personal → one tag
        tags = compute_change_tags(
            "Changed",
            "admin_member",
            [{"field": "first_name"}, {"field": "last_name"}, {"field": "date_of_birth"}],
        )
        self.assertEqual(tags, "Personal")

    def test_changed_accepts_plain_string_fields(self):
        # changed_fields entries may be bare strings, not dicts
        tags = compute_change_tags("Changed", "admin_member", ["division_id"])
        self.assertEqual(tags, "Chapter")


class TestSyncLock(EnhancedTestCase):
    """acquire_sync_lock / release_sync_lock against the REAL Frappe cache.

    CI shards multiple test processes onto ONE site sharing ONE redis cache.
    A sibling shard's frappe.clear_cache() FLUSHES the entire shared redis db,
    wiping the lock value this test just set (regardless of key uniqueness) --
    so a later get_value reads None: ``test_lock_stores_run_id`` sees None and
    ``test_acquire_then_second_acquire_blocked`` finds the key gone and wrongly
    re-acquires. Isolate the lock cache to a per-process in-memory dict for the
    duration of each test so the set->get round-trip is deterministic and immune
    to a sibling's FLUSH. ``acquire_sync_lock``/``release_sync_lock`` still call
    frappe.cache().get_value/set_value/delete_value and branch on presence, so
    the real lock LOGIC (free->acquire, held->block, release->reacquire) is
    still exercised. Patch frappe.cache (resolved fresh on every call) for the
    test's duration; assertions also go through the same patched frappe.cache().
    """

    def setUp(self):
        super().setUp()
        import verenigingen.mijnrood_sync.services.polling_service as ps
        from verenigingen.tests.fixtures.fake_cache import isolate_cache_keys

        self.ps = ps
        self._cache_ctx = isolate_cache_keys(ps._SYNC_LOCK_KEY)
        self._cache_ctx.__enter__()
        self.addCleanup(self._cache_ctx.__exit__, None, None, None)
        # Clear the lock so we start from a known-empty (in-process) state.
        ps.release_sync_lock()

    def tearDown(self):
        self.ps.release_sync_lock()
        super().tearDown()

    def test_acquire_then_second_acquire_blocked(self):
        self.assertTrue(self.ps.acquire_sync_lock("run-A"))
        # Second run cannot claim while first holds it
        self.assertFalse(self.ps.acquire_sync_lock("run-B"))

    def test_release_allows_reacquire(self):
        self.assertTrue(self.ps.acquire_sync_lock("run-A"))
        self.ps.release_sync_lock()
        self.assertTrue(self.ps.acquire_sync_lock("run-B"))

    def test_release_when_not_held_is_safe(self):
        # Release must actually clear the lock key (not just "not raise"), and a
        # second release on an already-clear key must remain a safe no-op.
        self.ps.acquire_sync_lock("run-REL")
        self.ps.release_sync_lock()
        self.assertIsNone(frappe.cache().get_value(self.ps._SYNC_LOCK_KEY))
        self.ps.release_sync_lock()  # idempotent
        self.assertIsNone(frappe.cache().get_value(self.ps._SYNC_LOCK_KEY))

    def test_lock_stores_run_id(self):
        self.ps.acquire_sync_lock("run-XYZ")
        self.assertEqual(frappe.cache().get_value(self.ps._SYNC_LOCK_KEY), "run-XYZ")


class TestComputeChangedFields(EnhancedTestCase):
    """_compute_changed_fields — diff logic, real DB for display resolution."""

    def setUp(self):
        super().setUp()
        self.service = MijnRoodPollingService()
        self._created_states = []

    def tearDown(self):
        for k in self._created_states:
            if frappe.db.exists("MijnRood Sync State", k):
                frappe.delete_doc("MijnRood Sync State", k, force=True, ignore_permissions=True)
        super().tearDown()

    def test_detects_changed_value(self):
        changed = self.service._compute_changed_fields({"first_name": "Alice"}, {"first_name": "Alicia"})
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["field"], "first_name")
        self.assertEqual(changed[0]["old"], "Alice")
        self.assertEqual(changed[0]["new"], "Alicia")
        self.assertEqual(changed[0]["label"], "First Name")

    def test_none_and_empty_string_are_equal(self):
        changed = self.service._compute_changed_fields({"phone": None}, {"phone": ""})
        self.assertEqual(changed, [])

    def test_int_vs_str_compared_as_strings(self):
        # "5" vs 5 should NOT count as a change (str() normalization)
        changed = self.service._compute_changed_fields({"id": 5}, {"id": "5"})
        self.assertEqual(changed, [])

    def test_new_key_appears_as_change(self):
        changed = self.service._compute_changed_fields({}, {"city": "Amsterdam"})
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["new"], "Amsterdam")

    def test_removed_key_appears_as_change(self):
        changed = self.service._compute_changed_fields({"city": "Amsterdam"}, {})
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["old"], "Amsterdam")

    def test_status_id_resolves_display_label(self):
        # Uses default status labels (no settings child table needed)
        changed = self.service._compute_changed_fields(
            {"current_membership_status_id": 1}, {"current_membership_status_id": 3}
        )
        self.assertEqual(len(changed), 1)
        entry = changed[0]
        self.assertIn("old_display", entry)
        self.assertIn("new_display", entry)
        # Default label map: 1 -> "Active (lid)", 3 -> "Resigned (opgezegd)"
        self.assertEqual(entry["old_display"], "Active (lid)")
        self.assertEqual(entry["new_display"], "Resigned (opgezegd)")

    def test_division_id_resolves_via_sync_state(self):
        # Seed an admin_division sync state so _resolve_division_name finds it
        self._make_division_state(7, "Amsterdam Chapter")
        changed = self.service._compute_changed_fields({"division_id": 7}, {"division_id": None})
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["old_display"], "Amsterdam Chapter")
        # new=None is normalized to "" before resolution; safe_int("")->None,
        # so display falls back to str(new_val) which is "".
        self.assertEqual(changed[0]["new_display"], "")

    def _make_division_state(self, div_id, name):
        key = f"admin_division-{div_id}"
        if frappe.db.exists("MijnRood Sync State", key):
            frappe.delete_doc("MijnRood Sync State", key, force=True, ignore_permissions=True)
        state = frappe.new_doc("MijnRood Sync State")
        state.state_key = key
        state.mijnrood_table = "admin_division"
        state.mijnrood_row_id = div_id
        state.row_checksum = "x"
        state.raw_data = json.dumps({"id": div_id, "name": name})
        state.insert(ignore_permissions=True)
        self._created_states = getattr(self, "_created_states", [])
        self._created_states.append(key)


class TestResolveDivisionName(EnhancedTestCase):
    """_resolve_division_name — DB lookup of admin_division sync state."""

    def setUp(self):
        super().setUp()
        self.service = MijnRoodPollingService()
        self._keys = []

    def tearDown(self):
        for k in self._keys:
            if frappe.db.exists("MijnRood Sync State", k):
                frappe.delete_doc("MijnRood Sync State", k, force=True, ignore_permissions=True)
        super().tearDown()

    def _make_division(self, div_id, name):
        key = f"admin_division-{div_id}"
        if frappe.db.exists("MijnRood Sync State", key):
            frappe.delete_doc("MijnRood Sync State", key, force=True, ignore_permissions=True)
        state = frappe.new_doc("MijnRood Sync State")
        state.state_key = key
        state.mijnrood_table = "admin_division"
        state.mijnrood_row_id = div_id
        state.row_checksum = "x"
        state.raw_data = json.dumps({"id": div_id, "name": name})
        state.insert(ignore_permissions=True)
        self._keys.append(key)

    def test_resolves_name(self):
        self._make_division(42, "Utrecht")
        self.assertEqual(self.service._resolve_division_name(42), "Utrecht")
        # String form of the id also resolves (safe_int)
        self.assertEqual(self.service._resolve_division_name("42"), "Utrecht")

    def test_unknown_division_returns_none(self):
        self.assertIsNone(self.service._resolve_division_name(99999))

    def test_non_int_returns_none(self):
        self.assertIsNone(self.service._resolve_division_name(None))
        self.assertIsNone(self.service._resolve_division_name(""))
        self.assertIsNone(self.service._resolve_division_name("not-a-number"))


class TestChangeSummary(EnhancedTestCase):
    """_compute_change_summary / _summary_for_new / _summary_for_changed."""

    def setUp(self):
        super().setUp()
        self.service = MijnRoodPollingService()

    def test_new_member_summary_includes_name_and_details(self):
        summary = self.service._compute_change_summary(
            "New",
            "admin_member",
            None,
            {"first_name": "Jan", "last_name": "Jansen", "email": "jan@example.org", "city": "Amsterdam"},
            None,
        )
        self.assertIn("Jan Jansen", summary)
        self.assertIn("jan@example.org", summary)
        self.assertIn("Amsterdam", summary)

    def test_new_no_data(self):
        summary = self.service._compute_change_summary("New", "admin_member", None, None, None)
        self.assertEqual(summary, "New admin_member record")

    def test_new_no_name_falls_back_to_row_id(self):
        summary = self.service._summary_for_new("admin_member", {"id": 55})
        self.assertIn("row 55", summary)

    def test_deleted_summary_uses_name(self):
        summary = self.service._compute_change_summary(
            "Deleted",
            "admin_member",
            {"first_name": "Piet", "last_name": "Pietersen"},
            None,
            None,
        )
        self.assertIn("Piet Pietersen", summary)
        self.assertIn("Deleted admin_member", summary)

    def test_deleted_unknown_name(self):
        summary = self.service._compute_change_summary("Deleted", "admin_member", {}, None, None)
        self.assertIn("unknown", summary)

    def test_changed_summary_lists_fields(self):
        changed_fields = [
            {"field": "first_name", "old": "A", "new": "B", "label": "First Name"},
        ]
        summary = self.service._compute_change_summary(
            "Changed", "admin_member", {"first_name": "A"}, {"first_name": "B"}, changed_fields
        )
        self.assertIn("First Name: A → B", summary)

    def test_changed_summary_empty_to_value(self):
        changed_fields = [{"field": "email", "old": "", "new": "x@y.z", "label": "Email"}]
        summary = MijnRoodPollingService._summary_for_changed(changed_fields)
        self.assertIn("(empty) → x@y.z", summary)

    def test_changed_summary_value_to_empty(self):
        changed_fields = [{"field": "email", "old": "x@y.z", "new": "", "label": "Email"}]
        summary = MijnRoodPollingService._summary_for_changed(changed_fields)
        self.assertIn("x@y.z → (empty)", summary)

    def test_changed_summary_truncates_at_five_fields(self):
        changed_fields = [
            {"field": f"f{i}", "old": f"o{i}", "new": f"n{i}", "label": f"L{i}"} for i in range(8)
        ]
        summary = MijnRoodPollingService._summary_for_changed(changed_fields)
        self.assertIn("(+3 more)", summary)

    def test_changed_summary_prefers_display_values(self):
        changed_fields = [
            {
                "field": "current_membership_status_id",
                "old": 1,
                "new": 3,
                "label": "Status",
                "old_display": "Active",
                "new_display": "Resigned",
            }
        ]
        summary = MijnRoodPollingService._summary_for_changed(changed_fields)
        self.assertIn("Active → Resigned", summary)

    def test_new_division_summary(self):
        summary = self.service._summary_for_new(
            "admin_division", {"name": "Den Haag", "city": "Den Haag", "email_id": "info@dh.org"}
        )
        self.assertIn("Den Haag", summary)
        self.assertIn("info@dh.org", summary)

    def test_fallthrough_summary(self):
        # Changed with no changed_fields hits the final return branch
        summary = self.service._compute_change_summary("Changed", "admin_member", {}, {}, None)
        self.assertEqual(summary, "Changed event for admin_member")


class TestFindLinkedMember(EnhancedTestCase):
    """_find_linked_member — member_id then email fallback, real Member DB."""

    def setUp(self):
        super().setUp()
        self.service = MijnRoodPollingService()
        self._members = []

    def tearDown(self):
        for name in self._members:
            if frappe.db.exists("Member", name):
                frappe.delete_doc("Member", name, force=True, ignore_permissions=True)
        super().tearDown()

    def _make_member(self, member_id=None, email=None):
        doc = frappe.new_doc("Member")
        doc.first_name = "Link"
        doc.last_name = "Target"
        if member_id is not None:
            doc.member_id = str(member_id)
        if email:
            doc.email = email
        doc.insert(ignore_permissions=True)
        self._members.append(doc.name)
        return doc

    def test_non_linkable_table_returns_none(self):
        self.assertIsNone(self.service._find_linked_member("admin_division", 1))

    def test_matches_by_member_id(self):
        m = self._make_member(member_id="900111")
        found = self.service._find_linked_member("admin_member", "900111")
        self.assertEqual(found, m.name)

    def test_falls_back_to_email(self):
        m = self._make_member(email="fallback-link@example.org")
        # member_id mismatch but email matches via row_data
        found = self.service._find_linked_member(
            "admin_member", 555000, row_data={"email": "fallback-link@example.org"}
        )
        self.assertEqual(found, m.name)

    def test_no_match_returns_none(self):
        found = self.service._find_linked_member(
            "admin_membership_application", 888777, row_data={"email": "nobody@nowhere.invalid"}
        )
        self.assertIsNone(found)


class TestUpsertSyncStateAndCreateEvent(EnhancedTestCase):
    """_upsert_sync_state + _create_sync_event against real DocTypes."""

    def setUp(self):
        super().setUp()
        self.service = MijnRoodPollingService()
        self._state_keys = []
        self._event_names = []

    def tearDown(self):
        for k in self._state_keys:
            if frappe.db.exists("MijnRood Sync State", k):
                frappe.delete_doc("MijnRood Sync State", k, force=True, ignore_permissions=True)
        for n in self._event_names:
            if frappe.db.exists("MijnRood Sync Event", n):
                frappe.delete_doc("MijnRood Sync Event", n, force=True, ignore_permissions=True)
        super().tearDown()

    def test_upsert_inserts_then_updates(self):
        from frappe.utils import now_datetime

        key = "admin_member-700001"
        self._state_keys.append(key)
        if frappe.db.exists("MijnRood Sync State", key):
            frappe.delete_doc("MijnRood Sync State", key, force=True, ignore_permissions=True)

        self.service._upsert_sync_state(
            table="admin_member",
            row_id=700001,
            checksum="sum-1",
            raw_data={"id": 700001, "first_name": "A"},
            linked_member=None,
            last_seen=now_datetime(),
        )
        self.assertTrue(frappe.db.exists("MijnRood Sync State", key))
        self.assertEqual(frappe.db.get_value("MijnRood Sync State", key, "row_checksum"), "sum-1")

        # Second call updates the existing record
        self.service._upsert_sync_state(
            table="admin_member",
            row_id=700001,
            checksum="sum-2",
            raw_data={"id": 700001, "first_name": "B"},
            linked_member=None,
            last_seen=now_datetime(),
        )
        self.assertEqual(frappe.db.get_value("MijnRood Sync State", key, "row_checksum"), "sum-2")
        raw = frappe.db.get_value("MijnRood Sync State", key, "raw_data")
        self.assertEqual(json.loads(raw)["first_name"], "B")

    def test_create_sync_event_persists_with_tags(self):
        from frappe.utils import now_datetime

        before = set(frappe.get_all("MijnRood Sync Event", pluck="name"))
        self.service._create_sync_event(
            event_type="Changed",
            table="admin_member",
            row_id=700002,
            old_data={"iban": "OLD"},
            new_data={"iban": "NEW"},
            changed_fields=[{"field": "iban", "old": "OLD", "new": "NEW", "label": "IBAN"}],
            linked_member=None,
            sync_run_id="run-evt",
            detected_at=now_datetime(),
        )
        after = set(frappe.get_all("MijnRood Sync Event", pluck="name"))
        new_names = after - before
        self.assertEqual(len(new_names), 1)
        name = new_names.pop()
        self._event_names.append(name)
        doc = frappe.get_doc("MijnRood Sync Event", name)
        self.assertEqual(doc.event_type, "Changed")
        self.assertEqual(doc.change_tags, "Financial")
        self.assertEqual(doc.status, "Pending")
        self.assertEqual(json.loads(doc.new_data), {"iban": "NEW"})


class TestDivisionContactFetchFailure(EnhancedTestCase):
    """#3391 part 2: a failing division_member fetch logs once per day, unless the table is missing."""

    TITLE = "MijnRood table fetch failed: division_member"

    def setUp(self):
        super().setUp()
        self.service = MijnRoodPollingService()
        self.addCleanup(lambda: frappe.db.delete("Error Log", {"method": self.TITLE}))
        frappe.db.delete("Error Log", {"method": self.TITLE})

    def _poll_failing_with(self, exc):
        client = MagicMock()
        client.fetch_division_contacts.side_effect = exc
        settings = MagicMock(last_division_contacts_hash=None)
        self.assertEqual(self.service._poll_division_contacts(client, settings, "run-3391"), 0)

    def _logs(self):
        return frappe.get_all("Error Log", filters={"method": self.TITLE}, fields=["name", "error"])

    def test_real_fault_logs_once_per_day(self):
        for _ in range(2):
            self._poll_failing_with(pymysql.err.OperationalError(1142, "SELECT command denied"))
        logs = self._logs()
        self.assertEqual(len(logs), 1)
        self.assertIn("SELECT command denied", logs[0].error)

    def test_a_different_programming_error_still_logs(self):
        self._poll_failing_with(pymysql.err.ProgrammingError(1064, "You have an error in your SQL syntax"))
        self.assertEqual(len(self._logs()), 1)

    def test_missing_table_stays_quiet_whatever_the_message_says(self):
        self._poll_failing_with(pymysql.err.ProgrammingError(1146, "Table 'x.division_member' doesn't exist"))
        self._poll_failing_with(pymysql.err.ProgrammingError(1146, "boom"))
        self.assertEqual(self._logs(), [])

    def test_failure_logs_again_on_a_later_day(self):
        exc = pymysql.err.OperationalError(1142, "denied")
        self._poll_failing_with(exc)
        frappe.db.set_value("Error Log", self._logs()[0].name, "creation", add_days(now_datetime(), -1))
        self._poll_failing_with(exc)
        self.assertEqual(len(self._logs()), 2)


class TestPollTable(EnhancedTestCase):
    """_poll_table end-to-end with a STUBBED client (external DB boundary only).

    The client's fetch_row_checksums / fetch_rows_by_ids are stubbed with canned
    rows. Everything else — change classification, Sync Event creation, Sync
    State upsert/delete — runs for real and is asserted against the live DB.
    """

    def setUp(self):
        super().setUp()
        self.service = MijnRoodPollingService()
        self._state_keys = []
        self._event_run_id = None

    def tearDown(self):
        for k in self._state_keys:
            if frappe.db.exists("MijnRood Sync State", k):
                frappe.delete_doc("MijnRood Sync State", k, force=True, ignore_permissions=True)
        if self._event_run_id:
            for n in frappe.get_all(
                "MijnRood Sync Event", filters={"sync_run_id": self._event_run_id}, pluck="name"
            ):
                frappe.delete_doc("MijnRood Sync Event", n, force=True, ignore_permissions=True)
        super().tearDown()

    def _make_client(self, checksums, rows_by_id):
        client = MagicMock()
        client.fetch_row_checksums.return_value = checksums
        client.fetch_rows_by_ids.return_value = list(rows_by_id.values())
        return client

    def _make_seed_state(self, table, row_id, checksum, raw_data):
        key = f"{table}-{row_id}"
        if frappe.db.exists("MijnRood Sync State", key):
            frappe.delete_doc("MijnRood Sync State", key, force=True, ignore_permissions=True)
        state = frappe.new_doc("MijnRood Sync State")
        state.state_key = key
        state.mijnrood_table = table
        state.mijnrood_row_id = row_id
        state.row_checksum = checksum
        state.raw_data = json.dumps(raw_data)
        state.insert(ignore_permissions=True)
        self._state_keys.append(key)
        return key

    def _stats_and_artifacts(self, table, row_id, run_id):
        events = frappe.get_all("MijnRood Sync Event", filters={"sync_run_id": run_id}, pluck="name")
        return events, frappe.db.get_value("MijnRood Sync State", f"{table}-{row_id}", "raw_data")

    def _poll_division_with_failing_email_join_3430(self, run_id, row_id):
        """Real client + real _poll_table; only the remote DB connection is faked."""
        client = self._division_client_with_failing_email_join_3430(row_id)
        return self.service._poll_table(client, "admin_division", run_id)

    def _division_client_with_failing_email_join_3430(self, row_id):
        from verenigingen.mijnrood_sync.client import MijnRoodDatabaseClient

        client = MijnRoodDatabaseClient(settings=MagicMock(db_name="rood"))
        client.fetch_row_checksums = MagicMock(return_value={row_id: "cs-live"})
        row = {"id": row_id, "name": "Amsterdam", "email_id": 99}

        class _Cursor:
            def __init__(self, n):
                self.n = n

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, query, params=None):
                if self.n == 3:  # 1 = column list, 2 = row fetch, 3 = email join
                    raise RuntimeError("join failed")

            def fetchall(self):
                return [{"COLUMN_NAME": c} for c in ("id", "name", "email_id")] if self.n == 1 else [row]

        conn = MagicMock()
        counter = iter(range(1, 10))
        conn.cursor.side_effect = lambda: _Cursor(next(counter))
        client._connection = conn
        return client

    def test_division_row_with_failed_email_lookup_writes_no_event_and_no_state_3430(self):
        run_id, row_id = "polltest-3430", 710034
        title = "MijnRood division email lookup failed: admin_division"
        self._event_run_id = run_id
        self._state_keys.append(f"admin_division-{row_id}")
        self.addCleanup(lambda: frappe.db.delete("Error Log", {"method": title}))
        frappe.db.delete("Error Log", {"method": title})
        stats = self._poll_division_with_failing_email_join_3430(run_id, row_id)
        events, state = self._stats_and_artifacts("admin_division", row_id, run_id)
        self.assertEqual(events, [])
        self.assertIsNone(state)
        self.assertEqual(stats["new"], 0)
        self.assertEqual(len(frappe.get_all("Error Log", filters={"method": title})), 1)

    def test_division_row_skipped_by_failed_email_lookup_is_counted_in_stats_3890(self):
        """#3890: the skip is invisible unless the poller's stats carry it (errors = rows skipped)."""
        run_id, row_id = "polltest-3890", 710035
        title = "MijnRood division email lookup failed: admin_division"
        self._event_run_id = run_id
        self._state_keys.append(f"admin_division-{row_id}")
        self.addCleanup(lambda: frappe.db.delete("Error Log", {"method": title}))
        frappe.db.delete("Error Log", {"method": title})
        stats = self._poll_division_with_failing_email_join_3430(run_id, row_id)
        self.assertEqual(stats["errors"], 1)

    def test_run_summary_reports_rows_skipped_by_failed_division_email_lookup_3890(self):
        """#3890 through run_sync: last_sync_message (what staff read) names the skipped rows."""
        from verenigingen.mijnrood_sync.services import polling_service as ps

        run_id, row_id = "polltest-3890-run", 710036
        title = "MijnRood division email lookup failed: admin_division"
        self._event_run_id = run_id
        self._state_keys.append(f"admin_division-{row_id}")
        self.addCleanup(lambda: frappe.db.delete("Error Log", {"method": title}))
        frappe.db.delete("Error Log", {"method": title})
        settings = MagicMock(tables_to_sync='["admin_division"]')

        client = self._division_client_with_failing_email_join_3430(row_id)

        with patch.object(ps, "MijnRoodDatabaseClient", return_value=client), patch.object(
            type(client), "__enter__", lambda s: s
        ), patch.object(type(client), "__exit__", lambda s, *a: False), patch.object(
            MijnRoodPollingService, "_poll_division_contacts", return_value=0
        ), patch.object(
            ps.ApplicationApprovalCorrelator, "correlate", return_value=0
        ), patch.object(
            ps.frappe.db, "commit"
        ):
            totals = self.service._run_sync_locked(settings, run_id, ps.now_datetime())
        self.assertEqual(totals["errors"], 1)
        message = settings.db_set.call_args.args[0]["last_sync_message"]
        self.assertIn("1 rows skipped", message)

    def _run_locked_recording_outcome_4346(self, run_id, tables, division_client_or_none):
        """Real _run_sync_locked and real Sync Log; only the remote DB client is stubbed.

        Returns (settings_mock, saved Sync Log values). Settings is a MagicMock (as in the
        #3890 test above), so last_sync_* are read from the db_set call, not a stored row.
        """
        from verenigingen.mijnrood_sync.services import polling_service as ps

        settings = MagicMock(tables_to_sync=json.dumps(tables), last_division_contacts_hash=None)
        client = division_client_or_none
        self.addCleanup(lambda: frappe.db.delete("MijnRood Sync Log", {"name": run_id}))
        with patch.object(ps, "MijnRoodDatabaseClient", return_value=client), patch.object(
            type(client), "__enter__", lambda s: s
        ), patch.object(type(client), "__exit__", lambda s, *a: False), patch.object(
            ps.ApplicationApprovalCorrelator, "correlate", return_value=0
        ), patch.object(
            ps.frappe.db, "commit"
        ):
            self.service._run_sync_locked(settings, run_id, ps.now_datetime())
        log = frappe.db.get_value("MijnRood Sync Log", run_id, ["status", "error_message"], as_dict=True)
        return settings.db_set.call_args.args[0], log

    def _clean_division_client_4346(self):
        client = MagicMock()
        client.fetch_division_contacts.return_value = {}
        return client

    def test_run_with_a_skipped_row_is_partial_in_log_and_settings_4346(self):
        run_id, row_id = "polltest-4346-skip", 710046
        title = "MijnRood division email lookup failed: admin_division"
        self._event_run_id = run_id
        self._state_keys.append(f"admin_division-{row_id}")
        self.addCleanup(lambda: frappe.db.delete("Error Log", {"method": title}))
        client = self._division_client_with_failing_email_join_3430(row_id)
        client.fetch_division_contacts = MagicMock(return_value={})
        written, log = self._run_locked_recording_outcome_4346(run_id, ["admin_division"], client)
        self.assertEqual(log.status, "Partial")
        self.assertIn("1 rows skipped", log.error_message)
        self.assertEqual(written["last_sync_status"], "Partial")
        self.assertIn("1 rows skipped", written["last_sync_message"])

    def test_run_with_a_failed_division_member_fetch_is_partial_and_names_it_4347(self):
        run_id = "polltest-4347-fetch"
        title = "MijnRood table fetch failed: division_member"
        self.addCleanup(lambda: frappe.db.delete("Error Log", {"method": title}))
        client = MagicMock()
        client.fetch_division_contacts.side_effect = pymysql.err.OperationalError(1142, "denied")
        written, log = self._run_locked_recording_outcome_4346(run_id, [], client)
        self.assertEqual(log.status, "Partial")
        self.assertIn("division_member", log.error_message)
        self.assertEqual(written["last_sync_status"], "Partial")
        self.assertIn("division_member", written["last_sync_message"])

    def test_settings_status_select_offers_partial_4346(self):
        options = frappe.get_meta("MijnRood Sync Settings").get_field("last_sync_status").options
        self.assertIn("Partial", options.split("\n"))

    def test_control_clean_run_stays_success_with_no_message_line_4346(self):
        run_id = "polltest-4346-clean"
        written, log = self._run_locked_recording_outcome_4346(run_id, [], self._clean_division_client_4346())
        self.assertEqual(log.status, "Success")
        self.assertFalse(log.error_message)
        self.assertEqual(written["last_sync_status"], "Success")

    def test_control_missing_division_member_table_is_not_a_failure_4347(self):
        run_id = "polltest-4347-missing"
        client = MagicMock()
        client.fetch_division_contacts.side_effect = pymysql.err.ProgrammingError(1146, "no table")
        written, log = self._run_locked_recording_outcome_4346(run_id, [], client)
        self.assertEqual(log.status, "Success")
        self.assertEqual(written["last_sync_status"], "Success")

    def test_new_row_deleted_before_fetch_is_skipped(self):
        run_id, row_id = "polltest-3391-new", 710031
        self._event_run_id = run_id
        self._state_keys.append(f"admin_member-{row_id}")
        client = self._make_client(checksums={row_id: "cs-live"}, rows_by_id={})
        stats = self.service._poll_table(client, "admin_member", run_id)
        events, state = self._stats_and_artifacts("admin_member", row_id, run_id)
        self.assertEqual(events, [])
        self.assertIsNone(state)
        # #3890: a row deleted before the fetch is not a skipped row; it must not be counted as one.
        self.assertEqual(stats["errors"], 0)

    def test_changed_row_deleted_before_fetch_is_skipped(self):
        run_id, row_id = "polltest-3391-chg", 710032
        self._event_run_id = run_id
        self._make_seed_state("admin_member", row_id, "cs-old", {"id": row_id, "first_name": "Old"})
        client = self._make_client(checksums={row_id: "cs-live"}, rows_by_id={})
        stats = self.service._poll_table(client, "admin_member", run_id)
        events, state = self._stats_and_artifacts("admin_member", row_id, run_id)
        self.assertEqual(events, [])
        self.assertEqual(json.loads(state), {"id": row_id, "first_name": "Old"})
        self.assertEqual(stats["errors"], 0)

    def test_persistently_failing_changed_row_logs_its_cause_once_per_day(self):
        run_id, row_id = "polltest-3391-fail", 710033
        title = f"MijnRood row skipped: admin_member {row_id}"
        self._event_run_id = run_id
        self.addCleanup(lambda: frappe.db.delete("Error Log", {"method": title}))
        # valid JSON that is not a dict: the Changed branch raises AttributeError on it
        self._make_seed_state("admin_member", row_id, "cs-old", [1, 2])
        client = self._make_client(
            checksums={row_id: "cs-live"}, rows_by_id={row_id: {"id": row_id, "first_name": "X"}}
        )
        for _ in range(2):
            stats = self.service._poll_table(client, "admin_member", run_id)
            self.assertEqual(stats["errors"], 1)
        logs = frappe.get_all("Error Log", filters={"method": title}, fields=["error"])
        self.assertEqual(len(logs), 1)
        self.assertIn("AttributeError", logs[0].error)

    def test_new_row_creates_event_and_state(self):
        run_id = "polltest-new"
        self._event_run_id = run_id
        row_id = 710001
        self._state_keys.append(f"admin_member-{row_id}")
        client = self._make_client(
            checksums={row_id: "cs-new"},
            rows_by_id={row_id: {"id": row_id, "first_name": "New", "last_name": "Person"}},
        )

        stats = self.service._poll_table(client, "admin_member", run_id)

        self.assertEqual(stats["new"], 1)
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(stats["deleted"], 0)
        self.assertEqual(stats["rows_scanned"], 1)
        # Sync State created
        self.assertTrue(frappe.db.exists("MijnRood Sync State", f"admin_member-{row_id}"))
        # Sync Event created
        events = frappe.get_all(
            "MijnRood Sync Event",
            filters={"sync_run_id": run_id, "event_type": "New"},
            pluck="name",
        )
        self.assertEqual(len(events), 1)

    def test_changed_row_creates_changed_event(self):
        run_id = "polltest-chg"
        self._event_run_id = run_id
        row_id = 710002
        self._make_seed_state(
            "admin_member", row_id, "cs-old", {"id": row_id, "first_name": "Old", "email": "x@y.z"}
        )
        client = self._make_client(
            checksums={row_id: "cs-new"},  # different checksum → changed
            rows_by_id={row_id: {"id": row_id, "first_name": "New", "email": "x@y.z"}},
        )

        stats = self.service._poll_table(client, "admin_member", run_id)

        self.assertEqual(stats["changed"], 1)
        self.assertEqual(stats["new"], 0)
        # State checksum updated
        self.assertEqual(
            frappe.db.get_value("MijnRood Sync State", f"admin_member-{row_id}", "row_checksum"),
            "cs-new",
        )
        events = frappe.get_all(
            "MijnRood Sync Event",
            filters={"sync_run_id": run_id, "event_type": "Changed"},
            pluck="name",
        )
        self.assertEqual(len(events), 1)

    def test_deleted_row_creates_event_and_removes_state(self):
        run_id = "polltest-del"
        self._event_run_id = run_id
        row_id = 710003
        key = self._make_seed_state("admin_member", row_id, "cs-old", {"id": row_id, "first_name": "Gone"})
        # MijnRood no longer returns this row
        client = self._make_client(checksums={}, rows_by_id={})

        stats = self.service._poll_table(client, "admin_member", run_id)

        self.assertEqual(stats["deleted"], 1)
        # State removed
        self.assertFalse(frappe.db.exists("MijnRood Sync State", key))
        events = frappe.get_all(
            "MijnRood Sync Event",
            filters={"sync_run_id": run_id, "event_type": "Deleted"},
            pluck="name",
        )
        self.assertEqual(len(events), 1)

    def test_unchanged_row_no_event(self):
        run_id = "polltest-unchg"
        self._event_run_id = run_id
        row_id = 710004
        self._make_seed_state("admin_member", row_id, "cs-same", {"id": row_id, "first_name": "Same"})
        client = self._make_client(checksums={row_id: "cs-same"}, rows_by_id={})

        stats = self.service._poll_table(client, "admin_member", run_id)

        self.assertEqual(stats["unchanged"], 1)
        self.assertEqual(stats["new"], 0)
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(stats["deleted"], 0)
        # No events created
        events = frappe.get_all("MijnRood Sync Event", filters={"sync_run_id": run_id}, pluck="name")
        self.assertEqual(len(events), 0)
        # fetch_rows_by_ids not called (no new/changed rows)
        client.fetch_rows_by_ids.assert_not_called()


class TestRowSavepoint(EnhancedTestCase):
    """_row_savepoint — isolates per-row failures, increments error stats."""

    def setUp(self):
        super().setUp()
        self.service = MijnRoodPollingService()

    def test_successful_block_no_error(self):
        stats = {"errors": 0}
        with self.service._row_savepoint(1, "admin_member", stats):
            pass
        self.assertEqual(stats["errors"], 0)

    def test_exception_caught_and_counted(self):
        stats = {"errors": 0}
        # Exception inside the block must NOT propagate
        with self.service._row_savepoint(2, "admin_member", stats):
            raise ValueError("bad row")
        self.assertEqual(stats["errors"], 1)

    # --- #3391: a row that keeps failing leaves ONE Error Log per row per day ---

    def _fail_row(self, row_id, table="admin_member"):
        with self.service._row_savepoint(row_id, table, {"errors": 0}):
            raise ValueError(f"cause-{row_id}")

    def _row_error_logs(self, row_id, table="admin_member"):
        return frappe.get_all(
            "Error Log",
            filters={"method": f"MijnRood row skipped: {table} {row_id}"},
            fields=["name", "error"],
        )

    def _new_row_id(self):
        row_id = f"t3391-{uuid.uuid4().hex[:8]}"
        self.addCleanup(
            lambda: frappe.db.delete("Error Log", {"method": ("like", f"%{row_id}%")}),
        )
        return row_id

    def test_failing_row_logged_once_per_day_with_cause(self):
        row_id = self._new_row_id()
        self._fail_row(row_id)
        self._fail_row(row_id)  # the next 15-minute run, same day
        logs = self._row_error_logs(row_id)
        self.assertEqual(len(logs), 1)
        self.assertIn(f"cause-{row_id}", logs[0].error)

    def test_failing_row_logged_again_on_a_later_day(self):
        row_id = self._new_row_id()
        self._fail_row(row_id)
        frappe.db.set_value(
            "Error Log", self._row_error_logs(row_id)[0].name, "creation", add_days(now_datetime(), -1)
        )
        self._fail_row(row_id)
        self.assertEqual(len(self._row_error_logs(row_id)), 2)

    def test_a_different_failing_row_gets_its_own_log(self):
        # One id is a prefix of the other, so a prefix-LIKE dedup would swallow the second.
        first = self._new_row_id()
        second = first + "7"
        self._fail_row(second)  # longer id first: a prefix-LIKE on `first` would match it
        self._fail_row(first)
        self.assertEqual(len(self._row_error_logs(first)), 1)
        self.assertEqual(len(self._row_error_logs(second)), 1)
