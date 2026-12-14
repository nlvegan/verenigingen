"""Role-name lists must name real Roles, not a Role Profile or a typo (#3882, from #1512).

"Verenigingen System Administrator" is a Role Profile and "Verenigingen System Admin" is
nothing at all; matched against ``frappe.get_roles()`` neither can ever hit. The lists live
inside function bodies, so they are read from the source with ``ast`` and every string in
them is looked up in the ``Role`` table of the site.
"""

import ast
import os

import frappe
from frappe.tests.utils import FrappeTestCase

import verenigingen
from verenigingen.utils.constants import Roles

APP_DIR = os.path.dirname(verenigingen.__file__)

# (file, name of the assignment target or dict key holding the role list)
ROLE_LISTS_3882 = [
    ("www/dues_invoice_manager.py", "financial_roles"),
    ("utils/project_permissions.py", "privileged"),
    ("utils/error_handling.py", "error_notification_roles"),
]


def _role_names_3882(relpath, label):
    with open(os.path.join(APP_DIR, relpath)) as fh:
        tree = ast.parse(fh.read())
    values = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == label for t in node.targets
        ):
            values.append(node.value)
        elif isinstance(node, ast.Dict):
            values.extend(v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant) and k.value == label)
    names = []
    for value in values:
        for elt in ast.walk(value):
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                names.append(elt.value)
            elif isinstance(elt, ast.Attribute) and isinstance(elt.value, ast.Name) and elt.value.id == "Roles":
                names.append(getattr(Roles, elt.attr))
    return names


class TestNonexistentRoleNames3882(FrappeTestCase):
    def test_every_listed_name_is_a_real_role(self):
        bad = {}
        for relpath, label in ROLE_LISTS_3882:
            names = _role_names_3882(relpath, label)
            self.assertIn(Roles.SYSTEM_MANAGER, names, f"{label}: extraction found no list (control)")
            bad[f"{relpath}:{label}"] = [n for n in names if not frappe.db.exists("Role", n)]
        self.assertEqual({k: v for k, v in bad.items() if v}, {}, "lists name non-Role entries")

    def test_control_the_extractor_sees_the_dead_names_when_present(self):
        # Control: a scan that cannot see a bad literal proves nothing.
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".py", dir=APP_DIR, delete=False) as fh:
            fh.write('x = {"error_notification_roles": ["Verenigingen System Admin"]}\n')
        try:
            names = _role_names_3882(os.path.basename(fh.name), "error_notification_roles")
        finally:
            os.unlink(fh.name)
        self.assertEqual(names, ["Verenigingen System Admin"])
        self.assertFalse(frappe.db.exists("Role", "Verenigingen System Admin"))
        self.assertFalse(frappe.db.exists("Role", "Verenigingen System Administrator"))
