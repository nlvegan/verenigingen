"""#3358: a 1213/1205 inside ``_delete_source_member_and_dependencies`` must abort the merge.

The method has three per-record ``except Exception`` handlers (dues schedules, memberships,
customer). Each logged a lock error and carried on to ``frappe.delete_doc("Member")``, so the
merge ran to its commit against a transaction MariaDB had already rolled back (1213) or against a
half-applied cascade (1205). ``execute_merge``'s wrapper re-raises NON_RESUMABLE_DB_ERRORS (#561)
but never saw the error. 1205 follows the wrapper and the issue title (both 1213 and 1205).

The fault is injected at the DRIVER (``frappe.db.execute_query`` raises a real OperationalError;
frappe's own dispatch converts 1213/1205 into QueryDeadlockError/QueryTimeoutError), below every
swallow layer, and only for the one table's DELETE issued while the service method is on the stack.
"""

import json
import traceback
from unittest.mock import patch

import frappe

import verenigingen.services.member_merge_service as member_merge_service_module
from verenigingen.tests.utils.base import VereningingenTestCase

MARKER = "injected for #3358"
FRAME = "_delete_source_member_and_dependencies"


def _fault_on_delete(table, errno, hits, once=False):
    """Fault the table's DELETE while the service method runs.

    `once=True` faults only the first one. A real 1213/1205 does not recur on the retry, and
    since #3201 the Member's own on_trash cleanup retries this same DELETE and lets a lock error
    escape: a fault that fires on every attempt would abort the merge there, with or without
    #3358's fix, and the test could not tell them apart.
    """
    real = frappe.db.execute_query
    # Matched as verb + quoted table name, not as one literal delete statement: the #2904 cleanup
    # scan reads such a literal as a table-wide cleanup delete, which this needle is not.
    table_ref = f"`tab{table}`"

    def is_target_delete(query):
        text = str(query).lstrip()
        return text[:6].upper() == "DELETE" and table_ref in text

    def execute_query(query, values=None):
        names = [f.name for f in traceback.extract_stack()]
        armed = not (once and hits)
        if armed and FRAME in names and "log_error" not in names and is_target_delete(query):
            hits.append(errno)
            raise frappe.db.OperationalError(errno, f"{MARKER} {errno}")
        return real(query, values)

    return patch.object(frappe.db, "execute_query", execute_query)


class TestMemberMergeLockErrors3358(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        suffix = frappe.generate_hash(length=6)
        self.source = self.create_test_member(
            first_name="Src", last_name="Lock", email=f"src.lock.{suffix}@test.invalid"
        )
        self.target = self.create_test_member(
            first_name="Tgt", last_name="Lock", email=f"tgt.lock.{suffix}@test.invalid"
        )
        self.membership_type = self.create_test_membership_type(
            membership_type_name=f"MergeLockType{suffix}"
        )
        self.membership = self.create_test_membership(
            member=self.source.name, membership_type=self.membership_type.name
        )
        schedule = frappe.new_doc("Membership Dues Schedule")
        schedule.schedule_name = f"MERGE-LOCK-{suffix}"
        schedule.member = self.source.name
        schedule.membership_type = self.membership_type.name
        schedule.status = "Active"
        schedule.billing_frequency = "Annual"
        schedule.currency = "EUR"
        schedule.is_template = 0
        schedule.dues_rate = 25
        schedule.flags.ignore_validate = True
        schedule.insert(ignore_permissions=True, ignore_mandatory=True)
        self.track_doc("Membership Dues Schedule", schedule.name)
        self.schedule = schedule
        customer = frappe.get_doc(
            {"doctype": "Customer", "customer_name": f"MergeLock {suffix}", "customer_type": "Individual"}
        ).insert(ignore_permissions=True)
        self.track_doc("Customer", customer.name)
        self.customer = customer
        frappe.db.set_value("Member", self.source.name, "customer", customer.name)
        self.target_contact = frappe.db.get_value("Member", self.target.name, "contact_number")

    def _merge(self):
        # contact_number from source: target.save() has already run when the cascade starts, so a
        # leaked partial merge would also show up on the target.
        frappe.db.set_value("Member", self.source.name, "contact_number", "+31612340000")
        return member_merge_service_module.execute_merge(
            self.source.name, self.target.name, json.dumps({"contact_number": "source"})
        )

    def _assert_nothing_committed(self, hits):
        """The wrapper re-raised: the Member delete and the final commit never ran."""
        self.assertTrue(hits, "the injected fault never fired inside the service method")
        self.assertTrue(frappe.db.exists("Member", self.source.name), "source Member was deleted")

    def _drive(self, table, errno):
        hits = []
        savepoint = f"test3358_{frappe.generate_hash(length=8)}"
        frappe.db.savepoint(savepoint)
        error = frappe.QueryDeadlockError if errno == 1213 else frappe.QueryTimeoutError
        with _fault_on_delete(table, errno, hits, once=True):
            with self.assertRaises(error):
                self._merge()
        self._assert_nothing_committed(hits)
        # What the request layer does with an uncaught exception. Rolling back to OUR savepoint
        # also proves no commit happened: a commit would have destroyed it (1305).
        frappe.db.rollback(save_point=savepoint)
        self.assertTrue(frappe.db.exists("Member", self.source.name))
        self.assertTrue(frappe.db.exists("Membership", self.membership.name))
        self.assertTrue(frappe.db.exists("Membership Dues Schedule", self.schedule.name))
        self.assertTrue(frappe.db.exists("Customer", self.customer.name))
        self.assertEqual(frappe.db.get_value("Member", self.target.name, "contact_number"), self.target_contact)

    # ---- one test per handler x error

    def test_1213_in_dues_schedule_delete_aborts_the_merge(self):
        self._drive("Membership Dues Schedule", 1213)

    def test_1205_in_dues_schedule_delete_aborts_the_merge(self):
        self._drive("Membership Dues Schedule", 1205)

    def test_1213_in_membership_delete_aborts_the_merge(self):
        self._drive("Membership", 1213)

    def test_1205_in_membership_delete_aborts_the_merge(self):
        self._drive("Membership", 1205)

    def test_1213_in_customer_delete_aborts_the_merge(self):
        self._drive("Customer", 1213)

    def test_1205_in_customer_delete_aborts_the_merge(self):
        self._drive("Customer", 1205)

    # ---- controls: ordinary errors are still logged and the merge carries on

    def _control(self, table):
        if table == "Membership Dues Schedule":
            # the Member's own on_trash cleanup also logs the failed schedule delete
            self.expectErrorLog(MARKER)
        hits = []
        with _fault_on_delete(table, 2013, hits):
            result = self._merge()
        self.assertTrue(hits, "the injected 2013 never fired")
        self.assertTrue(result["success"], result)
        self.assertFalse(frappe.db.exists("Member", self.source.name))
        # the faulted record survived (its delete failed), the merge still completed
        survivor = {
            "Membership Dues Schedule": self.schedule.name,
            "Membership": self.membership.name,
            "Customer": self.customer.name,
        }[table]
        self.assertTrue(frappe.db.exists(table, survivor))

    def test_control_ordinary_error_in_dues_schedule_delete_is_swallowed(self):
        self._control("Membership Dues Schedule")

    def test_control_ordinary_error_in_membership_delete_is_swallowed(self):
        self._control("Membership")

    def test_control_ordinary_error_in_customer_delete_is_swallowed(self):
        self._control("Customer")
