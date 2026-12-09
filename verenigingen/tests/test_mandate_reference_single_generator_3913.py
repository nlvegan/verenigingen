"""#3913 (slice: mandate-reference generators): one generator carries the rule.

`SEPAMandateManager.generate_mandate_reference` is the locked (`FOR UPDATE`),
max+1, per-day-capped, LIKE-escaped generator (#624). A second, whitelisted copy
in `member_utils` counted rows (`len+1`), took no lock and interpolated
`member_id` unescaped, so it suggested a reference that collides on the
`unique: 1` `mandate_id` once a row was deleted. It had no in-app caller.

These tests drive the real surfaces: the import path, the real whitelist
registry, and a real Member plus SEPA Mandate rows through the survivor.
"""

import ast
import os

import frappe

from verenigingen.services.payment.sepa_mandate_manager import SEPAMandateManager
from verenigingen.tests.utils.base import VereningingenTestCase

MEMBER_UTILS = "verenigingen.verenigingen.doctype.member.member_utils"


class TestMandateReferenceSingleGenerator(VereningingenTestCase):
    def test_member_utils_no_longer_exposes_a_second_generator(self):
        import importlib

        module = importlib.import_module(MEMBER_UTILS)
        self.assertFalse(
            hasattr(module, "generate_mandate_reference"),
            "member_utils must not carry its own mandate-reference generator",
        )
        self.assertNotIn(
            "generate_mandate_reference",
            {fn.__name__ for fn in frappe.whitelisted},
            "no whitelisted endpoint may mint a mandate reference outside the manager",
        )

    def test_exactly_one_definition_of_the_generator_in_the_app(self):
        import verenigingen

        root = os.path.dirname(os.path.abspath(verenigingen.__file__))
        found = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ("tests", "node_modules", "__pycache__")]
            for fname in filenames:
                if not fname.endswith(".py") or fname.startswith("test_"):
                    continue
                path = os.path.join(dirpath, fname)
                with open(path, encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
                for node in ast.walk(tree):
                    if isinstance(node, ast.FunctionDef) and node.name == "generate_mandate_reference":
                        found.append(os.path.relpath(path, root))
        self.assertEqual(found, ["services/payment/sepa_mandate_manager.py"])

    def test_survivor_allocates_max_plus_one_after_a_deleted_row(self):
        """Control on a real row: the survivor is what the deleted copy was not.

        The deleted copy's `len(rows)+1` returned -002 here; max+1 returns -003.
        """
        member = self.create_test_member(
            first_name="Single",
            last_name="Gen3913",
            email=f"single.gen3913.{frappe.generate_hash(length=8)}@example.com",
        )
        manager = SEPAMandateManager()
        member_id = "SG3913"
        first = manager.generate_mandate_reference(member.name, member_id=member_id)
        self._insert_mandate(member.name, first)
        second = manager.generate_mandate_reference(member.name, member_id=member_id)
        self._insert_mandate(member.name, second)
        frappe.delete_doc("SEPA Mandate", first, force=True, ignore_permissions=True)
        third = manager.generate_mandate_reference(member.name, member_id=member_id)
        self.assertTrue(first.endswith("-001"), first)
        self.assertTrue(second.endswith("-002"), second)
        self.assertTrue(third.endswith("-003"), third)

    def _insert_mandate(self, member_name, mandate_id):
        doc = frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "member": member_name,
                "mandate_id": mandate_id,
                "iban": "NL13TEST0123456789",
                "account_holder_name": "Single Gen3913",
                "sign_date": frappe.utils.today(),
                "bic": "ABNANL2A",
                "status": "Draft",
                "scheme": "SEPA",
                "mandate_type": "RCUR",
                "used_for_memberships": 1,
            }
        )
        doc.insert(ignore_permissions=True)
        self.track_doc("SEPA Mandate", doc.name)
        return doc
