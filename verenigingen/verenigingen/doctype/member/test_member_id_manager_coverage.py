"""
Additional real-DB coverage for ``member_id_manager.py``.

The base suite (``test_member_id_manager.py``) covers the counter core and the
validate hook. This file fills the ``generate_member_id`` hook (assigns / skips
counter-system / skips when set). The whitelisted Member Counter endpoints and
their tests were deleted in #4604.

No business logic is mocked.
"""


import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.member.member_id_manager import generate_member_id


class TestMemberIDManagerCoverage(EnhancedTestCase):
    # as_user() removed (#496): it shadowed EnhancedTestCase.as_user(user_email),
    # and was equivalent to it (restore-on-exit via a context manager). Deleted
    # rather than renamed since there was nothing local about it to preserve.

    # ------------------------------------------------------------ generate_member_id hook

    def test_generate_member_id_assigns_when_missing(self):
        doc = frappe.new_doc("Member")
        doc.full_name = "Hook Assign"
        self.assertFalse(doc.member_id)
        generate_member_id(doc)
        self.assertTrue(doc.member_id)
        self.assertTrue(str(doc.member_id).isdigit())

    def test_generate_member_id_skips_counter_system_doc(self):
        doc = frappe.new_doc("Member")
        doc.name = "MEMBER-COUNTER-SYSTEM"
        generate_member_id(doc)
        # The counter-system document must never be assigned an id.
        self.assertFalse(doc.member_id)

    def test_generate_member_id_noop_when_already_set(self):
        doc = frappe.new_doc("Member")
        doc.member_id = "999888"
        generate_member_id(doc)
        # Existing id is untouched.
        self.assertEqual(doc.member_id, "999888")
