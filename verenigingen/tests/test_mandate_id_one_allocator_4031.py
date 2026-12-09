"""#4031: every new `SEPA Mandate.mandate_id` comes from ONE locked allocator.

Maintainer ruling (2026-12-08): the admin-configurable `sepa_mandate_naming_pattern` is the
only source of new ids; the #624 `M-<member_id>-<YYYYMMDD>-<seq>` generator and the
`member_utils` `M-<member_id>-<timestamp>` ids are retired for new mandates. The allocator is
`sepa_mandate_identity_service.generate_mandate_id`.

Three kinds of test, none of them a stub of the thing under test:

* a second DB connection (a real thread with its own session) proves the allocation is
  serialised: two allocations cannot read the same counter;
* each writer's real flow is driven and its id is read back from the saved row;
* an AST guard fails on ANY production writer of `mandate_id` that does not take its value
  from the allocator, under whatever name it is spelled.
"""

import ast
import functools
import os
import re
import threading
import unittest

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.services.sepa_mandate_identity_service import (
    sepa_mandate_identity_service,
)

PATTERN = "MANDATE-.YY.-.MM.-.####"
ID_SHAPE = re.compile(r"^MANDATE-\d{2}-\d{2}-\d{4,}$")
ALLOCATOR = "generate_mandate_id"

# Writers that store an id minted ELSEWHERE rather than minting one. Keyed by (file, value
# source). Adding to this is a decision, not a convenience: say why in the comment.
EXTERNAL_ID_WRITERS = {
    # Procurios import: the id is the legacy system's own mandate reference, printed on the
    # member's existing signed mandate. It is imported, never invented.
    ("verenigingen_payments/doctype/procurios_mandate_import/procurios_mandate_import.py", "row.mandate_id"),
    # Not a SEPA Mandate: ING Checkout Mandate is its own DocType whose mandate_id is the id ING
    # returned, and MollieError carries the failing call's mandate id as an attribute.
    ("verenigingen_payments/doctype/ing_checkout_mandate/ing_checkout_mandate.py", "mandate_id"),
    ("verenigingen_payments/mollie/exceptions/__init__.py", "mandate_id"),
}


def _mandate_guard_app_root_4031():
    import verenigingen

    return os.path.dirname(os.path.abspath(verenigingen.__file__))


@functools.lru_cache(maxsize=1)
def _production_files_cached():
    return tuple(_production_files_uncached())


def _production_files():
    return _production_files_cached()


def _production_files_uncached():
    root = _mandate_guard_app_root_4031()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in ("tests", "node_modules", "__pycache__", "patches")]
        for fname in filenames:
            if fname.endswith(".py") and not fname.startswith("test_"):
                yield os.path.join(dirpath, fname)


def _is_sepa_mandate_dict(node):
    for key, value in zip(node.keys, node.values):
        if (
            isinstance(key, ast.Constant)
            and key.value == "doctype"
            and isinstance(value, ast.Constant)
            and value.value == "SEPA Mandate"
        ):
            return True
    return False


def _writes_of_mandate_id(tree):
    """(lineno, value_node, enclosing_function) for every write of a mandate_id.

    Covers `x.mandate_id = v`, a `"mandate_id": v` key in a SEPA Mandate dict, and
    `set_value`/`db_set` with a literal "mandate_id". Walks with the enclosing function so
    the value can be traced; the NAME of any function is irrelevant.
    """
    found = []

    def visit(node, func):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr == "mandate_id":
                    found.append((node.lineno, node.value, func))
        elif isinstance(node, ast.Dict) and _is_sepa_mandate_dict(node):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "mandate_id":
                    found.append((key.lineno, value, func))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("set_value", "db_set"):
                args = node.args
                for i, arg in enumerate(args):
                    if isinstance(arg, ast.Constant) and arg.value == "mandate_id" and len(args) > i + 1:
                        found.append((node.lineno, args[i + 1], func))
        for child in ast.iter_child_nodes(node):
            visit(child, func)

    visit(tree, None)
    return found


def _is_allocator_call(node):
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    return (isinstance(fn, ast.Attribute) and fn.attr == ALLOCATOR) or (
        isinstance(fn, ast.Name) and fn.id == ALLOCATOR
    )


