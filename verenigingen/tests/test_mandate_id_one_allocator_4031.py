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
import hashlib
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


RAW_SQL_WRITE = re.compile(
    r"(INSERT\s+(IGNORE\s+)?INTO|UPDATE)\s+(`tabSEPA Mandate`|tabSEPA Mandate(?=\s+SET\b|\s*\())", re.I
)


def _dict_value(node, key):
    for k, v in zip(node.keys, node.values):
        if isinstance(k, ast.Constant) and k.value == key:
            return v
    return None


def _call_writes(node):
    """(lineno, value) writes of mandate_id made by one call, in every spelling a call can take:
    `x.update({...})`, `x.set("mandate_id", v)`, `setattr(x, "mandate_id", v)`,
    `set_value`/`db_set` with a literal field or a dict, and a keyword `mandate_id=` on a call
    that also names `doctype="SEPA Mandate"` (`frappe.get_doc(dict(...))`)."""
    writes = []
    name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
    args = node.args
    for i, arg in enumerate(args):
        if isinstance(arg, ast.Constant) and arg.value == "mandate_id" and len(args) > i + 1:
            if name in ("set_value", "db_set", "set", "setattr"):
                writes.append((node.lineno, args[i + 1]))
        if isinstance(arg, ast.Dict) and name in ("update", "set_value", "db_set", "set"):
            value = _dict_value(arg, "mandate_id")
            if value is not None:
                writes.append((node.lineno, value))
    keywords = {k.arg: k.value for k in node.keywords if k.arg}
    doctype = keywords.get("doctype")
    if "mandate_id" in keywords and isinstance(doctype, ast.Constant) and doctype.value == "SEPA Mandate":
        writes.append((node.lineno, keywords["mandate_id"]))
    return writes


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
        elif isinstance(node, ast.Call):
            found.extend((ln, v, func) for ln, v in _call_writes(node))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if RAW_SQL_WRITE.search(node.value) and "mandate_id" in node.value:
                found.append((node.lineno, ast.Constant("<raw SQL>"), func))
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
            "update_dict": 'def f(d):\n    d.update({"mandate_id": "X-1"})\n',
            "setattr": 'def f(d):\n    setattr(d, "mandate_id", "X-1")\n',
            "doc_set": 'def f(d):\n    d.set("mandate_id", "X-1")\n',
            "dict_kwargs": (
                'def f():\n    frappe.get_doc(dict(doctype="SEPA Mandate", mandate_id="X-1"))\n'
            ),
            "set_value_dict": (
                'def f(n):\n    frappe.db.set_value("SEPA Mandate", n, {"mandate_id": "X-1"})\n'
            ),
            "raw_insert": (
                'def f():\n    frappe.db.sql("INSERT INTO `tabSEPA Mandate` (name, mandate_id) VALUES (1, 2)")\n'
            ),
            "raw_update": (
                'def f():\n    frappe.db.sql("UPDATE `tabSEPA Mandate` SET mandate_id = 1 WHERE name = 2")\n'
            ),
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
            "raw_sql_other_table": (
                'def f():\n    frappe.db.sql("UPDATE `tabSEPA Mandate Usage` SET mandate_id = 1")\n'
            ),
            "raw_select": 'def f():\n    frappe.db.sql("SELECT mandate_id FROM `tabSEPA Mandate`")\n',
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


PROBE_ROW = (
    "INSERT INTO `tabSEPA Mandate` (name, mandate_id, creation, modified, owner, modified_by, docstatus, idx) "
    "VALUES (%s, %s, NOW(), NOW(), 'Administrator', 'Administrator', 0, 0)"
)


