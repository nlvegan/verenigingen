"""#1947: pin the accepted (won't-fix) residual of permission_allowed_without_oracle.

The maintainer ruled (2026-12-04) that ONE channel stays different between an
unknown id and a real-but-forbidden id, and that it is documented, not closed:
the number of ``frappe.db.sql`` calls. An unknown name stops at the existence
lookup inside ``frappe.has_permission`` (1 query); a real forbidden name goes
on to the permission tables and the doctype's own ``has_permission`` hook.
Re-measured on Frappe 16.63.1 for a caller WITHOUT read on the doctype
(Verenigingen Volunteer): Chapter 3 vs 1, Member 3 vs 1 (the issue's earlier
figure of 5 vs 1 counted MariaDB ``Questions``, which also sees the cache-miss
and lazy-load queries; the gap is data- and caller-dependent either way).

Every OTHER channel is identical and is pinned here as the control: return
value (False), no exception, and ``frappe.message_log`` (empty on both).

These tests are a tripwire in both directions:
- the gap CLOSES (unknown count == forbidden count): the docstring note in
  permission_existence_guard.py is now stale, update it and this file;
- the gap WIDENS beyond the bound, or the unknown path does more than the one
  existence lookup: the residual is larger than the one the maintainer accepted.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.query_counter import count_queries
from verenigingen.utils.security.permission_existence_guard import permission_allowed_without_oracle

# Measured gap on this Frappe: 2 (3 vs 1). The issue's thread saw 2..5 with a
# different counter; 5 is the widest gap the maintainer was shown and accepted.
ACCEPTED_MAX_EXTRA_QUERIES = 5


class TestPermissionGuardQueryResidual1947(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.outsider = f"peg1947-{frappe.generate_hash()[:8]}@test.invalid"
        self.create_test_user(self.outsider, roles=["Verenigingen Volunteer"])
        self.chapter = self.create_test_chapter()
        self.member = self.create_test_member(
            first_name="Residual", last_name="Probe1947", birth_date="1985-06-15"
        )

    def _measure_guard_call(self, doctype, name):
        """(allowed, query_count, message_log_delta) for one warmed guard call."""
        permission_allowed_without_oracle(doctype, "read", name)  # warm caches
        log_len = len(frappe.message_log)
        with count_queries() as counter:
            allowed = permission_allowed_without_oracle(doctype, "read", name)
        return allowed, len(counter.queries), list(frappe.message_log[log_len:])

    def _assert_residual_is_only_the_query_count(self, doctype, real_name):
        unknown_name = f"NOPE-1947-{frappe.generate_hash()[:8]}"
        with self.as_user(self.outsider):
            real_allowed, real_queries, real_log = self._measure_guard_call(doctype, real_name)
            unk_allowed, unk_queries, unk_log = self._measure_guard_call(doctype, unknown_name)

        # Control: the caller really is forbidden on the real row (not a
        # vacuous pass where both are False because nothing exists).
        self.assertFalse(real_allowed)
        self.assertFalse(unk_allowed)
        self.assertEqual(real_log, [])
        self.assertEqual(unk_log, [])

        self.assertEqual(
            unk_queries,
            1,
            f"{doctype}: unknown id should cost only the existence lookup, got {unk_queries}",
        )
        self.assertGreater(
            real_queries,
            unk_queries,
            f"{doctype}: the accepted #1947 gap has closed ({real_queries} vs {unk_queries}); "
            "update the docstring note in permission_existence_guard.py and this file",
        )
        self.assertLessEqual(
            real_queries - unk_queries,
            ACCEPTED_MAX_EXTRA_QUERIES,
            f"{doctype}: the #1947 residual widened ({real_queries} vs {unk_queries})",
        )

    def test_chapter_residual_is_only_the_query_count(self):
        self._assert_residual_is_only_the_query_count("Chapter", self.chapter.name)

    def test_member_residual_is_only_the_query_count(self):
        self._assert_residual_is_only_the_query_count("Member", self.member.name)
