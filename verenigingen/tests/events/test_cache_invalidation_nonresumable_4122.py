"""#4122: the cache-invalidation doc_event hooks must not log-and-swallow a 1213/1205.

``utils/cache_invalidation.py`` registers ``on_document_submit`` / ``_cancel`` / ``_update``
on Sales Invoice and Payment Entry. Their handler chain reads ``Member`` (``_get_affected_members``)
inside several ``except Exception`` + log blocks, so a deadlock (the server has already rolled the
transaction back) or a lock-wait timeout never reached ``submit()``'s caller. A failure of the
cache operation itself (Redis) must keep degrading: cache invalidation must not block a submit.

FAULT INJECTION: ``frappe.get_all`` is wrapped to raise ONLY for ``Member`` when the immediate caller
is ``_get_affected_members`` (the hook's own read); every other caller, on the real submit path
included, gets the real function. For the Volunteer / SEPA Mandate reads the same is done at
``_invalidate_related_volunteer_caches`` / ``_invalidate_sepa_cache``. The transaction is NOT
actually killed (the fixtures would go with it); only the exception type is injected.
"""

import sys

import frappe
import redis

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils import cache_invalidation as ci
from verenigingen.utils.optimized_queries import QueryCache

DEADLOCK = lambda: frappe.QueryDeadlockError("(1213, 'Deadlock found')")  # noqa: E731
TIMEOUT = lambda: frappe.QueryTimeoutError("(1205, 'Lock wait timeout')")  # noqa: E731