def _session(site, body, out, key):
    """Run `body()` on its own DB session (a thread has its own frappe.local) at REPEATABLE
    READ, the production default. `COMMIT` is raw SQL on purpose: these sessions must make
    their rows visible to each other, and `_remove_probe_rows` deletes them afterwards."""
    try:
        frappe.init(site=site)
        frappe.connect()
        frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 10")
        frappe.db.sql("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        frappe.db.sql("COMMIT")
        out[key] = body()
    except Exception as exc:  # reported to the asserting thread
        out[key + "_error"] = repr(exc)
    finally:
        try:
            frappe.db.sql("ROLLBACK")
        finally:
            frappe.destroy()


def _session_to_completion(site, body, key):
    """`_session` on a worker thread, joined: frappe.init/destroy must never run on the test's
    own thread, or the test's connection is torn down under it."""
    out = {}
    worker = threading.Thread(target=_session, args=(site, body, out, key))
    worker.start()
    worker.join(60)
    return out


def _family_key(prefix, suffix=""):
    """The tabSeries row the allocator locks for one id family."""
    return "sepa_mandate_id:" + hashlib.md5(f"{prefix}\0{suffix}".encode()).hexdigest()


def _remove_probe_rows(site, tag, series_keys):
    """Delete this test's own probe rows and its own series keys, nothing site-wide."""

    def body():
        frappe.db.sql("DELETE FROM `tabSEPA Mandate` WHERE name LIKE %s", (f"PROBE4031-%{tag}%",))
        for key in series_keys:
            frappe.db.sql("DELETE FROM `tabSeries` WHERE name = %s", (key,))
        frappe.db.sql("COMMIT")

    return _session_to_completion(site, body, "cleanup")


class TestAllocationIsSerialised(VereningingenTestCase):
    """Two real sessions, both at REPEATABLE READ, both allocate AND insert; the first holds its
    allocation (no insert yet) until the second has had time to read. The old plain/FOR UPDATE reads let both see an
    empty range, return the same id, and die at INSERT (1213 deadlock, or 1062 at READ
    COMMITTED)."""

    def setUp(self):
        super().setUp()
        self.site = frappe.local.site
        self.tag = frappe.generate_hash(length=6).upper()
        self.series_keys = []

    def tearDown(self):
        outcome = _remove_probe_rows(self.site, self.tag, self.series_keys)
        super().tearDown()
        self.assertNotIn("cleanup_error", outcome, outcome)

    def _race(self, prefix):
        """Race two allocations of the family `<prefix>####`."""
        pattern = f"{prefix}.####"
        self.series_keys.append(_family_key(prefix))
        out = {}
        allocated, go = threading.Event(), threading.Event()
        service = sepa_mandate_identity_service

        def allocate_and_insert(key):
            def body():
                mandate_id = service._generate_mandate_id_with_counter(pattern, 1)
                if key == "s1":
                    # Allocated, not yet inserted: the window every real writer has between the
                    # allocator and its INSERT, held open until S2 has had its chance to read.
                    allocated.set()
                    go.wait(20)
                frappe.db.sql(PROBE_ROW, (f"PROBE4031-{self.tag}-{mandate_id}", mandate_id))
                frappe.db.sql("COMMIT")
                return mandate_id

            return body

        first = threading.Thread(target=_session, args=(self.site, allocate_and_insert("s1"), out, "s1"))
        first.start()
        self.assertTrue(allocated.wait(20), out)
        second = threading.Thread(target=_session, args=(self.site, allocate_and_insert("s2"), out, "s2"))
        second.start()
        second.join(3)  # S1 holds its allocation: a serialised S2 is still waiting
        out["s2_returned_while_s1_open"] = not second.is_alive()
        go.set()
        first.join(30)
        second.join(30)
        return out

    def _assert_serialised(self, out):
        self.assertNotIn("s1_error", out, out)
        self.assertNotIn("s2_error", out, out)
        self.assertNotEqual(out["s1"], out["s2"], out)
        self.assertFalse(out["s2_returned_while_s1_open"], out)

    def test_empty_range_first_id_of_a_family(self):
        """The first id of a month: no row in the prefix at all."""
        self._assert_serialised(self._race(f"ZQ{self.tag}-"))

    def test_row_after_the_range(self):
        """A committed row sorts AFTER the prefix (the other lock shape the review measured)."""
        prefix = f"AAQ{self.tag}-"
        out = _session_to_completion(
            self.site,
            lambda: (frappe.db.sql(PROBE_ROW, (f"PROBE4031-{self.tag}-after", f"ZZZ-after-{self.tag}-0001")),
                     frappe.db.sql("COMMIT")),
            "seed",
        )
        self.assertNotIn("seed_error", out, out)
        self._assert_serialised(self._race(prefix))

    def test_existing_series_row_over_an_empty_range(self):
        """The common production path: the family's series row is already committed (every
        allocation after the first), so the allocator's `SELECT ... FOR UPDATE` on it, not the
        INSERT IGNORE, is what serialises. Without that lock S2 deadlocks S1 (1213)."""
        prefix = f"EX{self.tag}-"
        key = _family_key(prefix)
        self.series_keys.append(key)
        out = _session_to_completion(
            self.site,
            lambda: (
                frappe.db.sql("INSERT IGNORE INTO `tabSeries` (`name`, `current`) VALUES (%s, 0)", (key,)),
                frappe.db.sql("COMMIT"),
            ),
            "seed",
        )
        self.assertNotIn("seed_error", out, out)
        self._assert_serialised(self._race(prefix))

    def test_control_the_second_session_continues_the_first_ones_counter(self):
        """Control: serialised means 0002 after 0001, not a skipped or reset counter."""
        out = self._race(f"CT{self.tag}-")
        self.assertEqual(int(out["s2"].rsplit("-", 1)[1]), int(out["s1"].rsplit("-", 1)[1]) + 1, out)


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
