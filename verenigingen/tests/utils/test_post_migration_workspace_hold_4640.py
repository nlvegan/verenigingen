"""#4640: the post-migration workspace check still selects no workspace, now on purpose.

It selected none by accident: QueryBuilder added docstatus=1, which no Workspace has. Selecting them
would hand each one to workspace_health.quick_fix, which replaces the whole page content with its card
list and commits. Whether that should happen is not decided, so the lookup stays off.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.post_migration_hooks import get_potentially_affected_workspaces


class TestPostMigrationWorkspaceHold4640(EnhancedTestCase):
    def test_a_workspace_that_meets_every_other_criterion_is_not_selected(self):
        workspace = frappe.new_doc("Workspace")
        workspace.update(
            {
                "name": f"WS4640 {self.uid}",
                "title": f"WS4640 {self.uid}",
                "label": f"WS4640 {self.uid}",
                "module": "Verenigingen",
                "public": 1,
                "is_hidden": 0,
                "content": "[]",
            }
        )
        card = workspace.append("links", {"type": "Card Break", "label": "Card"})
        # db_insert: a real insert of a public Workspace writes its JSON into the app on a dev site.
        workspace.db_insert()
        card.parent = workspace.name
        card.db_insert()

        self.assertTrue(frappe.db.exists("Workspace", {"name": workspace.name, "public": 1, "is_hidden": 0}))
        self.assertTrue(frappe.db.exists("Workspace Link", {"parent": workspace.name, "type": "Card Break"}))
        self.assertEqual(get_potentially_affected_workspaces(), [])
