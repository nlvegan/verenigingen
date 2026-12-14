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
import re
import unittest

import verenigingen

_DONATION_HELPER_1003 = re.compile(r"^_?(insert|create|make)\w*donation$")


def _call_name_1003(func):
    return getattr(func, "attr", getattr(func, "id", ""))


def _is_patch_func_1003(func):
    return _call_name_1003(func) == "patch"


def _is_sendmail_patch_1003(node):
    """patch("frappe.sendmail"), patch(target="frappe.sendmail"), patch.object(frappe, "sendmail")."""
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    if _is_patch_func_1003(f):
        values = list(node.args[:1]) + [k.value for k in node.keywords if k.arg == "target"]
        return any(isinstance(v, ast.Constant) and v.value == "frappe.sendmail" for v in values)
    if isinstance(f, ast.Attribute) and f.attr == "object" and _is_patch_func_1003(f.value):
        a = node.args
        if len(a) >= 2 and isinstance(a[1], ast.Constant) and a[1].value == "sendmail":
            return _call_name_1003(a[0]) == "frappe"
    return False


def _is_donation_ctor_1003(node):
    """frappe.get_doc({...doctype: Donation}) / frappe.new_doc("Donation") / get_doc("Donation", ...)."""
    if not (isinstance(node, ast.Call) and _call_name_1003(node.func) in ("get_doc", "new_doc")):
        return False
    first = node.args[0] if node.args else None
    if isinstance(first, ast.Constant):
        return first.value == "Donation"
    if isinstance(first, ast.Dict):
        return any(
            isinstance(k, ast.Constant)
            and k.value == "doctype"
            and isinstance(v, ast.Constant)
            and v.value == "Donation"
            for k, v in zip(first.keys, first.values)
        )
    return any(k.arg == "doctype" and getattr(k.value, "value", None) == "Donation" for k in node.keywords)


def _donationish_1003(name):
    """donation, donation2, test_donation, donation_doc; not donor_donation_x or donation_agreement."""
    return bool(re.fullmatch(r"(?:\w+_)?donation(?:_?(?:doc|\d+))?", name.lower()))


def _saves_donation_1003(body_nodes):
    aliases = set()
    for stmt in body_nodes:
        for n in ast.walk(stmt):
            if isinstance(n, ast.Assign) and _is_donation_ctor_1003(n.value):
                aliases |= {t.id for t in n.targets if isinstance(t, ast.Name)}
    for stmt in body_nodes:
        for n in ast.walk(stmt):
            if not isinstance(n, ast.Call):
                continue
            f = n.func
            if isinstance(f, ast.Attribute) and f.attr in ("insert", "save"):
                r = f.value
                if _is_donation_ctor_1003(r):
                    return True
                if isinstance(r, ast.Name) and (r.id in aliases or _donationish_1003(r.id)):
                    return True
                if isinstance(r, ast.Attribute) and _donationish_1003(r.attr):
                    return True
            if _DONATION_HELPER_1003.match(_call_name_1003(f)):
                return True
    return False


def find_donation_sendmail_patches_1003(source):
    """Line numbers of sendmail patches (with, function or class decorator) around a Donation save.

    A patch whose scope saves no Donation is not reported, which is how the Active Periodic
    Donation Agreement insert (a real in-process frappe.sendmail via EmailService) stays allowed.
    """
    hits = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            patched = any(_is_sendmail_patch_1003(i.context_expr) for i in node.items)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            patched = any(_is_sendmail_patch_1003(d) for d in node.decorator_list)
        else:
            continue
        if patched and _saves_donation_1003(node.body):
            hits.append(node.lineno)
    return hits


_NEW_SHAPES_1003 = (
    "def t():\n    with patch.object(frappe, 'sendmail'):\n        donation.insert()\n",
    "def t():\n    with patch(target='frappe.sendmail'):\n        donation.insert()\n",
    "@patch('frappe.sendmail')\nclass T:\n    def t(self):\n        donation.insert()\n",
    "def t(self):\n    with patch('frappe.sendmail'):\n        self.donation.insert()\n",
    "def t():\n    with patch('frappe.sendmail'):\n        frappe.get_doc({'doctype': 'Donation'}).insert()\n",
    "def t():\n    with patch('frappe.sendmail'):\n        d = frappe.new_doc('Donation')\n        d.insert()\n",
    "def t(self):\n    with patch('frappe.sendmail'):\n        self._create_periodic_agreement_donation()\n",
)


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
        for shape in _NEW_SHAPES_1003:
            with self.subTest(shape=shape):
                self.assertEqual(len(find_donation_sendmail_patches_1003(shape)), 1, shape)
        spared = (
            "def a():\n    with patch('frappe.sendmail'):\n        agreement.insert()\n"
            "def b():\n    with patch('frappe.enqueue'):\n        donation.insert()\n"
            "def c():\n    donation.insert()\n"
            "def d():\n    with patch('frappe.sendmail'):\n        donor_donation_x.save()\n"
            "def e():\n    with patch('frappe.sendmail'):\n        frappe.get_doc({'doctype': 'Donor'}).insert()\n"
            "def f():\n    with patch.object(frappe, 'enqueue'):\n        donation.insert()\n"
        )
        self.assertEqual(find_donation_sendmail_patches_1003(spared), [])
