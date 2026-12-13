# -*- coding: utf-8 -*-
"""
Integration tests for verenigingen/services/billing/invoice_management.py

Covers the whitelisted dues-invoice generation and orphan-cleanup endpoints:
    - bulk_generate_dues_invoices
    - get_dues_schedules_summary
    - cleanup_orphaned_schedules
    - validate_invoice_generation_readiness
    - cleanup_orphaned_member_references
    - cleanup_orphaned_membership_data

IMPORTANT — return shape:
    These endpoints are decorated with @frappe.whitelist() + a security-framework
    decorator. When invoked through the (wrapped) module function the OperationResult
    is serialized to a plain dict of shape:
        {"success": bool, "data": {...}, "meta": {...}, "timestamp": "..."}
    The original results payload lives under the "data" key. Tests assert against
    result["success"] and result["data"][...].

IMPORTANT — isolation:
    The cleanup_* functions DELETE rows and call frappe.db.commit() when
    dry_run=False, which escapes FrappeTestCase's transaction rollback. Every test
    therefore creates fixtures with UNIQUE names, tracks them, and force-deletes them
    in tearDown. Assertions are scoped to the test's own created docs (never to
    pre-existing site data).
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.services.billing import invoice_management as im
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils import ledger_rows


class TestInvoiceManagement(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        # Names of docs we create that must be force-deleted in tearDown because
        # the code-under-test commits (escaping the test transaction rollback).
        self._committed_docs = []  # list of (doctype, name)
        # The cleanup_* endpoints under test are decorated @development_only_api,
        # so the API security framework blocks them unless the environment is
        # DEVELOPMENT (which it is iff frappe.conf.developer_mode is set). Dev/test
        # sites usually have it on, but a fresh CI site does not, so the calls
        # raise "Function not available in production environment". Force
        # developer_mode on (save/restore the raw conf key — frappe.conf is a
        # frappe._dict, so patch.object does not work on it).
        self._original_dev_mode = frappe.conf.get("developer_mode")
        frappe.conf["developer_mode"] = 1

    def tearDown(self):
        if self._original_dev_mode is None:
            frappe.conf.pop("developer_mode", None)
        else:
            frappe.conf["developer_mode"] = self._original_dev_mode
        # Force-delete in reverse creation order; ignore already-deleted rows
        # (the cleanup functions may have removed some of them).
        for doctype, name in reversed(self._committed_docs):
            if frappe.db.exists(doctype, name):
                try:
                    # A submitted, submittable doc (e.g. the Sales Invoice fixture
                    # used by the dangling-link tests below) must be cancelled
                    # first -- force=True bypasses link-integrity but NOT the
                    # submitted-record guard, so a bare force-delete would raise
                    # and leave the row behind. ignore_links=True mirrors the
                    # harness's own cancel-before-delete pattern (this cancel is
                    # test teardown, not the code under test). Ledger rows are
                    # swept after the parent is gone so a real Sales Invoice does
                    # not leak GL/Payment Ledger Entry rows into later tests.
                    if (
                        frappe.get_meta(doctype).is_submittable
                        and frappe.db.get_value(doctype, name, "docstatus") == 1
                    ):
                        doc = frappe.get_doc(doctype, name)
                        doc.flags.ignore_permissions = True
                        doc.flags.ignore_links = True
                        doc.cancel()
                    had_ledger_rows = ledger_rows.has_ledger_rows(doctype, name)
                    frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
                    if had_ledger_rows:
                        ledger_rows.purge_ledger_rows(doctype, name)
                except Exception:
                    pass
        frappe.db.commit()
        super().tearDown()

    # ------------------------------------------------------------------
    # Fixture helpers (allowed to use ignore_permissions / set_value)
    # ------------------------------------------------------------------
    def _make_membership_type(self):
        # Shared factory (EnhancedTestCase); low minimum keeps it permissive.
        mt = self.create_test_membership_type(membership_type_name="IM-Test-Type", minimum_amount=0.01)
        self._committed_docs.append(("Membership Type", mt.name))
        return mt

    def _make_member(self):
        member = self.create_test_member(member_since=today())
        self._committed_docs.append(("Member", member.name))
        return member

    def _create_committed_member(self):
        """Create a Member and commit it immediately, so the caller's next
        write is the only thing left pending. `_create_*` naming keeps this
        commit recognised as a legitimate fixture-helper commit by
        scan_order_dependence.py's `_in_helper()` check (#820/#827), rather
        than a bare-commit finding in a test body."""
        member = self._make_member()
        frappe.db.commit()
        return member

    def _make_dues_schedule(
        self,
        member,
        membership_type,
        amount=5.0,
        status="Active",
        auto_generate=0,
        next_invoice_date=None,
    ):
        # skip_dues_schedule_creation suppresses the on_submit hook, so the only
        # schedule for this member is the explicit one built below.
        membership = self.create_test_membership(
            member_name=member.name,
            membership_type_name=membership_type.name,
            skip_dues_schedule_creation=True,
        )
        self._committed_docs.append(("Membership", membership.name))

        ds = frappe.new_doc("Membership Dues Schedule")
        ds.schedule_name = f"IM-{member.name}-{frappe.generate_hash(length=8)}"
        ds.member = member.name
        ds.membership = membership.name
        ds.membership_type = membership_type.name
        ds.currency = "EUR"
        ds.contribution_mode = "Fixed"
        ds.dues_rate = amount
        ds.uses_custom_amount = 1
        if amount > 0:
            ds.custom_amount_approved = 1
        ds.billing_frequency = "Monthly"
        ds.payment_method = "Bank Transfer"
        ds.status = status
        ds.auto_generate = auto_generate
        if next_invoice_date is not None:
            ds.next_invoice_date = next_invoice_date
        ds.save()
        self._committed_docs.append(("Membership Dues Schedule", ds.name))
        return ds

    def _make_orphaned_schedule(self):
        """Create a real schedule, then repoint its `member` field at a
        non-existent Member name directly in the DB so the schedule becomes a
        true orphan (member link dangling).

        NOTE: We do NOT delete the real Member to orphan the schedule, because
        deleting a Member with force=True cascade-deletes its linked dues
        schedules (Frappe link cleanup) — the orphan would not survive. Instead
        we write a bogus member name via frappe.db.set_value, bypassing link
        validation, exactly the corruption state these cleanup endpoints exist
        to repair. Returns the schedule name.
        """
        mt = self._make_membership_type()
        member = self._make_member()
        ds = self._make_dues_schedule(member, mt, auto_generate=1, next_invoice_date=today())
        bogus_member = "NONEXISTENT-MEMBER-" + frappe.generate_hash(length=12)
        frappe.db.set_value(
            "Membership Dues Schedule", ds.name, "member", bogus_member, update_modified=False
        )
        # #1264: the cleanup endpoints below now respect ordinary link-integrity
        # (frappe.delete_doc without force) instead of bypassing it, so a
        # schedule this test's OWN still-live Member still names via its own
        # current_dues_schedule / application_dues_schedule back-links (or via
        # a Member Fee Change History child row the same save() auto-appended,
        # which Frappe's link check reports under the parent Member) is not a
        # true orphan any more -- LinkExistsError would (correctly) name that
        # Member, unrelated to whatever this test is actually exercising. In
        # production this back-link cannot exist, because the Member row that
        # is_orphaned() detects is gone entirely; clear it here so this
        # fixture models that instead of relying on the old bypass to hide it.
        for fieldname in ("current_dues_schedule", "application_dues_schedule"):
            if frappe.db.get_value("Member", member.name, fieldname) == ds.name:
                frappe.db.set_value("Member", member.name, fieldname, None, update_modified=False)
        frappe.db.delete("Member Fee Change History", {"dues_schedule": ds.name})
        frappe.db.commit()
        return ds.name

    def _make_orphaned_schedule_with_dangling_invoice(self):
        """#1264: an orphaned schedule (member link dangling, as above) that is
        ALSO still referenced by a real, submitted Sales Invoice via
        `membership_dues_schedule_display` -- the #1250 shape. A cleanup that
        force-deletes (or raw `frappe.db.delete`s) this schedule leaves the
        invoice with a dangling `membership_dues_schedule_display`; the correct
        behaviour is to refuse the delete (LinkExistsError) and leave the
        schedule intact. Returns (schedule_name, invoice_name).
        """
        sched_name = self._make_orphaned_schedule()

        company = "_Test Company"
        customer = frappe.db.get_value("Customer", {}, "name")
        item = frappe.db.get_value("Item", {"is_sales_item": 1}, "name")
        income_account = frappe.db.get_value(
            "Account",
            {
                "company": company,
                "account_type": "Income Account",
                "is_group": 0,
                "account_currency": frappe.db.get_value("Company", company, "default_currency"),
            },
            "name",
        )
        cost_center = frappe.db.get_value("Cost Center", {"company": company, "is_group": 0}, "name")

        si = frappe.new_doc("Sales Invoice")
        si.customer = customer
        si.company = company
        si.membership_dues_schedule_display = sched_name
        si.set_posting_time = 1
        si.append(
            "items",
            {
                "item_code": item,
                "qty": 1,
                "rate": 25,
                "income_account": income_account,
                "cost_center": cost_center,
            },
        )
        si.insert(ignore_permissions=True)
        si.submit()
        self._committed_docs.append(("Sales Invoice", si.name))
        # No frappe.db.commit() here -- the endpoints under test read on the
        # SAME connection within the same test (see _make_decoy_orphans's own
        # note above), and neither of this helper's two callers rolls back,
        # so an explicit commit is not load-bearing (#815/order_dependence
        # ratchet: a bare commit here is not exempt, since this helper is not
        # named _create_*/_cleanup_*).
        return sched_name, si.name

    def _make_decoy_orphans(self, count, seconds_ago=3600):
        """Create `count` orphaned schedules that predate our own fixture, to
        simulate other leaked/pre-existing site orphans crowding a capped
        sweep (#398). Raw INSERT bypasses controller hooks entirely — a plain
        doc.insert() on this doctype trips fee_change_recording_service via a
        doc_event — every other NOT NULL column has a DB-level default.
        Tracked in self._committed_docs for tearDown force-deletion.

        No frappe.db.commit() here: the endpoint under test reads on the SAME
        connection within the same test, so it sees these rows uncommitted --
        measured directly (3/3 isolated runs pass with no commit call at all).
        Committing would only widen the leak window if tearDown's delete ever
        failed partway, with no benefit to the test.
        """
        mt = self._make_membership_type()
        names = []
        for i in range(count):
            sched_name = f"IM-DECOY-{frappe.generate_hash(length=10)}"
            bogus_member = "NONEXISTENT-MEMBER-" + frappe.generate_hash(length=8)
            ts = frappe.utils.add_to_date(frappe.utils.now_datetime(), seconds=-(seconds_ago + i))
            frappe.db.sql(
                """
                INSERT INTO `tabMembership Dues Schedule`
                    (name, creation, modified, modified_by, owner, docstatus, idx,
                     schedule_name, membership_type, status, billing_frequency, currency,
                     is_template, member)
                VALUES (%s, %s, %s, %s, %s, 0, 0, %s, %s, %s, %s, %s, 0, %s)
                """,
                (
                    sched_name,
                    ts,
                    ts,
                    "Administrator",
                    "Administrator",
                    sched_name,
                    mt.name,
                    "Active",
                    "Annual",
                    "EUR",
                    bogus_member,
                ),
            )
            self._committed_docs.append(("Membership Dues Schedule", sched_name))
            names.append(sched_name)
        return names

    def _make_limited_user(self):
        """Create a real, logged-in-capable User with NO admin roles (fresh users
        carry only All/Guest). Used to exercise the internal role guard on the
        cleanup endpoints, which requires user == Administrator OR System Manager
        OR Verenigingen Administrator. Committed + tracked for tearDown cleanup."""
        email = f"im.noperm.{frappe.generate_hash(length=8)}@example.com"
        u = frappe.new_doc("User")
        u.email = email
        u.first_name = "NoPerm"
        u.send_welcome_email = 0
        u.insert(ignore_permissions=True)
        self._committed_docs.append(("User", email))
        frappe.db.commit()
        return email

    # ------------------------------------------------------------------
    # get_dues_schedules_summary
    # ------------------------------------------------------------------
    def test_summary_returns_success_shape(self):
        result = im.get_dues_schedules_summary()
        self.assertTrue(result["success"])
        data = result["data"]
        for key in (
            "total_active_schedules",
            "due_now",
            "due_next_7_days",
            "due_next_30_days",
            "auto_generate_enabled",
            "orphaned_schedules",
            "recent_invoices",
            "upcoming_schedules_sample",
        ):
            self.assertIn(key, data)

    def test_summary_counts_my_active_schedule(self):
        mt = self._make_membership_type()
        member = self._make_member()
        before = im.get_dues_schedules_summary()["data"]["total_active_schedules"]
        self._make_dues_schedule(member, mt, status="Active")
        after = im.get_dues_schedules_summary()["data"]["total_active_schedules"]
        self.assertEqual(after, before + 1)

    def test_summary_detects_orphan(self):
        sched_name = self._make_orphaned_schedule()
        data = im.get_dues_schedules_summary(include_orphaned=True)["data"]
        self.assertGreaterEqual(data["orphaned_schedules"], 1)
        orphan_names = {o["name"] for o in data.get("orphaned_details", [])}
        # Our orphan should appear (orphaned_details capped at 10; assert membership
        # via the dedicated cleanup endpoint instead if not in the truncated sample).
        if data["orphaned_schedules"] <= 10:
            self.assertIn(sched_name, orphan_names)

    def test_summary_skips_orphan_detection_when_disabled(self):
        data = im.get_dues_schedules_summary(include_orphaned=False)["data"]
        # orphaned_schedules stays at the default 0 and no details key is added
        self.assertEqual(data["orphaned_schedules"], 0)
        self.assertNotIn("orphaned_details", data)

    # ------------------------------------------------------------------
    # validate_invoice_generation_readiness
    # ------------------------------------------------------------------
    def test_validate_readiness_shape(self):
        result = im.validate_invoice_generation_readiness()
        self.assertTrue(result["success"])
        data = result["data"]
        for key in ("issues", "warnings", "info", "system_ready", "total_active_schedules"):
            self.assertIn(key, data)
        self.assertIsInstance(data["issues"], list)
        # Database access probe always succeeds in a working test DB.
        self.assertIn("Database access confirmed", data["info"])

    def test_validate_readiness_flags_orphan_not_ready(self):
        self._make_orphaned_schedule()
        data = im.validate_invoice_generation_readiness()["data"]
        self.assertFalse(data["system_ready"])
        self.assertTrue(any("orphaned" in issue.lower() for issue in data["issues"]))

    # ------------------------------------------------------------------
    # cleanup_orphaned_schedules
    # ------------------------------------------------------------------
    def test_cleanup_schedules_dry_run_reports_no_mutation(self):
        sched_name = self._make_orphaned_schedule()
        data = im.cleanup_orphaned_schedules(dry_run=True)["data"]
        self.assertTrue(data["dry_run"])
        self.assertGreaterEqual(data["orphaned_found"], 1)
        self.assertEqual(data["cleaned_up"], 0)
        # Dry run must NOT delete the orphan.
        self.assertTrue(frappe.db.exists("Membership Dues Schedule", sched_name))
        actions = {p["action"] for p in data["processed_schedules"]}
        self.assertIn("would_delete", actions)

    def test_cleanup_schedules_real_deletes_orphan(self):
        sched_name = self._make_orphaned_schedule()
        # Sanity: it exists before cleanup.
        self.assertTrue(frappe.db.exists("Membership Dues Schedule", sched_name))
        data = im.cleanup_orphaned_schedules(dry_run=False)["data"]
        self.assertFalse(data["dry_run"])
        self.assertGreaterEqual(data["cleaned_up"], 1)
        # The orphan must be gone.
        self.assertFalse(frappe.db.exists("Membership Dues Schedule", sched_name))

    def test_cleanup_schedules_does_not_touch_valid_schedule(self):
        mt = self._make_membership_type()
        member = self._make_member()
        valid = self._make_dues_schedule(member, mt, status="Active")
        # Also create an orphan so there IS something to clean.
        self._make_orphaned_schedule()
        im.cleanup_orphaned_schedules(dry_run=False)
        # The valid (non-orphan) schedule must survive.
        self.assertTrue(frappe.db.exists("Membership Dues Schedule", valid.name))

    def test_cleanup_schedules_no_orphans_message(self):
        # Fresh valid schedule, no orphans created by this test.
        data = im.cleanup_orphaned_schedules(dry_run=True, max_cleanup=1)["data"]
        # When zero orphans are found the early-return message fires.
        if data["orphaned_found"] == 0:
            self.assertEqual(data["message"], "No orphaned dues schedules found")

    def test_cleanup_schedules_refuses_when_invoice_still_references_it(self):
        """#1264: the schedule is orphaned (member link dangling) AND still
        named by a submitted Sales Invoice via `membership_dues_schedule_display`
        -- the exact shape of #1250's 134 dangling rows. Before the fix, this
        endpoint used a raw `frappe.db.delete`, which bypasses Frappe's
        link-integrity check and deletes the schedule anyway, leaving the
        invoice with a dangling reference. After the fix, the delete must be
        refused (LinkExistsError, caught by the existing per-item handler) and
        the schedule must survive.
        """
        sched_name, invoice_name = self._make_orphaned_schedule_with_dangling_invoice()

        data = im.cleanup_orphaned_schedules(dry_run=False)["data"]

        self.assertTrue(
            frappe.db.exists("Membership Dues Schedule", sched_name),
            "a schedule still referenced by a Sales Invoice must not be deleted "
            "-- doing so leaves the invoice with a dangling "
            "membership_dues_schedule_display (#1250's shape)",
        )
        my_item = next(
            (p for p in data["processed_schedules"] if p["schedule"] == sched_name),
            None,
        )
        self.assertIsNotNone(my_item, "our referenced orphan should be processed")
        self.assertEqual(my_item["action"], "delete_failed")
        self.assertIn(invoice_name, my_item.get("error", ""))
        # The invoice itself is untouched and still names a real schedule.
        self.assertEqual(
            frappe.db.get_value("Sales Invoice", invoice_name, "membership_dues_schedule_display"),
            sched_name,
        )

    def test_cleanup_schedules_still_deletes_unreferenced_orphan(self):
        """Positive control for the fix above: an orphaned schedule with NO
        referencing documents must still be deleted normally -- the fix must
        not turn every delete into a refusal.
        """
        sched_name = self._make_orphaned_schedule()
        data = im.cleanup_orphaned_schedules(dry_run=False)["data"]
        self.assertFalse(frappe.db.exists("Membership Dues Schedule", sched_name))
        my_item = next(
            (p for p in data["processed_schedules"] if p["schedule"] == sched_name),
            None,
        )
        self.assertIsNotNone(my_item)
        self.assertEqual(my_item["action"], "deleted")

    # ------------------------------------------------------------------
    # cleanup_orphaned_member_references
    # ------------------------------------------------------------------
    def test_cleanup_references_dry_run(self):
        sched_name = self._make_orphaned_schedule()
        data = im.cleanup_orphaned_member_references(dry_run=True)["data"]
        self.assertTrue(data["dry_run"])
        self.assertGreaterEqual(data["orphaned_references_found"], 1)
        self.assertEqual(data["references_cleared"], 0)
        # Dry run: schedule still references the (missing) member.
        self.assertTrue(frappe.db.exists("Membership Dues Schedule", sched_name))
        self.assertTrue(frappe.db.get_value("Membership Dues Schedule", sched_name, "member"))

    def test_cleanup_references_real_clears_member(self):
        sched_name = self._make_orphaned_schedule()
        data = im.cleanup_orphaned_member_references(dry_run=False)["data"]
        self.assertGreaterEqual(data["references_cleared"], 1)
        # Schedule preserved, but member reference cleared.
        self.assertTrue(frappe.db.exists("Membership Dues Schedule", sched_name))
        member_ref = frappe.db.get_value("Membership Dues Schedule", sched_name, "member")
        self.assertFalse(member_ref)

    # ------------------------------------------------------------------
    # cleanup_orphaned_membership_data
    # ------------------------------------------------------------------
    def test_cleanup_membership_data_dry_run(self):
        sched_name = self._make_orphaned_schedule()
        result = im.cleanup_orphaned_membership_data(dry_run=True)
        self.assertTrue(result["success"])
        data = result["data"]
        self.assertTrue(data["dry_run"])
        self.assertGreaterEqual(data["orphaned_schedules"]["found"], 1)
        self.assertEqual(data["orphaned_schedules"]["cleaned"], 0)
        # Schedule untouched in dry run.
        self.assertTrue(frappe.db.exists("Membership Dues Schedule", sched_name))
        # Categories present in payload.
        for key in ("orphaned_schedules", "invalid_memberships", "orphaned_amendments"):
            self.assertIn("found", data[key])
            self.assertIn("cleaned", data[key])

    def test_cleanup_membership_data_real_deletes_orphan_schedule(self):
        sched_name = self._make_orphaned_schedule()
        data = im.cleanup_orphaned_membership_data(dry_run=False)["data"]
        # This endpoint operates SITE-WIDE and is all-or-nothing: it only commits
        # when zero errors occur and rolls everything back otherwise. So scope the
        # assertion to behaviour we control:
        #  - our orphan schedule was detected and marked for deletion, and
        #  - if the whole run committed cleanly, it is actually gone.
        my_item = next(
            (
                it
                for it in data["processed_items"]
                if it.get("type") == "orphaned_schedule" and it.get("name") == sched_name
            ),
            None,
        )
        self.assertIsNotNone(my_item, "our orphan schedule should be processed")
        self.assertEqual(my_item["action"], "deleted")
        self.assertGreaterEqual(data["orphaned_schedules"]["found"], 1)
        if not data["errors"]:
            # Clean run committed -> orphan really deleted.
            self.assertFalse(frappe.db.exists("Membership Dues Schedule", sched_name))

    def test_cleanup_membership_data_real_run_leaves_valid_schedule_alone(self):
        """#3072 hardening: control for the destructive path. A valid schedule
        (its Member exists, its Membership Type is valid) sits next to a real
        orphan; dry_run=False must remove ONLY the orphan. The existing
        orphan-deleted tests have no non-orphan beside them, so a sweep that
        also deleted live schedules (or lost its orphan predicate) passed them.

        Control and orphan are built by the same fixture helpers; the orphan is
        made by repointing `member` at a missing name (a shortcut, as in
        _make_orphaned_schedule -- deleting the Member would cascade-delete the
        schedule). Whole-call commit/rollback is site-wide, so the orphan's
        a clean run (no errors) is therefore a precondition of the removal
        assertion; the control must never be a processed item.
        """
        mt = self._make_membership_type()
        control_member = self._make_member()
        control = self._make_dues_schedule(control_member, mt, status="Active")
        control_membership = control.membership
        orphan_name = self._make_orphaned_schedule()  # commits; control is durable too
        self.assertTrue(frappe.db.exists("Member", control_member.name))

        data = im.cleanup_orphaned_membership_data(dry_run=False)["data"]

        processed = {(it.get("type"), it.get("name")): it for it in data["processed_items"]}
        self.assertEqual(processed[("orphaned_schedule", orphan_name)]["action"], "deleted")
        self.assertNotIn(("orphaned_schedule", control.name), processed)
        self.assertNotIn(("invalid_membership", control_membership), processed)
        # A clean run is a precondition, not a branch: a run that reports an error
        # rolls back site-wide, which would make the removal assertion vacuous.
        self.assertEqual(data["errors"], [])
        self.assertFalse(frappe.db.exists("Membership Dues Schedule", orphan_name))
        # Fresh reads: the valid schedule and its Membership are untouched.
        self.assertEqual(
            frappe.db.get_value("Membership Dues Schedule", control.name, ["member", "status"], as_dict=True),
            {"member": control_member.name, "status": "Active"},
        )
        self.assertTrue(frappe.db.exists("Membership", control_membership))

    def test_cleanup_membership_data_refuses_when_invoice_still_references_schedule(self):
        """#1264: same defect as test_cleanup_schedules_refuses_..., but for the
        second raw `frappe.db.delete` call in `cleanup_orphaned_membership_data`
        (invoice_management.py, the "Also clean up orphaned dues schedules"
        branch).

        This endpoint operates SITE-WIDE (like the neighbouring
        test_cleanup_membership_data_real_deletes_orphan_schedule already notes),
        so it can pick up unrelated pre-existing debris on a shared test site and
        roll the whole call back for reasons that have nothing to do with this
        fix. Scope the assertion to OUR item's own recorded action (whether the
        delete call for OUR schedule itself raised), not to the call's aggregate
        success/errors, which is not discriminating in a dirty site.
        """
        sched_name, invoice_name = self._make_orphaned_schedule_with_dangling_invoice()

        result = im.cleanup_orphaned_membership_data(dry_run=False)
        data = result["data"]

        my_item = next(
            (
                it
                for it in data["processed_items"]
                if it.get("type") == "orphaned_schedule" and it.get("name") == sched_name
            ),
            None,
        )
        self.assertIsNotNone(my_item, "our orphan schedule should be processed")
        self.assertEqual(
            my_item["action"],
            "delete_failed",
            "a schedule still referenced by a Sales Invoice must not be deleted "
            "-- raw frappe.db.delete bypasses link-integrity and would orphan "
            "the invoice's membership_dues_schedule_display (#1250's shape)",
        )
        self.assertIn(invoice_name, my_item.get("error", ""))
        # The schedule row and the invoice's reference to it are untouched
        # regardless of whether the whole call committed or rolled back.
        self.assertTrue(frappe.db.exists("Membership Dues Schedule", sched_name))
        self.assertEqual(
            frappe.db.get_value("Sales Invoice", invoice_name, "membership_dues_schedule_display"),
            sched_name,
        )

    def test_cleanup_membership_data_real_run_succeeds_without_prior_commit(self):
        """#1143: cleanup_orphaned_membership_data's `frappe.db.begin()` (guarded
        by `if not dry_run:`) raises ImplicitCommitError against ANY connection
        with pending writes. _make_orphaned_schedule() masks this because it
        ends with its own frappe.db.commit(); reproduce the real caller shape by
        building the same orphan WITHOUT that commit -- the write is still
        pending when the endpoint is called -- and require it to actually clean
        up, not merely avoid raising.
        """
        mt = self._make_membership_type()
        member = self._make_member()
        ds = self._make_dues_schedule(member, mt, auto_generate=1, next_invoice_date=today())
        bogus_member = "NONEXISTENT-MEMBER-" + frappe.generate_hash(length=12)
        frappe.db.set_value(
            "Membership Dues Schedule", ds.name, "member", bogus_member, update_modified=False
        )
        # #1264: same back-link clearing as _make_orphaned_schedule() -- see its
        # comment. Without it, this Member's own current_dues_schedule /
        # Member Fee Change History row still names the schedule, so the fixed
        # (link-integrity-respecting) delete refuses for a reason unrelated to
        # what this test is actually exercising (the pending-write/commit
        # ordering from #1143).
        for fieldname in ("current_dues_schedule", "application_dues_schedule"):
            if frappe.db.get_value("Member", member.name, fieldname) == ds.name:
                frappe.db.set_value("Member", member.name, fieldname, None, update_modified=False)
        frappe.db.delete("Member Fee Change History", {"dues_schedule": ds.name})
        # No commit here -- this write is still pending when we call the endpoint.

        result = im.cleanup_orphaned_membership_data(dry_run=False)
        self.assertTrue(result["success"], result)
        data = result["data"]

        my_item = next(
            (
                it
                for it in data["processed_items"]
                if it.get("type") == "orphaned_schedule" and it.get("name") == ds.name
            ),
            None,
        )
        self.assertIsNotNone(my_item, "our orphan schedule should be processed")
        self.assertEqual(my_item["action"], "deleted")

    def test_cleanup_membership_data_does_not_leak_unrelated_pending_write(self):
        """#1171 review: deleting `begin()` alone made this endpoint's bare
        commit()/rollback() reachable, and those act on the WHOLE ambient
        connection -- not just this function's own deletes. Every other test
        in this class stages a pending write to the function's OWN target row
        and checks THAT write's fate; this one stages a write to something
        this function NEVER TOUCHES (an unrelated Member's middle_name) and
        checks ITS fate instead.

        The endpoint now wraps its own work in a savepoint (see
        invoice_management.py), so its own release()/rollback(save_point=...)
        must never durably commit or discard anything outside that savepoint.
        Proof without a second DB connection: a rollback() issued AFTER the
        call can only discard genuinely PENDING work -- if the endpoint had
        leaked and durably committed our probe, this subsequent rollback
        could no longer undo it.
        """
        self._make_orphaned_schedule()  # commits internally; establishes a clean baseline
        other_member = self._create_committed_member()  # durable; only the next write is "ambient"

        frappe.db.set_value(
            "Member", other_member.name, "middle_name", "PROBE_AMBIENT_MARK", update_modified=False
        )
        # Deliberately NOT committed -- unrelated pending work the endpoint
        # never reads or writes.

        result = im.cleanup_orphaned_membership_data(dry_run=False)
        self.assertTrue(result["success"], result)

        # PRECONDITION, made loud rather than silent (review of #1171): this
        # endpoint operates SITE-WIDE, so an unrelated debris record anywhere
        # on the site (e.g. an invalid Membership with a blocking dependent
        # that frappe.delete_doc() then refuses) can push `errors` non-empty
        # and divert execution into the rollback(save_point=...) branch
        # instead of the release_savepoint() branch this test exists to
        # exercise. Both branches discard our probe the same way once an
        # error has occurred (rollback undoes everything since the
        # savepoint, probe included), so if this ever runs on a container
        # carrying such debris the assertion below would pass whether or not
        # the release-path bug was present -- silently testing nothing. Fail
        # loudly instead of quietly degrading.
        self.assertEqual(
            result["data"]["errors"],
            [],
            "test precondition violated: an unrelated record on this site caused "
            "cleanup_orphaned_membership_data to error, diverting execution into "
            "the rollback branch this test cannot distinguish from the release "
            "branch it exists to exercise -- investigate the debris rather than "
            "loosening this assertion",
        )

        frappe.db.rollback()
        self.assertIsNone(
            frappe.db.get_value("Member", other_member.name, "middle_name"),
            "cleanup_orphaned_membership_data committed an UNRELATED pending write",
        )

    def test_cleanup_membership_data_fixture_survives_a_full_sweep_cap(self):
        """Regression for #398: find_orphaned_schedules() had no ORDER BY, so a
        LIMIT-capped sweep's result depended on the query plan rather than on
        recency (measured: MariaDB range-scans idx_dues_schedule_member on
        `member`, an order uncorrelated with which row was created last).
        Forcing max_cleanup down to 1 makes this deterministic to test: with 25
        older decoys in scope, ONLY a genuinely newest-first ordering can make
        our fixture the single row returned. Under the unordered query, the
        one row returned depends on where our fixture's random member value
        falls in the member-value scan order -- about a 1-in-26 chance of
        accidentally passing, not a real pass."""
        self._make_decoy_orphans(25, seconds_ago=3600)  # older than our fixture
        sched_name = self._make_orphaned_schedule()  # newest orphan on the site
        data = im.cleanup_orphaned_membership_data(dry_run=True, max_cleanup=1)["data"]
        schedule_items = [it for it in data["processed_items"] if it.get("type") == "orphaned_schedule"]
        self.assertEqual(
            [it["name"] for it in schedule_items],
            [sched_name],
            "a max_cleanup=1 sweep with 25 older decoys in scope must return "
            "our fixture specifically -- it is the only row a newest-first "
            "ordering can produce",
        )

    # ------------------------------------------------------------------
    # bulk_generate_dues_invoices
    # ------------------------------------------------------------------
    def test_bulk_generate_no_matches_message(self):
        # A far-future cutoff window so we pick up little/nothing; assert shape.
        result = im.bulk_generate_dues_invoices(dry_run=True, max_invoices=5)
        self.assertTrue(result["success"])
        data = result["data"]
        self.assertTrue(data["dry_run"])
        for key in (
            "schedules_found",
            "eligible_schedules",
            "invoices_generated",
            "orphaned_schedules",
            "errors",
        ):
            self.assertIn(key, data)
        self.assertEqual(data["invoices_generated"], 0)  # dry run never generates

    def test_bulk_generate_dry_run_finds_eligible_schedule(self):
        mt = self._make_membership_type()
        member = self._make_member()
        # Due now + auto_generate so it matches the bulk filter.
        ds = self._make_dues_schedule(member, mt, status="Active", auto_generate=1, next_invoice_date=today())
        # max_invoices high enough to include our just-created schedule even on a
        # shared DB with many other eligible schedules (dry-run -> non-destructive).
        data = im.bulk_generate_dues_invoices(dry_run=True, max_invoices=100000)["data"]
        self.assertGreaterEqual(data["schedules_found"], 1)
        self.assertEqual(data["invoices_generated"], 0)
        # Our due-today auto_generate schedule must be classified would_generate.
        ours = next((p for p in data["processed_schedules"] if p.get("schedule") == ds.name), None)
        self.assertIsNotNone(ours, f"our schedule not in processed list; errors={data.get('errors')}")
        self.assertTrue(ours.get("would_generate"), f"expected would_generate, got {ours}")

    def test_bulk_generate_counts_orphan_in_run(self):
        self._make_orphaned_schedule()  # auto_generate=1, due today
        data = im.bulk_generate_dues_invoices(dry_run=True, max_invoices=50)["data"]
        # The orphan schedule should be detected during the bulk pass.
        self.assertGreaterEqual(data["orphaned_schedules"], 1)

    def test_bulk_generate_real_run_creates_invoice(self):
        """Non-dry-run path: an eligible due-now schedule produces a real Sales
        Invoice; invoices_generated and generated_invoices reflect it, and the
        commit branch (invoices_generated > 0) fires."""
        mt = self._make_membership_type()
        member = self._make_member()
        ds = self._make_dues_schedule(
            member, mt, amount=11.0, status="Active", auto_generate=1, next_invoice_date=today()
        )
        result = im.bulk_generate_dues_invoices(dry_run=False, max_invoices=50)
        self.assertTrue(result["success"])
        data = result["data"]
        # Find our schedule's result row.
        ours = next((p for p in data["processed_schedules"] if p.get("schedule") == ds.name), None)
        self.assertIsNotNone(ours, f"our schedule not processed; errors={data['errors']}")
        if ours.get("can_generate"):
            # Real generation happened: track the invoice for cleanup.
            self.assertTrue(ours.get("success"), f"row={ours}")
            invoice_name = ours.get("invoice")
            self.assertTrue(frappe.db.exists("Sales Invoice", invoice_name))
            self.assertGreaterEqual(data["invoices_generated"], 1)
            # generated_invoices summary list includes our invoice.
            gen_names = {g["invoice"] for g in data["generated_invoices"]}
            self.assertIn(invoice_name, gen_names)
            self._committed_docs.append(("Sales Invoice", invoice_name))

    def _bulk_run_with_first_submit_failing(self, failing_ds, ok_ds):
        """Real bulk run over exactly two schedules; the FIRST Sales Invoice submit
        raises (injected at ERPNext's SalesInvoice.submit seam, the point where a
        draft already exists in the DB). Returns (result data, submit-call count)."""
        from unittest.mock import patch

        from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice

        real_submit = SalesInvoice.submit
        calls = []

        def submit_failing_once(doc, *args, **kwargs):
            calls.append(doc.name)
            if len(calls) == 1:
                raise frappe.ValidationError("injected submit failure (#4017)")
            return real_submit(doc, *args, **kwargs)

        with patch.object(SalesInvoice, "submit", submit_failing_once):
            data = im.bulk_generate_dues_invoices(
                filter_criteria={"name": ["in", [failing_ds.name, ok_ds.name]]},
                dry_run=False,
                max_invoices=10,
            )["data"]
        return data, calls

    def _invoices_of_member_4017(self, member):
        return frappe.get_all(
            "Sales Invoice",
            filters={"customer": frappe.db.get_value("Member", member.name, "customer")},
            fields=["name", "docstatus"],
        )

    def test_bulk_generate_failed_schedule_leaves_no_committed_draft_4017(self):
        """#4017: a schedule whose submit fails must not leave its draft behind, and
        the next schedule must still be invoiced and submitted."""
        mt = self._make_membership_type()
        bad_member, good_member = self._make_member(), self._make_member()
        # Earlier date sorts first (order_by next_invoice_date), so `bad` runs first.
        bad = self._make_dues_schedule(
            bad_member, mt, auto_generate=1, next_invoice_date=add_days(today(), -2)
        )
        good = self._make_dues_schedule(good_member, mt, auto_generate=1, next_invoice_date=today())

        self.expectErrorLog("Invoice Gen Fail")
        data, calls = self._bulk_run_with_first_submit_failing(bad, good)

        self.assertEqual(len(calls), 2, f"both schedules must reach submit; errors={data['errors']}")
        self.assertEqual(len(data["errors"]), 1, data["errors"])
        self.assertEqual(data["invoices_generated"], 1)
        # Established AFTER the run's own commit: what survived is what was committed.
        for inv in self._invoices_of_member_4017(bad_member):
            self._committed_docs.append(("Sales Invoice", inv.name))  # teardown, if red
        self.assertEqual(self._invoices_of_member_4017(bad_member), [])
        good_invoices = self._invoices_of_member_4017(good_member)
        self.assertEqual([i.docstatus for i in good_invoices], [1])
        for inv in good_invoices:
            self._committed_docs.append(("Sales Invoice", inv.name))

    def _create_committed_fixtures_4017(self):
        """Commit pending fixtures so a full rollback (what a real 1213 does server-side)
        cannot take them away. `_create_*` keeps this commit a recognised fixture helper."""
        frappe.db.commit()

    def test_bulk_generate_real_deadlock_aborts_and_counts_nothing_that_was_rolled_back_4017(self):
        """#4017 / #2817: a 1213 raised while inserting the second invoice must abort the
        run with a failed result. Real path (bulk -> schedule.generate_invoice ->
        orchestrator -> generator -> SalesInvoice.insert); the fault is injected at
        SalesInvoice.insert for the 2nd schedule and, like the server, rolls the whole
        transaction back first, discarding the 1st schedule's invoice. Before the fix the
        orchestrator turned it into a ValidationError: success=True, invoices_generated=2,
        counting an invoice that no longer exists."""
        from unittest.mock import patch

        from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice

        mt = self._make_membership_type()
        member_a, member_b = self._make_member(), self._make_member()
        first = self._make_dues_schedule(
            member_a, mt, auto_generate=1, next_invoice_date=add_days(today(), -2)
        )
        second = self._make_dues_schedule(member_b, mt, auto_generate=1, next_invoice_date=today())
        self._create_committed_fixtures_4017()
        self.expectErrorLog("Invoice Gen Fail")

        real_insert = SalesInvoice.insert
        inserts = []

        def insert_deadlocking_second(doc, *args, **kwargs):
            inserts.append(doc.name)
            if len(inserts) == 2:
                frappe.db.rollback()
                raise frappe.QueryDeadlockError("injected 1213 (#4017)")
            return real_insert(doc, *args, **kwargs)

        with patch.object(SalesInvoice, "insert", insert_deadlocking_second):
            result = im.bulk_generate_dues_invoices(
                filter_criteria={"name": ["in", [first.name, second.name]]},
                dry_run=False,
                max_invoices=10,
            )

        self.assertEqual(len(inserts), 2, "both schedules must reach the invoice insert")
        existing = self._invoices_of_member_4017(member_a) + self._invoices_of_member_4017(member_b)
        for inv in existing:
            self._committed_docs.append(("Sales Invoice", inv.name))
        self.assertEqual(existing, [], "the rollback discarded both invoices")
        self.assertFalse(result["success"], result)
        # Whatever the result claims must equal what exists.
        claimed = (result.get("data") or {}).get("invoices_generated", 0)
        self.assertEqual(claimed, len(existing))

    def test_bulk_generate_custom_filter_and_days_ahead(self):
        """filter_criteria with a custom days_ahead is honored (covers the
        filter_criteria.update + days_ahead extraction branch)."""
        mt = self._make_membership_type()
        member = self._make_member()
        self._make_dues_schedule(member, mt, status="Active", auto_generate=1, next_invoice_date=today())
        # days_ahead=0 narrows the window to today-or-earlier; our due-today
        # schedule still qualifies (cutoff = today + 0).
        result = im.bulk_generate_dues_invoices(
            filter_criteria={"days_ahead": 0}, dry_run=True, max_invoices=5
        )
        self.assertTrue(result["success"])
        data = result["data"]
        self.assertEqual(data["filter_criteria"], {"days_ahead": 0})
        # due_now must count our due-today schedule.
        self.assertGreaterEqual(data["due_now"], 1)

    # ------------------------------------------------------------------
    # cleanup_orphaned_membership_data - invalid membership + amendment branches
    # ------------------------------------------------------------------
    def _make_membership_with_invalid_type(self):
        """Create a real Membership, then repoint its membership_type at a
        non-existent type via direct DB write (bypassing link validation) so it
        becomes an 'invalid membership type' candidate. Returns membership name."""
        mt = self._make_membership_type()
        member = self._make_member()
        membership = frappe.new_doc("Membership")
        membership.member = member.name
        membership.membership_type = mt.name
        membership.start_date = today()
        membership.status = "Active"
        membership.save()
        membership.submit()
        self._committed_docs.append(("Membership", membership.name))
        bogus_type = "NONEXISTENT-TYPE-" + frappe.generate_hash(length=10)
        frappe.db.set_value(
            "Membership", membership.name, "membership_type", bogus_type, update_modified=False
        )
        frappe.db.commit()
        return membership.name, member.name

    def test_cleanup_membership_data_detects_invalid_membership_type(self):
        """An invalid-membership-type Membership is detected in the
        invalid_memberships category (dry run -> would_delete, no mutation)."""
        membership_name, _member_name = self._make_membership_with_invalid_type()
        # max_cleanup must exceed the global invalid-membership count so our own
        # record is in scope on a shared DB (dry-run -> no mutation, safe to scan all).
        data = im.cleanup_orphaned_membership_data(dry_run=True, max_cleanup=100000)["data"]
        self.assertGreaterEqual(data["invalid_memberships"]["found"], 1)
        my_item = next(
            (
                it
                for it in data["processed_items"]
                if it.get("type") == "invalid_membership" and it.get("name") == membership_name
            ),
            None,
        )
        self.assertIsNotNone(my_item, "our invalid membership should be processed")
        self.assertEqual(my_item["action"], "would_delete")
        # Dry run did not delete it.
        self.assertTrue(frappe.db.exists("Membership", membership_name))

    def test_cleanup_membership_data_invalid_type_member_exists_skipped(self):
        """The member-exists guard branch ('member_exists_skipped') only fires in
        non-dry-run mode. cleanup_orphaned_membership_data is a GLOBAL operation that
        frappe.db.commit()s its deletions (invoice_management.py:1010), so a real run
        here would permanently delete OTHER suites' orphaned memberships from the
        shared test DB. Skipped to avoid destructive cross-suite pollution; the
        member-exists branch needs a scoped API param or an isolated fixture DB to
        test safely. FLAG for Foppe."""
        self.skipTest(
            "global destructive cleanup (commits deletions) — unsafe against shared test DB; "
            "needs scoped API or isolated dataset"
        )

    # ------------------------------------------------------------------
    # validate_invoice_generation_readiness - warning branches
    # ------------------------------------------------------------------
    def _set_auto_submit(self, value):
        """Set + restore the auto_submit_membership_invoices single value."""
        original = frappe.db.get_single_value("Verenigingen Settings", "auto_submit_membership_invoices")
        frappe.db.set_single_value("Verenigingen Settings", "auto_submit_membership_invoices", value)
        self.addCleanup(
            frappe.db.set_single_value,
            "Verenigingen Settings",
            "auto_submit_membership_invoices",
            original,
        )

    def test_validate_readiness_auto_submit_enabled_info(self):
        """When auto-submit is enabled, the readiness info list says so (covers the
        auto_submit truthy branch at invoice_management.py:586-587)."""
        self._set_auto_submit(1)
        data = im.validate_invoice_generation_readiness()["data"]
        self.assertIn("Auto-submit is enabled for membership invoices", data["info"])

    def test_validate_readiness_auto_submit_disabled_warning(self):
        """When auto-submit is disabled, readiness emits the draft warning
        (covers invoice_management.py:589)."""
        self._set_auto_submit(0)
        data = im.validate_invoice_generation_readiness()["data"]
        self.assertTrue(
            any("draft" in w.lower() for w in data["warnings"]),
            f"expected draft warning, warnings={data['warnings']}",
        )

    def test_validate_readiness_flags_overdue_schedule(self):
        """An Active auto_generate schedule with a past next_invoice_date is counted
        as overdue (covers the overdue_count > 0 warning at invoice_management.py:610-611)."""
        mt = self._make_membership_type()
        member = self._make_member()
        past = add_days(today(), -10)
        self._make_dues_schedule(member, mt, status="Active", auto_generate=1, next_invoice_date=past)
        data = im.validate_invoice_generation_readiness()["data"]
        self.assertTrue(
            any("overdue" in w.lower() for w in data["warnings"]),
            f"expected overdue warning, warnings={data['warnings']}",
        )

    def test_validate_readiness_upcoming_sample_populated(self):
        """A future-dated auto_generate schedule appears in upcoming_schedules_sample
        (covers the upcoming list-comprehension at invoice_management.py:568-576)."""
        mt = self._make_membership_type()
        member = self._make_member()
        future = add_days(today(), 5)
        ds = self._make_dues_schedule(member, mt, status="Active", auto_generate=1, next_invoice_date=future)
        data = im.validate_invoice_generation_readiness()["data"]
        sample_names = {s["name"] for s in data["upcoming_schedules_sample"]}
        # Sample is capped at 10 and ordered by next_invoice_date; our +5d schedule
        # may not appear if the shared DB has >10 sooner ones. Assert structural
        # correctness of any rows that ARE present, and our schedule if in range.
        for s in data["upcoming_schedules_sample"]:
            self.assertIn("member_name", s)
            self.assertIn("next_invoice_date", s)
            self.assertIn("dues_rate", s)
        if len(data["upcoming_schedules_sample"]) < 10:
            self.assertIn(ds.name, sample_names)

    # ------------------------------------------------------------------
    # cleanup_orphaned_member_references - clear-failed branch is hard to hit;
    # cover the empty-result early return and processed-row shape instead.
    # ------------------------------------------------------------------
    def test_cleanup_references_processed_row_shape_dry_run(self):
        """Each processed row in a reference-cleanup dry run carries the expected
        keys and the 'would_clear_reference' action (invoice_management.py:742)."""
        sched_name = self._make_orphaned_schedule()
        data = im.cleanup_orphaned_member_references(dry_run=True)["data"]
        mine = next((p for p in data["processed_schedules"] if p["schedule"] == sched_name), None)
        self.assertIsNotNone(mine, "our orphan schedule should be in the processed list")
        self.assertEqual(mine["action"], "would_clear_reference")
        self.assertIn("member", mine)
        self.assertIn("status", mine)

    # ------------------------------------------------------------------
    # cleanup_orphaned_membership_data - orphaned amendment branch (dry run)
    # ------------------------------------------------------------------
    def _make_orphaned_amendment(self):
        """Create a real Approved Contribution Amendment Request, then repoint its
        `member` at a non-existent Member via direct DB write so the LEFT JOIN in
        the orphaned-amendment query (m.name IS NULL) matches it. Returns its name.
        """
        mt = self._make_membership_type()
        member = self._make_member()
        membership = frappe.new_doc("Membership")
        membership.member = member.name
        membership.membership_type = mt.name
        membership.start_date = today()
        membership.status = "Active"
        membership.save()
        membership.submit()
        self._committed_docs.append(("Membership", membership.name))

        amendment = frappe.new_doc("Contribution Amendment Request")
        amendment.membership = membership.name
        amendment.member = member.name
        amendment.amendment_type = "Fee Change"
        amendment.requested_date = today()
        amendment.effective_date = today()
        amendment.reason = "Invoice management test orphan amendment"
        amendment.flags.ignore_validate = True
        amendment.save(ignore_permissions=True)
        self._committed_docs.append(("Contribution Amendment Request", amendment.name))
        frappe.db.set_value(
            "Contribution Amendment Request",
            amendment.name,
            "status",
            "Approved",
            update_modified=False,
        )
        bogus_member = "NONEXISTENT-MEMBER-" + frappe.generate_hash(length=12)
        frappe.db.set_value(
            "Contribution Amendment Request",
            amendment.name,
            "member",
            bogus_member,
            update_modified=False,
        )
        frappe.db.commit()
        return amendment.name

    def test_cleanup_membership_data_detects_orphaned_amendment(self):
        """An Approved amendment whose member no longer exists is detected in the
        orphaned_amendments category (dry run -> would_delete, no mutation).
        Covers the amendment branch invoice_management.py:954-999."""
        amendment_name = self._make_orphaned_amendment()
        data = im.cleanup_orphaned_membership_data(dry_run=True, max_cleanup=100000)["data"]
        self.assertGreaterEqual(data["orphaned_amendments"]["found"], 1)
        mine = next(
            (
                it
                for it in data["processed_items"]
                if it.get("type") == "orphaned_amendment" and it.get("name") == amendment_name
            ),
            None,
        )
        self.assertIsNotNone(mine, "our orphaned amendment should be processed")
        self.assertEqual(mine["action"], "would_delete")
        self.assertEqual(mine["amendment_type"], "Fee Change")
        # Dry run must not delete it.
        self.assertTrue(frappe.db.exists("Contribution Amendment Request", amendment_name))

    # ------------------------------------------------------------------
    # bulk_generate_dues_invoices - custom DocType filter merge branch
    # ------------------------------------------------------------------
    def test_bulk_generate_custom_field_filter_narrows_results(self):
        """A non-control filter key (billing_frequency) is merged into the SQL
        WHERE clause (invoice_management.py:88-89). An Annual-only filter must
        exclude our Monthly schedule from schedules_found's matched set."""
        mt = self._make_membership_type()
        member = self._make_member()
        ds = self._make_dues_schedule(
            member, mt, status="Active", auto_generate=1, next_invoice_date=today()
        )  # billing_frequency = Monthly
        result = im.bulk_generate_dues_invoices(
            filter_criteria={"billing_frequency": "Annual"}, dry_run=True, max_invoices=100000
        )
        self.assertTrue(result["success"])
        data = result["data"]
        # Our Monthly schedule must NOT be among processed schedules under an Annual filter.
        names = {p.get("schedule") for p in data["processed_schedules"]}
        self.assertNotIn(ds.name, names)
        self.assertEqual(data["filter_criteria"], {"billing_frequency": "Annual"})

    # ------------------------------------------------------------------
    # Permission guards — cleanup_* endpoints reject non-admin callers.
    #
    # These three cleanup endpoints are decorated @development_only_api (allowed
    # here because setUp forces developer_mode=1), which — unlike @critical_api /
    # @high_security_api — does NOT gate on a security level, so a non-admin
    # caller reaches the endpoint body and hits its internal role guard:
    #     user == Administrator OR System Manager OR Verenigingen Administrator
    # A fresh User has neither role, so each endpoint must frappe.throw before
    # doing any work.
    # ------------------------------------------------------------------
    def test_cleanup_schedules_denied_for_non_admin(self):
        email = self._make_limited_user()
        with self.set_user(email):
            # critical_api (#3086) refuses a profile-less user at the gate, before the
            # in-function role check (which test_admin_cleanup_tools_prod_3086 covers).
            with self.assertRaises(frappe.PermissionError) as cm:
                im.cleanup_orphaned_schedules(dry_run=True)
        self.assertIn("Access denied. Required: critical", str(cm.exception))

    def test_cleanup_member_references_denied_for_non_admin(self):
        email = self._make_limited_user()
        with self.set_user(email):
            with self.assertRaises(frappe.ValidationError) as cm:
                im.cleanup_orphaned_member_references(dry_run=True)
        self.assertIn("Insufficient permissions for member reference cleanup", str(cm.exception))

    def test_cleanup_membership_data_denied_for_non_admin(self):
        email = self._make_limited_user()
        with self.set_user(email):
            # critical_api (#3086) refuses a profile-less user at the gate, before the
            # in-function role check (which test_admin_cleanup_tools_prod_3086 covers).
            with self.assertRaises(frappe.PermissionError) as cm:
                im.cleanup_orphaned_membership_data(dry_run=True)
        self.assertIn("Access denied. Required: critical", str(cm.exception))
