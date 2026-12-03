"""
#1003: a test must not wrap a Donation insert/save in ``patch("frappe.sendmail")``.

``Donation.after_insert`` / ``on_update`` queue their email with ``frappe.enqueue``
(a job for an RQ worker in another process), so no ``frappe.sendmail`` call
happens in the test process and the patch protects nothing. It also hides what
really happens. Assert on the enqueue instead (see
``test_donation.py::test_insert_enqueues_donation_confirmation_email``).

A patch around code that DOES call ``frappe.sendmail`` in-process (e.g. an Active
Periodic Donation Agreement insert, via EmailService) is legitimate; the scan only
flags a patch whose body inserts/saves a Donation.
"""

import ast
import os
import unittest

import verenigingen

_DONATION_HELPERS_1003 = ("_insert_donation", "_make_and_insert_donation")


def _is_sendmail_patch_1003(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, (ast.Name, ast.Attribute))
        and getattr(node.func, "attr", getattr(node.func, "id", "")) == "patch"
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "frappe.sendmail"
    )


def _saves_donation_1003(body_nodes):
    for stmt in body_nodes:
        for n in ast.walk(stmt):
            if not isinstance(n, ast.Call):
                continue
            f = n.func
            if isinstance(f, ast.Attribute) and f.attr in ("insert", "save"):
                recv = f.value
                if isinstance(recv, ast.Name) and "donation" in recv.id.lower() and "agreement" not in recv.id.lower():
                    return True
            name = getattr(f, "attr", getattr(f, "id", ""))
            if name in _DONATION_HELPERS_1003:
                return True
    return False


def find_donation_sendmail_patches_1003(source):
    """Line numbers of sendmail patches (with-block or decorator) around a Donation save."""
    hits = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            if any(_is_sendmail_patch_1003(i.context_expr) for i in node.items) and _saves_donation_1003(
                node.body
            ):
                hits.append(node.lineno)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(_is_sendmail_patch_1003(d) for d in node.decorator_list) and _saves_donation_1003(node.body):
                hits.append(node.lineno)
    return hits


class TestDonationSendmailPatchRatchet1003(unittest.TestCase):
    def test_no_test_patches_sendmail_around_a_donation_save(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(verenigingen.__file__)))
        root = os.path.join(root, "verenigingen")
        offenders = []
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                if not (fn.startswith("test_") and fn.endswith(".py")):
                    continue
                path = os.path.join(dirpath, fn)
                with open(path, encoding="utf-8") as fh:
                    src = fh.read()
                if "frappe.sendmail" not in src or "onation" not in src:
                    continue
                try:
                    lines = find_donation_sendmail_patches_1003(src)
                except SyntaxError:
                    continue
                offenders += [f"{os.path.relpath(path, root)}:{n}" for n in lines]
        self.assertEqual(offenders, [], "patch('frappe.sendmail') around a Donation save is inert (#1003)")

    def test_scanner_flags_the_wrong_shapes_and_spares_the_right_ones(self):
        flagged = (
            "def t():\n    with patch('frappe.sendmail'):\n        donation.insert()\n"
            "def u(self):\n    with patch(\"frappe.sendmail\") as m:\n        self._insert_donation()\n"
            "@patch('frappe.sendmail')\ndef v(self, m):\n    donation.save()\n"
        )
        self.assertEqual(len(find_donation_sendmail_patches_1003(flagged)), 3)
        spared = (
            "def a():\n    with patch('frappe.sendmail'):\n        agreement.insert()\n"
            "def b():\n    with patch('frappe.enqueue'):\n        donation.insert()\n"
            "def c():\n    donation.insert()\n"
        )
        self.assertEqual(find_donation_sendmail_patches_1003(spared), [])
