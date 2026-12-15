# -*- coding: utf-8 -*-
"""
#4056 (item 4, follow-up): the other helpers that create a Membership Type.

``MembershipType.after_insert`` auto-creates a ``Membership Dues Schedule`` template. Once
anything commits (``generate_invoice()`` does) that template is past the rollback, so a
helper that tracks only the TYPE leaves one orphan template per use.

* ``VereningingenTestCase.ensure_test_membership_type`` (get-or-create by name; the type is
  tracked and deleted at teardown, so its template is per-test, not shared state).
* ``EnhancedTestCase.create_test_membership_type`` (checked: its captured-insert drain).

No fault is injected: a real inner test case runs setUp/test/tearDown.
"""

import unittest

import frappe
from frappe.utils import getdate, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.hand_driven_setup_flags import restore_local_flags_on_cleanup
from verenigingen.tests.support.verenigingen_settings import pin_setting
from verenigingen.tests.utils.base import VereningingenTestCase


def _templates_of_4056b(type_name):
    return frappe.get_all(
        "Membership Dues Schedule",
        filters={"is_template": 1, "membership_type": type_name},
        pluck="name",
    )


def _bill_once_4056b(case, member, membership_type, submit=True):
    """Create (and submit, unless the factory already did) a membership; generate_invoice() commits."""
    membership = case.create_test_membership(
        member=member.name, membership_type=membership_type.name, start_date=getdate(today())
    )
    if submit:
        membership.submit()
    pin_setting(case, "enable_sequential_coverage", 1)
    pin_setting(case, "auto_submit_membership_invoices", 0)
    name = frappe.db.get_value("Membership Dues Schedule", {"member": member.name, "is_template": 0}, "name")
    invoice = frappe.get_doc("Membership Dues Schedule", name).generate_invoice()
    if invoice:
        case.track_doc("Sales Invoice", invoice.name)


class TestEnsureMembershipTypeTearsDownItsTemplate4056b(VereningingenTestCase):
    def test_template_of_an_ensured_type_does_not_outlive_its_test(self):
        seen = {}
        type_name = f"Ensure4056b {frappe.generate_hash(length=6)}"
        self.assertFalse(frappe.db.exists("Membership Type", type_name), "precondition: type is new")

        class _Inner(VereningingenTestCase):
            def test_it(inner):
                member = inner.create_test_member(auto_create_customer=True)
                membership_type = inner.ensure_test_membership_type(type_name, minimum_amount=5.0)
                _bill_once_4056b(inner, member, membership_type)
                seen["templates"] = _templates_of_4056b(membership_type.name)

        result = unittest.TestResult()
        _Inner("test_it").run(result)
        self.assertEqual(result.errors + result.failures, [], "the inner test case must run clean")
        self.assertTrue(seen.get("templates"), "precondition: the type had an auto-created template")
        self.assertFalse(frappe.db.exists("Membership Type", type_name), "control: the type itself is gone")
        leaked = [n for n in seen["templates"] if frappe.db.exists("Membership Dues Schedule", n)]
        self.assertEqual(leaked, [], f"template(s) of {type_name} outlived the test that made them")

    def test_control_an_existing_type_is_returned_untouched(self):
        existing = self.create_test_membership_type(minimum_amount=5.0)
        before = _templates_of_4056b(existing.name)
        self.assertTrue(before, "precondition: the existing type has a template")
        got = self.ensure_test_membership_type(existing.name)
        self.assertEqual(got.name, existing.name)
        self.assertEqual(_templates_of_4056b(existing.name), before)


class TestEnhancedFactoryMembershipTypeTemplate4056b(unittest.TestCase):
    def test_template_of_an_enhanced_factory_type_does_not_outlive_its_test(self):
        # #3961: `_Inner(...).run()` below skips setUpClass, so EnhancedTestCase.setUp's flags are never restored.
        restore_local_flags_on_cleanup(self)
        seen = {}

        class _Inner(EnhancedTestCase):
            def test_it(inner):
                member = inner.create_test_member()
                membership_type = inner.create_test_membership_type(amount=5.0)
                # the enhanced create_test_membership returns an already-submitted Membership
                _bill_once_4056b(inner, member, membership_type, submit=False)
                seen["type"] = membership_type.name
                seen["templates"] = _templates_of_4056b(membership_type.name)

        result = unittest.TestResult()
        _Inner("test_it").run(result)
        self.assertEqual(result.errors + result.failures, [], "the inner test case must run clean")
        self.assertTrue(seen.get("templates"), "precondition: the type had an auto-created template")
        leaked = [n for n in seen["templates"] if frappe.db.exists("Membership Dues Schedule", n)]
        self.assertEqual(leaked, [], f"template(s) of {seen['type']} outlived the test that made them")