def _name_comes_only_from_allocator(name, func):
    """Every assignment to `name` in `func` is an allocator call (a parameter of the same name
    is a caller-supplied id, which the writer passes through, not mints)."""
    if func is None:
        return False
    assignments = [
        n
        for n in ast.walk(func)
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)
    ]
    return bool(assignments) and all(_is_allocator_call(a.value) for a in assignments)


def unallocated_writers(source, relpath):
    """Writers in `source` whose value is neither the allocator nor a listed external id."""
    bad = []
    for lineno, value, func in _writes_of_mandate_id(ast.parse(source)):
        text = ast.unparse(value)
        if _is_allocator_call(value):
            continue
        if isinstance(value, ast.Constant) and value.value is None:
            continue  # clearing an in-memory copy mints nothing
        if isinstance(value, ast.Name) and _name_comes_only_from_allocator(value.id, func):
            continue
        if (relpath, text) in EXTERNAL_ID_WRITERS:
            continue
        bad.append((relpath, lineno, text))
    return bad


def _scan_app():
    root = _mandate_guard_app_root_4031()
    bad, seen = [], 0
    for path in _production_files():
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        if "mandate_id" not in source:
            continue
        rel = os.path.relpath(path, root)
        seen += len(_writes_of_mandate_id(ast.parse(source)))
        bad.extend(unallocated_writers(source, rel))
    return bad, seen


class TestEveryWriterGoesThroughTheAllocator(unittest.TestCase):
    def test_no_production_writer_mints_its_own_mandate_id(self):
        bad, seen = _scan_app()
        self.assertGreaterEqual(seen, 6, "the scan found too few writers to be reading real code")
        self.assertEqual(bad, [], "mandate_id written without going through the allocator")

    def test_the_guard_flags_a_renamed_copy_and_every_spelling(self):
        """Control: rows the guard must find. A name-keyed guard passes all of these."""
        spellings = {
            "attr_fstring": 'def make_ref(m):\n    m.mandate_id = f"M-{m.member_id}-1"\n',
            "dict_key": 'def f(m):\n    frappe.get_doc({"doctype": "SEPA Mandate", "mandate_id": "X-" + m})\n',
            "set_value": 'def f(n):\n    frappe.db.set_value("SEPA Mandate", n, "mandate_id", "Q-1")\n',
            "name_from_fstring": 'def f(m):\n    ref = f"M-{m}"\n    m.mandate_id = ref\n',
            "name_mixed": (
                "def f(m, s):\n    ref = s.generate_mandate_id()\n    ref = ref + 'x'\n    m.mandate_id = ref\n"
            ),
        }
        for label, source in spellings.items():
            with self.subTest(label):
                self.assertTrue(unallocated_writers(source, "x.py"), f"{label} not flagged")

    def test_the_guard_accepts_the_allocator_and_a_passthrough(self):
        ok = {
            "direct": "def f(m, s):\n    m.mandate_id = s.generate_mandate_id()\n",
            "via_name": "def f(m, s):\n    ref = s.generate_mandate_id()\n    m.mandate_id = ref\n",
        }
        for label, source in ok.items():
            with self.subTest(label):
                self.assertEqual(unallocated_writers(source, "x.py"), [])

    def test_the_retired_generators_are_gone(self):
        names = set()
        for path in _production_files():
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name in (
                    "generate_mandate_reference",
                    "_generate_mandate_reference",
                    "_generate_sepa_mandate_id",
                ):
                    names.add((os.path.relpath(path, _mandate_guard_app_root_4031()), node.name))
        self.assertEqual(names, set())


