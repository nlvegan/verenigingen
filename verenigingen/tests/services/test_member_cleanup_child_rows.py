"""#3351: a deleted Member must leave no child-table rows behind.

The "clean up all child table records" loop in
MemberCleanupService.handle_member_deletion never executed (it passed an
already-prefixed name to frappe.db.table_exists). These tests pin the
outcome through the real flow (frappe.delete_doc -> Member.on_trash -> the
service, then Frappe's own delete_children), so it holds with or without
that loop.

Probe shortcut, stated: the child rows are written with ``row.db_insert()``
(exactly how Frappe persists a child row) rather than Member.save(), because
save() would validate links (a real Chapter, a SEPA Mandate) that are not the
subject here.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

# Member Table fields -> a minimal row. Derived from the Member meta below.
_ROW_DEFAULTS = {
    "volunteer_expenses": {},
    "payment_history": {},
    "iban_history": {"iban": "NL91ABNA0417164300", "bank_account_name": "X", "from_date": "2026-01-01"},
    "sepa_mandates": {"sepa_mandate": "SEPA-X"},
    "chapter_membership_history": {
        "chapter_name": "X",
        "assignment_type": "Member",
        "start_date": "2026-01-01",
    },
    "fee_change_history": {
        "change_date": "2026-01-01 00:00:00",
        "new_dues_rate": 1,
        "change_type": "Initial",
        "reason": "x",
        "changed_by": "Administrator",
    },
}


class TestMemberDeletionLeavesNoChildRows(EnhancedTestCase):
    def _seed_child_rows(self, member):
        meta = frappe.get_meta("Member")
        seeded = {}
        for fieldname, values in _ROW_DEFAULTS.items():
            options = meta.get_field(fieldname).options
            row = member.append(fieldname, dict(values))
            row.db_insert()
            seeded[options] = frappe.db.count(options, {"parent": member.name})
        return seeded

    def test_every_member_child_table_is_emptied_on_delete(self):
        doomed = self.create_test_member(
            first_name="Kid", last_name="Doomed", email="kid.doomed3351@example.com"
        )
        keeper = self.create_test_member(
            first_name="Kid", last_name="Keeper", email="kid.keeper3351@example.com"
        )
        doomed_rows = self._seed_child_rows(doomed)
        keeper_rows = self._seed_child_rows(keeper)
        self.assertTrue(all(n == 1 for n in doomed_rows.values()), doomed_rows)

        frappe.delete_doc("Member", doomed.name, force=True)

        for child_doctype in doomed_rows:
            with self.subTest(child_doctype=child_doctype):
                self.assertEqual(
                    frappe.db.count(child_doctype, {"parent": doomed.name}),
                    0,
                    f"{child_doctype} rows orphaned after Member delete",
                )
                self.assertEqual(
                    frappe.db.count(child_doctype, {"parent": keeper.name}),
                    keeper_rows[child_doctype],
                    f"{child_doctype}: another member's rows were touched",
                )


class TestCleanupEngineMemberChildList(EnhancedTestCase):
    def test_engine_child_list_matches_member_table_fields(self):
        """The raw-SQL cleanup engine bypasses delete_doc, so its list must equal Member's real child tables."""
        from scripts.migration.member_import_cleanup import MEMBER_CHILD_DOCTYPES

        real = {d.options for d in frappe.get_meta("Member").get_table_fields()}
        self.assertEqual(set(MEMBER_CHILD_DOCTYPES), real)