class TestCacheInvalidationNonResumable4122(EnhancedTestCase):
    def _member_with_customer_4122(self):
        member = self.create_test_member(first_name="CacheNR", last_name="Inv", birth_date="1990-01-01")
        member.db_set(
            "email", f"cachenr.{frappe.generate_hash(length=8)}@example.invalid", update_modified=False
        )
        return member

    def _fault_at(self, owner, attr, seam, exc_factory, doctype):
        """Wrap owner.attr to raise only for ``doctype`` when called directly from ``seam``."""
        real = getattr(owner, attr)
        hits = []

        def _fake(dt, *args, **kwargs):
            if dt == doctype and sys._getframe(1).f_code.co_name == seam:
                hits.append(1)
                raise exc_factory()
            return real(dt, *args, **kwargs)

        self.addCleanup(setattr, owner, attr, real)
        setattr(owner, attr, _fake)  # Mock justified: fault injection, call-through spy
        return hits

    def _fault_member_read(self, exc_factory):
        return self._fault_at(frappe, "get_all", "_get_affected_members", exc_factory, "Member")

    # ---- real Sales Invoice submit / cancel ---------------------------------

    def _assert_invoice_submit_propagates(self, factory):
        invoice = self.create_test_sales_invoice(self._member_with_customer_4122().name)
        hits = self._fault_member_read(factory)
        with self.assertRaises(type(factory())):
            invoice.submit()
        self.assertTrue(hits, "the fault must have been raised from inside the hook")

    def test_deadlock_propagates_out_of_invoice_submit(self):
        self._assert_invoice_submit_propagates(DEADLOCK)

    def test_lock_timeout_propagates_out_of_invoice_submit(self):
        self._assert_invoice_submit_propagates(TIMEOUT)

    def test_deadlock_propagates_out_of_invoice_cancel(self):
        invoice = self.create_test_sales_invoice(self._member_with_customer_4122().name)
        invoice.submit()
        hits = self._fault_member_read(DEADLOCK)
        with self.assertRaises(frappe.QueryDeadlockError):
            invoice.cancel()
        self.assertTrue(hits)

    def test_ordinary_error_at_member_read_is_swallowed_and_submit_succeeds(self):
        """Control: a non-DB failure at the same seam must not block the submit."""
        invoice = self.create_test_sales_invoice(self._member_with_customer_4122().name)
        hits = self._fault_member_read(lambda: RuntimeError("not a db error"))
        self.expectErrorLog("Failed to get affected members")
        invoice.submit()
        self.assertTrue(hits, "the fault must have been raised from inside the hook")
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "docstatus"), 1)

    def test_redis_error_during_invalidation_is_swallowed_and_submit_succeeds(self):
        """Control with a real row: the invoice's customer has a Member, so the cache delete is
        reached; a Redis failure there must degrade, not block the submit."""
        member = self._member_with_customer_4122()
        invoice = self.create_test_sales_invoice(member.name)
        real = QueryCache.invalidate_member_cache
        calls = []

        def _redis_down(member_name):
            calls.append(member_name)
            raise redis.exceptions.ConnectionError("redis down")

        self.addCleanup(setattr, QueryCache, "invalidate_member_cache", real)
        QueryCache.invalidate_member_cache = staticmethod(_redis_down)  # Mock justified: fault injection
        self.expectErrorLog("Failed to invalidate")
        invoice.submit()
        self.assertTrue(calls, "the invoice's member must have reached the cache delete")
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "docstatus"), 1)

    # ---- Payment Entry (hook called the way the dispatcher calls it) --------

    def test_payment_entry_hooks_propagate_deadlock_and_timeout(self):
        member = self._member_with_customer_4122()
        doc = frappe._dict(doctype="Payment Entry", name="PE-4122", party_type="Customer", party=member.customer)
        for hook, method in (
            (ci.on_document_submit, "on_submit"),
            (ci.on_document_cancel, "on_cancel"),
            (ci.on_document_update, "on_trash"),
        ):
            for factory in (DEADLOCK, TIMEOUT):
                with self.subTest(hook=hook.__name__, exc=type(factory()).__name__):
                    self._fault_member_read(factory)
                    with self.assertRaises(type(factory())):
                        hook(doc, method)

    def test_payment_entry_hook_swallows_ordinary_error(self):
        member = self._member_with_customer_4122()
        doc = frappe._dict(doctype="Payment Entry", name="PE-4122", party_type="Customer", party=member.customer)
        self._fault_member_read(lambda: RuntimeError("not a db error"))
        self.expectErrorLog("Failed to get affected members")
        ci.on_document_submit(doc, "on_submit")  # must not raise

    # ---- the other DB reads in the same chain (Member / SEPA Mandate hooks) --

    def test_volunteer_read_propagates_and_swallows(self):
        member = self._member_with_customer_4122()
        doc = frappe._dict(doctype="Member", name=member.name)
        for factory in (DEADLOCK, TIMEOUT):
            with self.subTest(exc=type(factory()).__name__):
                self._fault_at(
                    frappe, "get_all", "_invalidate_related_volunteer_caches", factory, "Volunteer"
                )
                with self.assertRaises(type(factory())):
                    ci.on_document_update(doc, "on_update")
        self._fault_at(
            frappe, "get_all", "_invalidate_related_volunteer_caches", lambda: RuntimeError("x"), "Volunteer"
        )
        self.expectErrorLog("Failed to invalidate related volunteer caches")
        ci.on_document_update(doc, "on_update")  # control: swallowed

    def test_sepa_mandate_read_propagates_and_swallows(self):
        doc = frappe._dict(doctype="SEPA Mandate", name="SEPA-MANDATE-4122")
        for factory in (DEADLOCK, TIMEOUT):
            with self.subTest(exc=type(factory()).__name__):
                self._fault_at(frappe, "get_value", "_invalidate_sepa_cache", factory, "SEPA Mandate")
                with self.assertRaises(type(factory())):
                    ci.on_document_update(doc, "on_update")
        self._fault_at(frappe, "get_value", "_invalidate_sepa_cache", lambda: RuntimeError("x"), "SEPA Mandate")
        self.expectErrorLog("Failed to invalidate SEPA cache")
        ci.on_document_update(doc, "on_update")  # control: swallowed
