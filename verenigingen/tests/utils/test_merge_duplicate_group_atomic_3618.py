"""#3618: merge_duplicate_group is all-or-nothing and only accepts the doctypes it is designed for.

The merge deletes duplicates and (generic path) repoints Link fields with raw UPDATEs. A failure part
way used to leave the earlier duplicates deleted/repointed while `success` stayed True.

Run as the session default user (Administrator).

Real failure used for atomicity: the SECOND duplicate name does not exist, so `frappe.get_doc` raises
DoesNotExistError after the FIRST duplicate was already deleted (no fault injection). Fault injection,
declared where used: `frappe.delete_doc` patched to raise a lock error / a generic error on its
second call, i.e. after the first duplicate was really deleted.

Refusal is exercised as a Verenigingen Treasurer (CRITICAL gate passes), who has no blanket doctype
access.
"""

from unittest.mock import patch

import frappe
import pymysql

from verenigingen.setup.role_profile_setup import assign_role_profile_to_user
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.migration.migration_duplicate_detection import merge_duplicate_group

REAL_DELETE_DOC = frappe.delete_doc


class TestMergeDuplicateGroupAtomic3618(VereningingenTestCase):
    def _merge3618_customer(self, label):
        doc = frappe.get_doc(
            {
                "doctype": "Customer",
                "customer_name": f"Merge3618 {label} {frappe.generate_hash(length=6)}",
                "customer_type": "Individual",
            }
        ).insert()
        self.track_doc("Customer", doc.name)
        return doc

    def _merge3618_trio(self):
        """A primary and two duplicates. No emails: copying one makes primary.save() fail on the
        Customer Primary Contact check (a separate, pre-existing defect), which would mask these tests."""
        primary = self._merge3618_customer("primary")
        dup1 = self._merge3618_customer("dup1")
        dup2 = self._merge3618_customer("dup2")
        return primary.name, dup1.name, dup2.name

    def _merge3618_treasurer(self):
        email = f"treasurer.3618.{frappe.generate_hash(length=6)}@test.invalid"
        self.create_test_user(email, roles=[])
        assign_role_profile_to_user(email, "Verenigingen Treasurer")
        return email

    def _merge3618_fail_on_second_delete(self, exc):
        calls = []

        def delete_doc(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise exc
            return REAL_DELETE_DOC(*args, **kwargs)

        return patch("frappe.delete_doc", side_effect=delete_doc)

    def _merge3618_db_fault_on_delete_of(self, victim):
        """Fault injected at the DB layer (Database.sql), below delete_doc and below merge_duplicates'
        own handling: the real DELETE FROM tabCustomer for `victim` raises a driver error. Everything
        before it, including the first duplicate's real delete, runs for real."""
        db_class = frappe.db._get_current_object().__class__
        real_sql = db_class.sql

        def sql(db, query, *args, **kwargs):
            text = str(query)
            bound = str(args[0] if args else kwargs.get("values"))  # values are bound parameters
            if text.lstrip().startswith("DELETE FROM `tabCustomer` WHERE") and victim in bound:
                raise pymysql.err.InternalError(1105, "injected fault 3618")
            return real_sql(db, query, *args, **kwargs)

        return patch.object(db_class, "sql", new=sql)

    # --- atomicity -----------------------------------------------------------------------
    def test_a_missing_second_duplicate_rolls_back_the_first(self):
        primary, dup1, _dup2 = self._merge3618_trio()

        result = merge_duplicate_group("Customer", primary, [dup1, "No-Such-Customer-3618"])

        self.assertFalse(result["success"])
        self.assertEqual(result["merged_count"], 0)
        self.assertTrue(result["errors"])
        self.assertTrue(frappe.db.exists("Customer", dup1), "first duplicate was deleted and stayed deleted")

    def test_an_error_after_the_first_delete_rolls_back_and_reports_failure(self):
        primary, dup1, dup2 = self._merge3618_trio()

        with self._merge3618_fail_on_second_delete(frappe.ValidationError("boom")):
            result = merge_duplicate_group("Customer", primary, [dup1, dup2])

        self.assertFalse(result["success"])
        self.assertEqual(result["merged_count"], 0)
        self.assertEqual(result["merge_log"], [])
        self.assertTrue(frappe.db.exists("Customer", dup1))
        self.assertTrue(frappe.db.exists("Customer", dup2))

    def test_a_db_fault_on_the_second_delete_leaves_no_partial_merge_persisted(self):
        """Real flow, fault at the DB layer: the first duplicate really is deleted (DELETE executed),
        the second DELETE fails. After the call the first duplicate must exist again (read with raw SQL,
        not through the doc cache)."""
        self.expectErrorLog("Duplicate merge failed")
        primary, dup1, dup2 = self._merge3618_trio()

        with self._merge3618_db_fault_on_delete_of(dup2):
            result = merge_duplicate_group("Customer", primary, [dup1, dup2])

        self.assertFalse(result["success"])
        self.assertEqual(result["merged_count"], 0)
        fresh = frappe.db.sql(
            "select name from `tabCustomer` where name in (%s, %s)", (dup1, dup2), pluck="name"
        )
        self.assertCountEqual(fresh, [dup1, dup2])

    def test_lock_errors_are_not_swallowed(self):
        for exc in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            with self.subTest(exc=exc.__name__):
                primary, dup1, dup2 = self._merge3618_trio()
                with self._merge3618_fail_on_second_delete(exc()):
                    with self.assertRaises(exc):
                        merge_duplicate_group("Customer", primary, [dup1, dup2])

    def test_control_a_clean_merge_still_succeeds(self):
        primary, dup1, dup2 = self._merge3618_trio()

        result = merge_duplicate_group("Customer", primary, [dup1, dup2])

        self.assertTrue(result["success"], result)
        self.assertEqual(result["merged_count"], 2)
        self.assertFalse(frappe.db.exists("Customer", dup1))
        self.assertFalse(frappe.db.exists("Customer", dup2))

    # --- doctype refusal -----------------------------------------------------------------
    def _merge3618_refusal(self, user, doctype, primary, duplicates):
        """Everything an existence oracle could differ on, for one refused call."""
        frappe.set_user(user)
        log_before = frappe.db.count("Error Log")
        log_len = len(frappe.local.message_log)
        with self.assertRaises(frappe.PermissionError) as ctx:
            merge_duplicate_group(doctype, primary, duplicates)
        # __frappe_exc_id is a per-exception random token, not content
        messages = [
            {k: v for k, v in (m if isinstance(m, dict) else {"message": m}).items() if k != "__frappe_exc_id"}
            for m in frappe.local.message_log[log_len:]
        ]
        shape = (type(ctx.exception), str(ctx.exception), messages)
        del frappe.local.message_log[log_len:]
        return shape, frappe.db.count("Error Log") - log_before

    def test_treasurer_cannot_merge_a_doctype_outside_the_designed_set(self):
        user = self._merge3618_treasurer()
        item = frappe.get_all("Item", pluck="name", limit=2)
        self.assertEqual(len(item), 2, "fixture: need two real Items to be a real forbidden target")
        warehouse_like = self._merge3618_customer("ctrl-target").name  # real row, wrong doctype name below

        existing_forbidden = self._merge3618_refusal(user, "Item", item[0], [item[1]])
        unknown = self._merge3618_refusal(user, "No Such Doctype 3618", warehouse_like, ["x"])

        self.assertEqual(existing_forbidden, unknown)
        for name in item:
            self.assertTrue(frappe.db.exists("Item", name), "a refused merge must not touch the rows")

    def test_ledger_doctypes_are_refused_identically_to_an_unknown_doctype(self):
        """Maintainer ruling 2026-12-03: Payment Entry, Journal Entry and Account are not mergeable.
        Real rows of each exist where the site has them, so the refusal cannot hinge on existence."""
        user = self._merge3618_treasurer()
        control = self._merge3618_customer("ctrl-ledger").name
        unknown = self._merge3618_refusal(user, "No Such Doctype 3618", control, ["x"])
        for doctype in ("Payment Entry", "Journal Entry", "Account"):
            with self.subTest(doctype=doctype):
                names = frappe.get_all(doctype, pluck="name", limit=2)
                primary, duplicates = (names[0], names[1:]) if names else (control, ["x"])
                self.assertEqual(self._merge3618_refusal(user, doctype, primary, duplicates), unknown)
                for name in names:
                    self.assertTrue(frappe.db.exists(doctype, name))

    def test_a_failure_returns_a_generic_error_and_logs_the_detail(self):
        """The caller must not receive raw str(e); the detail goes to the Error Log."""
        self.expectErrorLog("Duplicate merge failed")
        primary, dup1, _dup2 = self._merge3618_trio()
        marker = f"secret-detail-{frappe.generate_hash(length=8)}"

        with self._merge3618_fail_on_second_delete(frappe.ValidationError(marker)):
            result = merge_duplicate_group("Customer", primary, [dup1, _dup2])

        self.assertFalse(result["success"])
        self.assertTrue(result["errors"])
        self.assertNotIn(marker, str(result))
        logged = frappe.get_all(
            "Error Log", filters={"method": "Duplicate merge failed"}, fields=["error"], limit=20
        )
        self.assertTrue(any(marker in (row.error or "") for row in logged), "detail was not logged")

    def test_a_designed_doctype_is_not_refused_by_the_allowlist(self):
        """Control: the same Treasurer on Customer gets a result dict, not the allowlist refusal.
        (Whether the Treasurer may delete a Customer is delete_doc's permission check, not this gate;
        the outcome is rolled back either way.)"""
        user = self._merge3618_treasurer()
        primary, dup1, _dup2 = self._merge3618_trio()
        frappe.set_user(user)

        result = merge_duplicate_group("Customer", primary, [dup1])

        self.assertIn("success", result)
        self.assertTrue(frappe.db.exists("Customer", dup1) or result["success"])
