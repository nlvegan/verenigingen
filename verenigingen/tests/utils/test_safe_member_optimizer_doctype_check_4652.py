"""#4652: a Member save read the whole ``tabDocType`` name list 11 times.

``SafeMemberOptimizer._is_valid_doctype`` fetched every DocType name to test one for membership.
It is also the allow-list for names that go into queries, so its verdicts are pinned here against
the old whole-list test (``_verdict_by_whole_list``). MariaDB compares names case-insensitively and
ignores trailing spaces; the old Python ``in`` did neither, which is what a plain lookup gets wrong.
"""

import re
from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.safe_member_optimizer import safe_member_optimizer

PROBE_DOCTYPE = "Zz Probe Doctype 4652"

# input -> expected verdict; "Member" is this app's own DocType
VERDICTS = [
    ("Member", True),
    ("DocType", True),
    ("Member SEPA Mandate Link", True),  # child table
    ("System Settings", True),  # single
    ("member", False),
    ("MEMBER", False),
    ("doctype", False),
    ("Member ", False),
    (" Member", False),
    ("Member  SEPA Mandate Link", False),
    ("Member\n", False),
    ("Member\t", False),
    ("Mémber", False),
    ("tabMember", False),
    ("No Such DocType 4652", False),
    ("", False),
    (" ", False),
    ("A" * 50, False),
    ("A" * 51, False),
    ("Member' OR '1'='1", False),
    ("Member`; DROP TABLE tabMember; --", False),
    ("Member OR 1", False),
    ("%", False),
    ("Memb%", False),
    ("Membe_", False),
    (None, False),
    (0, False),
    (1, False),
    (True, False),
    (b"Member", False),
    (["Member"], False),
    (("like", "%"), False),
    ({"name": "Member"}, False),
]


def _verdict_by_whole_list(value, names):
    """The check as it was before #4652, with the list read once by the caller."""
    if not value or not isinstance(value, str) or len(value) > 50:
        return False
    return bool(re.match(r"^[a-zA-Z0-9_ ]+$", value)) and value in names


def _whole_doctype_list_reads(fn):
    """Run ``fn``; return the SELECTs on tabDocType that have no WHERE clause."""
    seen = []
    real_sql = frappe.db.__class__.sql

    def _sql(db, *args, **kwargs):
        out = real_sql(db, *args, **kwargs)
        seen.append(str(db.last_query))
        return out

    with patch.object(frappe.db.__class__, "sql", _sql):
        fn()
    return [q for q in seen if re.search(r"\bfrom\s+`tabDocType`(?!.*\bwhere\b)", q, re.I | re.S)]


class TestDoctypeCheckReads4652(EnhancedTestCase):
    def test_member_saves_never_read_the_whole_doctype_list(self):
        # Control: the counter sees the read it is looking for.
        self.assertEqual(len(_whole_doctype_list_reads(lambda: frappe.get_all("DocType", pluck="name"))), 1)

        names = [self.create_test_member(first_name=f"Dt4652{i}").name for i in range(3)]
        for count in (1, 3):
            docs = [frappe.get_doc("Member", name) for name in names[:count]]
            reads = _whole_doctype_list_reads(lambda: [doc.save() for doc in docs])
            for doc in docs:
                self.assertTrue(getattr(doc, "_child_tables_optimized", False), "the optimizer did not run")
            self.assertEqual(len(reads), 0, f"{count} save(s) read the whole DocType list {len(reads)} times")


class TestDoctypeCheckVerdicts4652(EnhancedTestCase):
    def test_verdicts_equal_the_whole_list_check(self):
        names = frappe.get_all("DocType", pluck="name")
        for value, expected in VERDICTS:
            with self.subTest(value=value):
                self.assertIs(_verdict_by_whole_list(value, names), expected)
                self.assertIs(safe_member_optimizer._is_valid_doctype(value), expected)

    def test_every_doctype_on_the_site_keeps_its_verdict(self):
        rows = frappe.get_all("DocType", fields=["name", "is_virtual"])
        names = [row.name for row in rows]
        self.assertTrue(any(row.is_virtual for row in rows), "no virtual DocType to compare")
        for variant in (str, str.lower, lambda name: name + " "):
            values = [variant(name) for name in names]
            self.assertEqual(
                [v for v in values if safe_member_optimizer._is_valid_doctype(v)],
                [v for v in values if _verdict_by_whole_list(v, names)],
            )

    def test_verdict_follows_a_doctype_added_and_removed_in_the_same_request(self):
        self.assertFalse(safe_member_optimizer._is_valid_doctype(PROBE_DOCTYPE))
        # Stand-in: only the tabDocType row, without the table DDL (which would commit).
        frappe.get_doc(
            {"doctype": "DocType", "name": PROBE_DOCTYPE, "module": "Verenigingen", "custom": 1}
        ).db_insert()
        self.assertTrue(safe_member_optimizer._is_valid_doctype(PROBE_DOCTYPE))
        frappe.db.delete("DocType", {"name": PROBE_DOCTYPE})
        self.assertFalse(safe_member_optimizer._is_valid_doctype(PROBE_DOCTYPE))

    def test_a_failing_lookup_is_refused(self):
        with patch.object(frappe.db.__class__, "sql", side_effect=frappe.db.OperationalError(2006, "gone")):
            with patch.object(frappe, "log_error"):
                self.assertFalse(safe_member_optimizer._is_valid_doctype("Member"))