def _allocate_on_a_second_connection(site, out):
    """Runs in its own thread: a separate frappe.local, hence a separate DB session, run at
    READ COMMITTED (see below)."""
    try:
        frappe.init(site=site)
        frappe.connect()
        frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 2")
        # READ COMMITTED: no gap locks, and a plain read sees the latest commit, so only a
        # real locking read in the allocator can make this connection wait.
        frappe.db.sql("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
        frappe.db.rollback()
        out["id"] = sepa_mandate_identity_service.generate_mandate_id()
    except Exception as exc:  # reported to the asserting thread
        out["error"] = exc
    finally:
        frappe.db.rollback()
        frappe.destroy()


class TestAllocationIsSerialised(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        _use_default_pattern()
        self.site = frappe.local.site

    def _second_connection(self):
        out = {}
        worker = threading.Thread(target=_allocate_on_a_second_connection, args=(self.site, out))
        worker.start()
        worker.join(30)
        self.assertFalse(worker.is_alive(), "the second connection hung past its own lock timeout")
        return out

    def test_control_a_second_connection_allocates_when_nobody_holds_the_counter(self):
        out = self._second_connection()
        self.assertNotIn("error", out, out.get("error"))
        self.assertRegex(out["id"], ID_SHAPE)

    def test_two_connections_never_read_the_same_counter(self):
        """This transaction allocates and has not committed; a concurrent allocation must not
        get the same id. Without the lock the second connection reads the same counter and
        returns the identical id (measured on develop); with it, it waits on the first
        transaction and, here, times out (the first never commits)."""
        first = sepa_mandate_identity_service.generate_mandate_id()
        out = self._second_connection()
        if "error" in out:
            self.assertIsInstance(
                out["error"],
                (frappe.QueryTimeoutError, frappe.ValidationError, Exception),
            )
            self.assertIn("lock wait timeout", str(out["error"]).lower())
        else:
            self.assertNotEqual(out["id"], first, "two concurrent allocations returned the same id")


def _use_default_pattern():
    frappe.db.set_value(
        "Verenigingen Payments Settings", None, "sepa_mandate_naming_pattern", PATTERN, update_modified=False
    )
    frappe.clear_cache(doctype="Verenigingen Payments Settings")
    sepa_mandate_identity_service.clear_settings_cache()


class TestEveryWriterFlowGetsAPatternId(VereningingenTestCase):
    """Each writer's real flow; the id is read back from the saved row."""

    def setUp(self):
        super().setUp()
        _use_default_pattern()
        self.member = self.create_test_member(
            first_name="Alloc",
            last_name="Four031",
            email=f"alloc.4031.{frappe.generate_hash(length=8)}@example.com",
        )

    def _ids_of(self, member):
        return [
            r.mandate_id
            for r in frappe.get_all(
                "SEPA Mandate", filters={"member": member}, fields=["mandate_id"], order_by="creation"
            )
        ]

    def test_manager_create_mandate(self):
        from verenigingen.services.payment.sepa_mandate_manager import SEPAMandateManager

        result = SEPAMandateManager().create_mandate(self.member.name, self._get_test_iban())
        self.assertTrue(result.valid, result.message)
        self.track_doc("SEPA Mandate", result.data["mandate_name"])
        self.assertRegex(result.data["mandate_id"], ID_SHAPE)
        self.assertEqual(
            frappe.db.get_value("SEPA Mandate", result.data["mandate_name"], "mandate_id"),
            result.data["mandate_id"],
        )

    def test_create_sepa_mandate_from_bank_details_twice_in_a_row(self):
        from verenigingen.verenigingen.doctype.member.member_utils import (
            create_sepa_mandate_from_bank_details,
        )

        for _i in range(2):
            create_sepa_mandate_from_bank_details(
                self.member.name, self._get_test_iban(), account_holder_name="Alloc Four031"
            )
        ids = self._ids_of(self.member.name)
        self.assertEqual(len(ids), 2, ids)
        for mandate_id in ids:
            self.assertRegex(mandate_id, ID_SHAPE)
        self.assertEqual(len(set(ids)), 2, "two calls in the same second minted the same id")

    def test_create_and_link_mandate(self):
        from verenigingen.verenigingen.doctype.member.member_utils import create_and_link_mandate

        create_and_link_mandate(self.member.name, self._get_test_iban(), account_holder_name="Alloc Four031")
        (mandate_id,) = self._ids_of(self.member.name)
        self.assertRegex(mandate_id, ID_SHAPE)

    def test_create_missing_sepa_mandates_sweep(self):
        from verenigingen.verenigingen_payments.api.sepa_mandate_management import (
            create_missing_sepa_mandates,
        )

        frappe.db.set_value(
            "Member",
            self.member.name,
            {
                "payment_method": "SEPA Direct Debit",
                "iban": self._get_test_iban(),
                "bank_account_name": "Alloc Four031",
                # With a BIC on file the sweep skips its BIC derivation, which crashes on
                # every member without one (it reads `.get` off a str); see the PR body.
                "bic": "ABNANL2A",
            },
        )
        outcome = create_missing_sepa_mandates(dry_run=False, member_name=self.member.name)
        self.assertEqual(outcome["results"]["errors"], [], outcome)
        (mandate_id,) = self._ids_of(self.member.name)
        self.assertRegex(mandate_id, ID_SHAPE)

    def test_controller_with_no_id(self):
        doc = frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "member": self.member.name,
                "iban": self._get_test_iban(),
                "account_holder_name": "Alloc Four031",
                "sign_date": frappe.utils.today(),
                "status": "Draft",
                "scheme": "SEPA",
                "mandate_type": "RCUR",
                "used_for_memberships": 1,
            }
        ).insert()
        self.track_doc("SEPA Mandate", doc.name)
        self.assertRegex(doc.mandate_id, ID_SHAPE)

    def test_allocation_is_max_plus_one_not_a_row_count(self):
        """Control on real rows: delete the first of three and the next id is still max+1."""
        ids = []
        for _i in range(3):
            doc = frappe.get_doc(
                {
                    "doctype": "SEPA Mandate",
                    "member": self.member.name,
                    "iban": self._get_test_iban(),
                    "account_holder_name": "Alloc Four031",
                    "sign_date": frappe.utils.today(),
                    "status": "Draft",
                    "scheme": "SEPA",
                    "mandate_type": "RCUR",
                    "used_for_memberships": 0,
                    "used_for_donations": 1,
                }
            ).insert()
            self.track_doc("SEPA Mandate", doc.name)
            ids.append(doc.mandate_id)
        counters = [int(i.rsplit("-", 1)[1]) for i in ids]
        self.assertEqual(counters, list(range(counters[0], counters[0] + 3)))
        frappe.delete_doc("SEPA Mandate", ids[0], force=True)
        self.assertEqual(
            int(sepa_mandate_identity_service.generate_mandate_id().rsplit("-", 1)[1]), counters[-1] + 1
        )

    def test_numeric_not_string_order_past_the_counter_width(self):
        """`9999` sorts above `10000` as a string; the next id after 10000 must be 10001."""
        base = f"WIDE{frappe.generate_hash(length=6)}"
        for counter in (9999, 10000):
            doc = frappe.get_doc(
                {
                    "doctype": "SEPA Mandate",
                    "member": self.member.name,
                    "mandate_id": f"{base}-{counter}",
                    "iban": self._get_test_iban(),
                    "account_holder_name": "Alloc Four031",
                    "sign_date": frappe.utils.today(),
                    "status": "Draft",
                    "scheme": "SEPA",
                    "mandate_type": "RCUR",
                    "used_for_memberships": 0,
                    "used_for_donations": 1,
                }
            ).insert()
            self.track_doc("SEPA Mandate", doc.name)
        self.assertEqual(
            sepa_mandate_identity_service._generate_mandate_id_with_counter(f"{base}-####", 1),
            f"{base}-10001",
        )

    def test_a_percent_in_the_admin_pattern_is_not_a_wildcard(self):
        """#1153: `%` and `_` in the pattern are literals. A real row that a wildcard reading
        would match must not move the counter."""
        base = f"P{frappe.generate_hash(length=5)}"
        doc = frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "member": self.member.name,
                "mandate_id": f"{base}Zx-0007",
                "iban": self._get_test_iban(),
                "account_holder_name": "Alloc Four031",
                "sign_date": frappe.utils.today(),
                "status": "Draft",
                "scheme": "SEPA",
                "mandate_type": "RCUR",
                "used_for_memberships": 0,
                "used_for_donations": 1,
            }
        ).insert()
        self.track_doc("SEPA Mandate", doc.name)
        self.assertEqual(
            sepa_mandate_identity_service._generate_mandate_id_with_counter(f"{base}_x-####", 1),
            f"{base}_x-0001",
        )
