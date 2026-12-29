# -*- coding: utf-8 -*-
"""
Integration tests for verenigingen/services/billing/dues_schedule_auto_creator.py

Covers:
  - pure helpers: _get_template_dues_rate,
    _validate_final_dues_rate, _get_validated_dues_rate
  - core logic: _auto_create_missing_dues_schedules_impl,
    _process_dues_schedule_retry_queue (deprecated no-op),
    _create_max_retry_alert (deprecated no-op)
  - whitelisted endpoints: preview_missing_dues_schedules,
    auto_create_missing_dues_schedules(_enhanced), run_auto_creation_manually,
    get_members_without_dues_schedules, get_dues_schedule_retry_queue_status,
    clear_dues_schedule_retry_queue, manually_process_retry_queue,
    create_dues_schedules_for_members

RETURN SHAPE NOTE:
    When the @frappe.whitelist() + security-framework decorated functions are
    invoked directly as module functions (i.e. NOT over an HTTP request), the
    security framework returns the RAW value the inner function produced (a list
    or a plain dict like {"total_members", "created_count", ...}), NOT a
    serialized {"success", "data"} envelope. Tests therefore assert against the
    raw dict/list shape.

ISOLATION:
    The auto-creator COMMITS created schedules and member-field updates (escaping
    FrappeTestCase rollback). There is also pre-existing site data with members
    lacking schedules. Every test creates fixtures with UNIQUE names, tracks them,
    force-deletes them in tearDown, and scopes EVERY assertion to its own created
    members (never to pre-existing site data).

EMAIL BOUNDARY:
    The *_summary_email functions deliver via the EmailService/frappe boundary.
    Tests assert the auto-creator aggregates/returns correctly and (where the
    function is exercised) that it does not raise; real SMTP delivery is not
    asserted.
"""

import unittest

import frappe
from frappe.utils import add_days, add_months, get_datetime, getdate, today
from freezegun import freeze_time

from verenigingen.services.billing import dues_schedule_auto_creator as dsac
from verenigingen.services.billing.billing_period_calculator import calculate_next_invoice_date
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestDuesScheduleAutoCreator(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        # (doctype, name) pairs that must be force-deleted in tearDown because the
        # code-under-test commits (escaping the test transaction rollback).
        self._committed_docs = []

    def tearDown(self):
        # Delete dues schedules first (children of member/membership), then
        # memberships, then membership types / members. We sort by a rough
        # priority so links resolve cleanly; ignore already-deleted rows.
        order = {
            "Membership Dues Schedule": 0,
            "Membership": 1,
            "Member": 2,
            "Membership Type": 3,
        }
        for doctype, name in sorted(self._committed_docs, key=lambda dn: order.get(dn[0], 9)):
            if frappe.db.exists(doctype, name):
                try:
                    frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
                except Exception:
                    pass
        frappe.db.commit()
        super().tearDown()

    # ------------------------------------------------------------------
    # Fixture helpers (allowed to use ignore_permissions / set_value)
    # ------------------------------------------------------------------
    def _as_admin(self):
        frappe.set_user("Administrator")

    def _make_membership_type(
        self, minimum_amount=12.0, with_template=True, billing_period=None, billing_period_in_months=None
    ):
        """Create an active Membership Type. By default its after_insert hook
        auto-creates a dues-schedule template aligned to minimum_amount."""
        # Own the shipped profile or skip; never adopt whichever Role Profile exists (#3318).
        role_profile = frappe.db.get_value("Role Profile", "Verenigingen Member", "name")
        if not role_profile:
            raise unittest.SkipTest("Role Profile 'Verenigingen Member' (shipped fixture) is missing")
        mt = frappe.new_doc("Membership Type")
        mt.membership_type_name = f"DSAC-Type-{frappe.generate_hash(length=8)}"
        mt.description = "Dues auto-creator test type"
        mt.is_active = 1
        mt.contribution_mode = "Fixed Amount"
        mt.minimum_amount = minimum_amount
        mt.role_profile = role_profile
        if billing_period:
            mt.billing_period = billing_period
            mt.billing_period_in_months = billing_period_in_months
        mt.save()
        self._committed_docs.append(("Membership Type", mt.name))

        # Align the auto-created template rate to the type minimum so downstream
        # schedules validate (mirrors the factory's behaviour).
        template = frappe.db.get_value(
            "Membership Dues Schedule",
            {"is_template": 1, "membership_type": mt.name},
            "name",
        )
        if template:
            self._committed_docs.append(("Membership Dues Schedule", template))
            tdoc = frappe.get_doc("Membership Dues Schedule", template)
            tdoc.suggested_amount = minimum_amount
            tdoc.dues_rate = minimum_amount
            tdoc.minimum_amount = minimum_amount * 0.5
            tdoc.currency = "EUR"
            tdoc.save(ignore_permissions=True)
        if not with_template:
            frappe.db.set_value("Membership Type", mt.name, "dues_schedule_template", None)
            mt.reload()
        frappe.db.commit()
        return mt

    def _make_member(self):
        member = frappe.new_doc("Member")
        member.first_name = "DsacTest"
        member.last_name = f"M{frappe.generate_hash(length=6)}"
        member.email = f"dsac.{frappe.generate_hash(length=8)}@example.com"
        member.member_since = today()
        member.birth_date = "1990-01-01"
        member.address_line1 = "1 Dues Street"
        member.postal_code = "1234AB"
        member.city = "Amsterdam"
        member.country = "Netherlands"
        member.save()
        # The endpoints under test call frappe.db.commit() internally, which ends
        # the surrounding transaction. Commit fixtures so they remain visible
        # across those internal commits (they are force-deleted in tearDown).
        frappe.db.commit()
        self._committed_docs.append(("Member", member.name))
        return member

    def _make_membership_without_schedule(self, member, membership_type, allow_multiple=False):
        """Create + submit a Membership but SKIP the auto dues-schedule creation,
        producing exactly the "missing schedule" state the auto-creator fixes.

        allow_multiple=True bypasses Membership.validate_existing_memberships()
        the same way the whitelisted `allow_multiple_memberships` server action
        does, for building the two-Active-memberships fixture #663 is about.
        """
        original_flag = frappe.flags.get("allow_multiple_memberships")
        frappe.flags.allow_multiple_memberships = allow_multiple
        try:
            membership = frappe.new_doc("Membership")
            membership.member = member.name
            membership.membership_type = membership_type.name
            membership.start_date = today()
            membership.status = "Active"
            membership.flags.skip_dues_schedule_creation = True
            membership.insert(ignore_permissions=True)
            self._committed_docs.append(("Membership", membership.name))
            membership.flags.skip_dues_schedule_creation = True
            membership.submit()
        finally:
            frappe.flags.allow_multiple_memberships = original_flag
        # Defensive: cancel any schedule that may have slipped through so the
        # member is genuinely "missing" an active schedule.
        self._deactivate_schedules(member.name)
        frappe.db.commit()
        return membership

    def _make_second_active_membership_without_schedule(self, member, membership_type):
        """Give `member` a SECOND Active, submitted Membership (no dues schedule
        creation). See _make_membership_without_schedule(allow_multiple=True) --
        this reproduces the exact row-grain hazard #663 is about: two Active
        `tabMembership` rows for one member, neither carrying a dues schedule.
        """
        return self._make_membership_without_schedule(member, membership_type, allow_multiple=True)

    def _deactivate_schedules(self, member_name):
        for name in frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member_name, "is_template": 0, "status": "Active"},
            pluck="name",
        ):
            frappe.db.set_value("Membership Dues Schedule", name, "status", "Cancelled")
            self._committed_docs.append(("Membership Dues Schedule", name))

    def _track_created_schedules_for(self, member_name):
        for name in frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member_name, "is_template": 0},
            pluck="name",
        ):
            self._committed_docs.append(("Membership Dues Schedule", name))

    def _schedule_for(self, member_name):
        rows = frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member_name, "is_template": 0, "status": "Active"},
            fields=["name", "dues_rate", "billing_frequency", "next_invoice_date"],
        )
        return rows[0] if rows else None

    # ==================================================================
    # Next invoice date: the creators use the ONE canonical calculator
    # ==================================================================
    def test_the_private_next_date_copy_is_gone(self):
        self.assertFalse(hasattr(dsac, "_calculate_next_invoice_date"))

    def test_every_declared_frequency_is_accepted_by_the_canonical_calculator(self):
        """Read the options off the SCHEMA, so a frequency added to the Select later cannot
        be missing from the calculator without this failing (Weekly once sat in that hole)."""
        options = frappe.get_meta("Membership Dues Schedule").get_field("billing_frequency").options
        declared = [o.strip() for o in (options or "").split("\n") if o.strip()]
        self.assertIn("Semi-Annual", declared, "billing_frequency Select is not shaped as expected")
        monthly = add_months(getdate("2025-01-15"), 1)
        for freq in declared:
            got = calculate_next_invoice_date(freq, "2025-01-15", 1, "Months")  # raises if unknown
            if freq not in ("Monthly", "Custom"):
                self.assertNotEqual(got, monthly, f"{freq!r} is offered by the Select but bills monthly")

    # ==================================================================
    # Pure helper: _get_template_dues_rate
    # ==================================================================
    def test_template_dues_rate_prefers_suggested_amount(self):
        mt = self._make_membership_type(minimum_amount=20.0)
        template = frappe.get_doc("Membership Dues Schedule", mt.dues_schedule_template)
        rate = dsac._get_template_dues_rate(template)
        self.assertEqual(rate, 20.0)

    def test_template_dues_rate_falls_back_to_dues_rate(self):
        mt = self._make_membership_type(minimum_amount=15.0)
        template = frappe.get_doc("Membership Dues Schedule", mt.dues_schedule_template)
        template.suggested_amount = 0
        template.dues_rate = 7.5
        rate = dsac._get_template_dues_rate(template)
        self.assertEqual(rate, 7.5)

    def test_template_dues_rate_raises_when_unconfigured(self):
        mt = self._make_membership_type(minimum_amount=15.0)
        template = frappe.get_doc("Membership Dues Schedule", mt.dues_schedule_template)
        template.suggested_amount = 0
        template.dues_rate = 0
        with self.assertRaises(ValueError):
            dsac._get_template_dues_rate(template)

    # ==================================================================
    # Pure helper: _validate_final_dues_rate
    # ==================================================================
    def test_validate_final_rate_returns_positive_template_rate(self):
        mt = self._make_membership_type(minimum_amount=5.0)
        self.assertEqual(dsac._validate_final_dues_rate(25.0, mt), 25.0)

    def test_validate_final_rate_falls_back_to_minimum_amount(self):
        mt = self._make_membership_type(minimum_amount=18.0)
        # template rate 0 -> fall back to membership type minimum_amount
        self.assertEqual(dsac._validate_final_dues_rate(0, mt), 18.0)

    def test_validate_final_rate_raises_when_no_valid_rate(self):
        mt = self._make_membership_type(minimum_amount=18.0)
        frappe.db.set_value("Membership Type", mt.name, "minimum_amount", 0)
        mt.reload()
        with self.assertRaises(ValueError):
            dsac._validate_final_dues_rate(0, mt)

    # ==================================================================
    # #452: _make_membership_without_schedule's insert() -> submit() pair
    # must survive a whole-second `now()` landing on the insert.
    # ==================================================================
    def test_membership_insert_then_submit_survives_whole_second_now(self):
        """Regression for #452: this class's own
        `_make_membership_without_schedule` does `membership.insert()` then
        `membership.submit()` with nothing but a Python attribute set in
        between -- exactly the sequence #452's CI traceback shows dying
        with `TimestampMismatchError`:

            MEMB-26-08-0032 (Membership) has been modified after you have
            opened it (2026-08-21 15:10:51, 2026-08-21 15:10:51.005554)

        #609 (found six days after #452 was filed, fixed 2026-09-02)
        explains that signature exactly: if `frappe.utils.now()` lands on a
        whole second during `insert()` (microsecond == 0), the value
        round-trips through the DB and back as a `datetime` whose `str()`
        drops the trailing '.000000' -- so `submit()`'s `check_if_latest()`
        later compares a DB-read string with no fraction against an
        in-memory string that still has one, and raises purely from that
        formatting mismatch, not a real concurrent write. Neither of #609's
        two mitigations (the production `doc_events["*"]["on_change"]`
        hook, nor this harness's own `db_insert` patch -- see
        `EnhancedTestCase._install_insert_capture`) existed when #452 was
        filed; both cover the general case now (see
        `verenigingen/tests/test_timestamp_normalization_609.py` and its
        harness-fidelity sibling). This test pins it for the Membership
        insert()->submit() shape specifically, rather than relying on
        those generic ToDo-doctype tests to stand in for it.
        """
        mt = self._make_membership_type(minimum_amount=22.0)
        member = self._make_member()

        with freeze_time("2026-08-21 15:10:51"):
            membership = frappe.new_doc("Membership")
            membership.member = member.name
            membership.membership_type = mt.name
            membership.start_date = today()
            membership.status = "Active"
            membership.flags.skip_dues_schedule_creation = True
            membership.insert(ignore_permissions=True)
        self._committed_docs.append(("Membership", membership.name))

        # Pin the invariant that actually makes check_if_latest safe here:
        # the in-memory `modified` string and the stored one must be IDENTICAL.
        #
        # Two weaker assertions were tried and rejected, both measured:
        #   * `assertFalse(str(modified).endswith(".000000"))` passes VACUOUSLY --
        #     under this freeze_time the value reads back as '...51' with no
        #     fraction at all, which satisfies it while being the bug shape.
        #   * `assertNotEqual(get_datetime(modified).microsecond, 0)` FAILS here,
        #     and could never have worked. Under a frozen whole-second clock the
        #     INSTANT has microsecond == 0, so `get_datetime()` parses both the
        #     suffixed ('...51.000000') and the stripped ('...51') form to the
        #     same value -- the assertion inspects a property of the timestamp,
        #     not of the normalisation, so it fails identically whether or not
        #     any mitigation ran.
        #
        #     An earlier version of this comment said "#609's normaliser does NOT
        #     fire on this path". That was WRONG, and it would have told the next
        #     reader the production hook is inert for Membership. Measured by
        #     instrumenting `normalize_whole_second_timestamps` and running this
        #     very test: it IS invoked -- and reports `touched=[]`, because
        #     EnhancedTestCase's `db_insert` patch runs earlier in insert()'s call
        #     graph (at the physical write, before run_post_save_methods() fires
        #     on_change) and has already stripped the suffix. The hook fires and
        #     finds nothing to do. So inside this test only the HARNESS mitigation
        #     is exercised end to end; the production one is present but idle.
        db_modified = frappe.db.get_value("Membership", membership.name, "modified")
        self.assertEqual(
            str(membership.modified),
            str(db_modified),
            "in-memory and stored `modified` disagree, so submit()'s check_if_latest "
            "compares mismatched string forms -- the #609 shape, reachable again",
        )

        membership.flags.skip_dues_schedule_creation = True
        membership.submit()  # must NOT raise TimestampMismatchError

    # ==================================================================
    # Pure helper: _get_validated_dues_rate (preview path, swallows errors -> 0)
    # ==================================================================
    def test_validated_dues_rate_for_member_with_membership(self):
        mt = self._make_membership_type(minimum_amount=22.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)
        # The function receives a row-like object exposing .member_name (the SQL
        # aliases m.member AS member_name).
        row = frappe._dict({"member_name": member.name})
        self.assertEqual(dsac._get_validated_dues_rate(row), 22.0)

    def test_validated_dues_rate_returns_zero_when_no_membership(self):
        member = self._make_member()  # member with NO membership
        row = frappe._dict({"member_name": member.name})
        self.assertEqual(dsac._get_validated_dues_rate(row), 0)

    # ==================================================================
    # preview_missing_dues_schedules (whitelisted, returns list, LIMIT 10)
    # ==================================================================
    def test_preview_lists_my_missing_member(self):
        mt = self._make_membership_type(minimum_amount=14.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)

        self._as_admin()
        rows = dsac.preview_missing_dues_schedules()
        self.assertIsInstance(rows, list)
        # It is a LIMIT-10 preview; we cannot guarantee our member appears if the
        # site already has >10 missing members. Assert shape instead, and that
        # every returned row has the documented columns.
        for r in rows:
            for key in ("membership_name", "member_name", "membership_type", "full_name"):
                self.assertIn(key, r)

    # ==================================================================
    # Row grain (#663): a member with TWO Active memberships must be
    # processed/listed ONCE, not once per Active Membership row.
    # ==================================================================
    def _assert_two_active_memberships(self, member):
        """Precondition guard for the fixtures below: the hazard #663 is about
        only exists if the member genuinely holds two Active, submitted
        Memberships. Without this, a future change that leaves the second
        membership at some OTHER status would make every test below pass
        while covering nothing."""
        self.assertEqual(
            frappe.db.count("Membership", {"member": member.name, "status": "Active", "docstatus": 1}),
            2,
            "fixture must produce exactly two Active, submitted Memberships",
        )

    def test_enhanced_preview_lists_member_with_two_active_memberships_once(self):
        mt = self._make_membership_type(minimum_amount=30.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)
        self._make_second_active_membership_without_schedule(member, mt)
        self._assert_two_active_memberships(member)

        self._as_admin()
        result = dsac.auto_create_missing_dues_schedules_enhanced(preview_mode=True, send_emails=False)
        mine = [s for s in result["created_schedules"] if s["member"] == member.name]
        self.assertEqual(
            len(mine),
            1,
            "member has two Active memberships but no dues schedule; the "
            "preview must list them once, not once per Active membership",
        )

    def test_enhanced_creation_with_two_active_memberships_creates_one_schedule(self):
        mt = self._make_membership_type(minimum_amount=30.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)
        self._make_second_active_membership_without_schedule(member, mt)
        self._assert_two_active_memberships(member)

        self._as_admin()
        result = dsac.auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=False)
        self._track_created_schedules_for(member.name)

        created_for_member = [s for s in result["created_schedules"] if s["member"] == member.name]
        self.assertEqual(len(created_for_member), 1)
        # The regression guard: a second insert attempt against the same member
        # must NOT surface an "already has an active dues schedule" error --
        # that error is the symptom of the pre-fix row-grain bug (one row per
        # Active Membership feeding the create loop twice for one member).
        self.assertFalse(
            any(member.name in e for e in result["errors"]),
            f"unexpected error for {member.name}: {result['errors']}",
        )
        # Belt-and-braces DB-state check against duplicate billing: even if the
        # loop above were reintroduced, only one Active schedule may exist.
        active = frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member.name, "is_template": 0, "status": "Active"},
        )
        self.assertEqual(len(active), 1)

    def test_get_members_without_schedules_lists_member_with_two_active_memberships_once(self):
        mt = self._make_membership_type(minimum_amount=30.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)
        self._make_second_active_membership_without_schedule(member, mt)
        self._assert_two_active_memberships(member)

        self._as_admin()
        rows = dsac.get_members_without_dues_schedules()
        mine = [r for r in rows if r["name"] == member.name]
        self.assertEqual(
            len(mine),
            1,
            "member has two Active memberships but no dues schedule; the report "
            "must list them once, not once per Active membership",
        )

    def test_preview_missing_dues_schedules_never_repeats_a_member(self):
        """`preview_missing_dues_schedules` (the LIMIT-10 admin-page preview, a
        DIFFERENT function/query than auto_create_missing_dues_schedules_enhanced
        above) has its own copy of the #663 row-grain fix. The LIMIT makes "our
        member is in the slice" non-deterministic in general, but the query now
        orders by creation DESC, so a member created just now should surface
        near the top -- and the invariant this asserts (no member repeated) must
        hold regardless of which members made the cut."""
        mt = self._make_membership_type(minimum_amount=30.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)
        self._make_second_active_membership_without_schedule(member, mt)
        self._assert_two_active_memberships(member)

        self._as_admin()
        rows = dsac.preview_missing_dues_schedules()
        names = [r["member_name"] for r in rows]
        self.assertEqual(
            len(names),
            len(set(names)),
            "preview_missing_dues_schedules must return at most one row per member",
        )
        # The ORDER BY creation DESC means our just-created member should be at
        # or near the front of the LIMIT-10 slice, so this also has a real
        # chance of catching a regression directly rather than only via the
        # general no-duplicates invariant above.
        mine = [n for n in names if n == member.name]
        self.assertLessEqual(len(mine), 1)

    def test_enhanced_warns_when_active_memberships_have_different_types(self):
        """A member's two Active memberships may carry DIFFERENT membership
        types; the ranked query silently picks one (the most recently created),
        so the discarded alternative's different type/rate must be surfaced as
        a warning rather than disappearing without a trace."""
        mt_a = self._make_membership_type(minimum_amount=20.0)
        mt_b = self._make_membership_type(minimum_amount=45.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt_a)
        self._make_membership_without_schedule(member, mt_b, allow_multiple=True)
        self._assert_two_active_memberships(member)

        self._as_admin()
        result = dsac.auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=False)
        self._track_created_schedules_for(member.name)

        warnings = result.get("warnings", [])
        self.assertTrue(
            any(member.name in w for w in warnings),
            f"expected an ambiguous-membership-type warning for {member.name}, got: {warnings}",
        )
        # Still exactly one schedule created -- the warning is informational,
        # not a refusal to create.
        active = frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member.name, "is_template": 0, "status": "Active"},
        )
        self.assertEqual(len(active), 1)

    # ==================================================================
    # get_members_without_dues_schedules (whitelisted, returns list)
    # ==================================================================
    def test_get_members_without_schedules_includes_mine(self):
        mt = self._make_membership_type(minimum_amount=14.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)

        self._as_admin()
        rows = dsac.get_members_without_dues_schedules()
        self.assertIsInstance(rows, list)
        names = {r["name"] for r in rows}
        self.assertIn(member.name, names)

    def test_get_members_without_schedules_excludes_member_with_schedule(self):
        mt = self._make_membership_type(minimum_amount=14.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)

        # Create the schedule, then the member must no longer appear.
        self._as_admin()
        dsac.create_dues_schedules_for_members(frappe.as_json([member.name]), send_emails=False)
        self._track_created_schedules_for(member.name)

        rows = dsac.get_members_without_dues_schedules()
        names = {r["name"] for r in rows}
        self.assertNotIn(member.name, names)

    # ==================================================================
    # Frequency, interval and first invoice date come from the template (default Monthly)
    # ==================================================================
    def _template_terms(self, membership_type, **terms):
        """Set the type's template terms directly (fixture shortcut: a blank frequency cannot be
        saved through the doctype, which is exactly why the creators must still cope with one)."""
        frappe.db.set_value("Membership Dues Schedule", membership_type.dues_schedule_template, terms)

    def _created_schedule(self, member):
        self._track_created_schedules_for(member.name)
        schedule = self._schedule_for(member.name)
        self.assertIsNotNone(schedule, f"no schedule was created for {member.name}")
        return frappe.db.get_value(
            "Membership Dues Schedule",
            schedule["name"],
            [
                "billing_frequency",
                "custom_frequency_number",
                "custom_frequency_unit",
                "next_invoice_date",
                "dues_rate",
            ],
            as_dict=True,
        )

    def _selective_create(self, **terms):
        mt = self._make_membership_type(minimum_amount=21.0)
        if terms:
            self._template_terms(mt, **terms)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)
        self._as_admin()
        result = dsac.create_dues_schedules_for_members(frappe.as_json([member.name]), send_emails=False)
        self.assertEqual(result["errors"], [], result)
        return self._created_schedule(member)

    def test_selective_creator_follows_the_template_frequency(self):
        for frequency in ("Annual", "Quarterly", "Weekly"):
            with self.subTest(frequency=frequency):
                created = self._selective_create(billing_frequency=frequency)
                self.assertEqual(created.billing_frequency, frequency, "it used to be Monthly for all")
                self.assertEqual(getdate(created.next_invoice_date), calculate_next_invoice_date(frequency))

    def test_selective_creator_copies_a_custom_template_interval(self):
        created = self._selective_create(
            billing_frequency="Custom", custom_frequency_number=3, custom_frequency_unit="Weeks"
        )
        self.assertEqual(
            (created.billing_frequency, created.custom_frequency_number, created.custom_frequency_unit),
            ("Custom", 3, "Weeks"),
        )
        self.assertEqual(getdate(created.next_invoice_date), add_days(getdate(today()), 21))

    def test_selective_creator_defaults_to_monthly_when_the_template_names_no_frequency(self):
        for blank in ("", "  ", None):
            with self.subTest(blank=blank):
                created = self._selective_create(billing_frequency=blank)
                self.assertEqual(created.billing_frequency, "Monthly")
                self.assertEqual(getdate(created.next_invoice_date), add_months(getdate(today()), 1))

    def test_bulk_creator_copies_a_custom_template_interval(self):
        """Red before: the Custom schedule was created without its number and unit and was
        refused by the schedule's own validation, so the member stayed without a schedule."""
        mt = self._make_membership_type(minimum_amount=21.0)
        self._template_terms(
            mt, billing_frequency="Custom", custom_frequency_number=3, custom_frequency_unit="Weeks"
        )
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)
        self._as_admin()

        result = dsac.auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=False)

        mine = [e for e in result["errors"] if member.name in e]
        self.assertEqual(mine, [], result["errors"])
        created = self._created_schedule(member)
        self.assertEqual(
            (created.billing_frequency, created.custom_frequency_number, created.custom_frequency_unit),
            ("Custom", 3, "Weeks"),
        )
        self.assertEqual(getdate(created.next_invoice_date), add_days(getdate(today()), 21))

    def test_bulk_creator_defaults_to_monthly_when_the_template_names_no_frequency(self):
        mt = self._make_membership_type(minimum_amount=21.0)
        self._template_terms(mt, billing_frequency="")
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)
        self._as_admin()

        dsac.auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=False)

        created = self._created_schedule(member)
        self.assertEqual(created.billing_frequency, "Monthly")
        self.assertEqual(getdate(created.next_invoice_date), add_months(getdate(today()), 1))

    # ==================================================================
    # auto_create_missing_dues_schedules_enhanced - preview mode
    # ==================================================================
    # ------------------------------------------------------------------
    # a Membership Type that names a billing_period, with no template frequency
    # ------------------------------------------------------------------
    def _type_without_template_frequency(
        self, billing_period, billing_period_in_months=None, minimum_amount=60.0
    ):
        mt = self._make_membership_type(minimum_amount=minimum_amount)
        self._template_terms(mt, billing_frequency="")
        frappe.db.set_value(
            "Membership Type",
            mt.name,
            {"billing_period": billing_period, "billing_period_in_months": billing_period_in_months or 0},
        )
        return mt

    def _type_without_template(self, billing_period, billing_period_in_months=None):
        """A type with no template: its rate is the type's own minimum, priced for its period."""
        mt = self._make_membership_type(minimum_amount=60.0, with_template=False)
        frappe.db.set_value(
            "Membership Type",
            mt.name,
            {"billing_period": billing_period, "billing_period_in_months": billing_period_in_months or 0},
        )
        return mt

    def _create_for(self, mt, route):
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)
        self._as_admin()
        if route == "selective":
            result = dsac.create_dues_schedules_for_members(frappe.as_json([member.name]), send_emails=False)
        else:
            result = dsac.auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=False)
        self.assertEqual([e for e in result["errors"] if member.name in e], [], result["errors"])
        return self._created_schedule(member)

    def test_a_blank_template_frequency_keeps_the_templates_rate_per_month_whatever_the_type_bills(self):
        """The rate comes from the template, so its period must not come from the type: a template
        rate of 30 under a Quarterly type was 120 a year here and 360 on develop (Monthly).
        Red before: the type's period was used next to the template's rate."""
        for type_period in ("Quarterly", "Annual", "Weekly"):
            for route in ("selective", "bulk"):
                with self.subTest(type_period=type_period, route=route):
                    mt = self._type_without_template_frequency(type_period, minimum_amount=30.0)
                    created = self._create_for(mt, route)
                    self.assertEqual(created.dues_rate, 30.0)
                    self.assertEqual(created.billing_frequency, "Monthly")
                    self.assertEqual(created.dues_rate * 12, 360.0, "the amount per year develop charges")

    def test_the_types_period_is_used_when_no_template_supplies_the_rate(self):
        """Control with a real row for an 'always Monthly' wrong fix to find: with no template the rate
        is the type's own minimum, which is priced for the type's period."""
        for type_period, per_year in (("Quarterly", 120.0), ("Annual", 30.0)):
            for route in ("selective", "bulk"):
                with self.subTest(type_period=type_period, route=route):
                    mt = self._make_membership_type(minimum_amount=30.0, with_template=False)
                    frappe.db.set_value("Membership Type", mt.name, "billing_period", type_period)
                    created = self._create_for(mt, route)
                    self.assertEqual(created.dues_rate, 30.0)
                    self.assertEqual(created.billing_frequency, type_period)
                    periods = {"Quarterly": 4, "Annual": 1}[type_period]
                    self.assertEqual(created.dues_rate * periods, per_year)

    def test_an_annual_type_with_no_template_is_not_billed_per_month(self):
        """Red before: both creators looked only at the template and billed 60 per MONTH."""
        mt = self._type_without_template("Annual")
        for route in ("selective", "bulk"):
            with self.subTest(route=route):
                created = self._create_for(mt, route)
                self.assertEqual(created.billing_frequency, "Annual")
                self.assertEqual(getdate(created.next_invoice_date), calculate_next_invoice_date("Annual"))

    def test_a_custom_type_period_supplies_the_number_and_unit(self):
        mt = self._type_without_template("Custom", 2)
        for route in ("selective", "bulk"):
            with self.subTest(route=route):
                created = self._create_for(mt, route)
                self.assertEqual(
                    (
                        created.billing_frequency,
                        created.custom_frequency_number,
                        created.custom_frequency_unit,
                    ),
                    ("Custom", 2, "Months"),
                )

    def test_the_templates_own_frequency_wins_over_the_type(self):
        """Control: the type says Annual, the template says Quarterly; Quarterly it is."""
        mt = self._type_without_template_frequency("Annual")
        self._template_terms(mt, billing_frequency="Quarterly")
        self.assertEqual(self._create_for(mt, "selective").billing_frequency, "Quarterly")

    def test_a_type_that_names_no_period_still_gives_monthly(self):
        """Control: a type with an empty period has no running period, so the Monthly default applies.

        Was a Lifetime type; a Lifetime membership gets no schedule at all now (#4450), so the creators
        skip it and there is nothing to be Monthly. Evidence: with Lifetime, _create_for returns no
        schedule (the selective route reports the member as skipped)."""
        mt = self._type_without_template("")
        self.assertEqual(self._create_for(mt, "selective").billing_frequency, "Monthly")

    def test_the_preview_follows_the_type_like_creation_does(self):
        mt = self._type_without_template("Annual")
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)
        self._as_admin()
        result = dsac.auto_create_missing_dues_schedules_enhanced(preview_mode=True, send_emails=False)
        mine = [s for s in result["created_schedules"] if s["member"] == member.name]
        self.assertEqual([s["billing_frequency"] for s in mine], ["Annual"])

    # ------------------------------------------------------------------
    # the template builders that write an explicit Annual
    # ------------------------------------------------------------------
    def test_the_auto_created_template_is_the_same_whatever_period_the_type_names(self):
        """The template builders keep their own Annual frequency next to their fixed suggested amount
        (see the blank-frequency module for the amount): a per-period frequency there would change what
        people pay."""
        for period in (None, "Daily", "Monthly", "Quarterly", "Biannual", "Annual"):
            with self.subTest(billing_period=period):
                mt = self._make_membership_type(billing_period=period)
                template = frappe.db.get_value(
                    "Membership Dues Schedule",
                    {"is_template": 1, "membership_type": mt.name},
                    ["billing_frequency"],
                    as_dict=True,
                )
                self.assertEqual(template.billing_frequency, "Annual")

    def test_enhanced_preview_mode_does_not_create(self):
        mt = self._make_membership_type(minimum_amount=33.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)

        self._as_admin()
        result = dsac.auto_create_missing_dues_schedules_enhanced(preview_mode=True, send_emails=False)
        self.assertTrue(result["preview_mode"])
        self.assertEqual(result["created_count"], 0)
        # No active schedule should have been created for our member.
        self.assertIsNone(self._schedule_for(member.name))
        # Our member appears in the preview payload with the validated rate.
        mine = [s for s in result["created_schedules"] if s["member"] == member.name]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["dues_rate"], 33.0)
        # The preview says what creation would do: the type's template names the frequency.
        template_frequency = frappe.db.get_value(
            "Membership Dues Schedule", mt.dues_schedule_template, "billing_frequency"
        )
        self.assertTrue(template_frequency)
        self.assertEqual(mine[0]["billing_frequency"], template_frequency)

    # ==================================================================
    # auto_create_missing_dues_schedules_enhanced - real creation
    # ==================================================================
    def test_enhanced_creates_schedule_with_correct_rate_and_date(self):
        mt = self._make_membership_type(minimum_amount=27.5)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)

        self._as_admin()
        result = dsac.auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=False)
        self._track_created_schedules_for(member.name)

        self.assertGreaterEqual(result["created_count"], 1)
        # Real DB state: an Active schedule now exists for our member.
        sched = self._schedule_for(member.name)
        self.assertIsNotNone(sched)
        self.assertEqual(sched["dues_rate"], 27.5)
        # The enhanced path inherits billing_frequency from the membership type's
        # dues-schedule template (whatever the template was created with).
        template_freq = frappe.db.get_value(
            "Membership Dues Schedule", mt.dues_schedule_template, "billing_frequency"
        )
        self.assertEqual(sched["billing_frequency"], template_freq)
        self.assertEqual(
            getdate(sched["next_invoice_date"]),
            getdate(calculate_next_invoice_date(template_freq)),
        )
        # Currency is populated (mandatory field) and is EUR for the association.
        self.assertEqual(
            frappe.db.get_value("Membership Dues Schedule", sched["name"], "currency"),
            "EUR",
        )

        # Member fields are synced.
        member.reload()
        self.assertEqual(member.current_dues_schedule, sched["name"])
        self.assertEqual(member.dues_rate, 27.5)

        # fee_change_history got a "Schedule Created" entry for this schedule.
        history_types = [h.change_type for h in member.fee_change_history]
        self.assertIn("Schedule Created", history_types)

    def test_enhanced_idempotent_second_run_creates_nothing_new(self):
        mt = self._make_membership_type(minimum_amount=19.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)

        self._as_admin()
        dsac.auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=False)
        self._track_created_schedules_for(member.name)
        first = self._schedule_for(member.name)
        self.assertIsNotNone(first)

        # Second run: member now has an active schedule, so must not appear/recreate.
        result2 = dsac.auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=False)
        created_members = {s["member"] for s in result2["created_schedules"]}
        self.assertNotIn(member.name, created_members)
        active = frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member.name, "is_template": 0, "status": "Active"},
        )
        self.assertEqual(len(active), 1)

    # ==================================================================
    # auto_create_missing_dues_schedules (thin wrapper)
    # ==================================================================
    def test_wrapper_delegates_to_enhanced_preview(self):
        self._as_admin()
        result = dsac.auto_create_missing_dues_schedules(preview_mode=True, send_emails=False)
        self.assertIn("total_members", result)
        self.assertIn("preview_mode", result)
        self.assertTrue(result["preview_mode"])

    # ==================================================================
    # run_auto_creation_manually
    # ==================================================================
    def test_run_auto_creation_manually_returns_result_dict(self):
        mt = self._make_membership_type(minimum_amount=16.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)

        self._as_admin()
        result = dsac.run_auto_creation_manually()
        self._track_created_schedules_for(member.name)
        self.assertIn("created_count", result)
        self.assertIn("total_members", result)
        # Our member should have an active schedule now.
        self.assertIsNotNone(self._schedule_for(member.name))

    # ==================================================================
    # create_dues_schedules_for_members
    # ==================================================================
    def test_create_for_members_creates_schedule(self):
        mt = self._make_membership_type(minimum_amount=21.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)

        self._as_admin()
        result = dsac.create_dues_schedules_for_members(frappe.as_json([member.name]), send_emails=False)
        self._track_created_schedules_for(member.name)
        self.assertEqual(result["total_members"], 1)
        self.assertEqual(result["created_count"], 1)
        self.assertEqual(result["error_count"], 0)
        sched = self._schedule_for(member.name)
        self.assertIsNotNone(sched)
        self.assertEqual(sched["dues_rate"], 21.0)
        self.assertEqual(result["created_schedules"][0]["member"], member.name)

    def test_create_for_members_accepts_list_argument(self):
        mt = self._make_membership_type(minimum_amount=13.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)

        self._as_admin()
        # Pass a real list (not a JSON string) to cover the non-str branch.
        result = dsac.create_dues_schedules_for_members([member.name], send_emails=False)
        self._track_created_schedules_for(member.name)
        self.assertEqual(result["created_count"], 1)

    def test_create_for_members_errors_on_member_without_membership(self):
        member = self._make_member()  # NO active membership

        self._as_admin()
        result = dsac.create_dues_schedules_for_members(frappe.as_json([member.name]), send_emails=False)
        self.assertEqual(result["created_count"], 0)
        self.assertEqual(result["error_count"], 1)
        self.assertTrue(any("No active membership" in e for e in result["errors"]))

    # ==================================================================
    # Impl / scheduled wrapper
    # ==================================================================
    def test_impl_returns_aggregate_shape(self):
        mt = self._make_membership_type(minimum_amount=11.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)

        self._as_admin()
        result = dsac._auto_create_missing_dues_schedules_impl()
        self._track_created_schedules_for(member.name)
        for key in ("total_found", "created", "errors"):
            self.assertIn(key, result)
        # Our member got a schedule.
        self.assertIsNotNone(self._schedule_for(member.name))

    # ==================================================================
    # Deprecated no-ops
    # ==================================================================
    def test_process_retry_queue_is_noop(self):
        result = dsac._process_dues_schedule_retry_queue()
        self.assertEqual(result["processed_count"], 0)
        self.assertEqual(result["created_count"], 0)
        self.assertEqual(result["failed_retries"], [])
        self.assertEqual(result["successful_retries"], [])

    def test_create_max_retry_alert_is_noop(self):
        # Returns None and does not raise (deprecated no-op).
        self.assertIsNone(dsac._create_max_retry_alert("Some-Member", {"retry_count": 3}))

    def test_get_retry_queue_status_deprecated(self):
        self._as_admin()
        result = dsac.get_dues_schedule_retry_queue_status()
        self.assertEqual(result["queue_size"], 0)
        self.assertEqual(result["items"], [])
        self.assertIn("deprecated", result["message"].lower())

    def test_clear_retry_queue_deprecated(self):
        self._as_admin()
        result = dsac.clear_dues_schedule_retry_queue()
        self.assertIn("deprecated", result["message"].lower())

    def test_manually_process_retry_queue_deprecated(self):
        self._as_admin()
        result = dsac.manually_process_retry_queue()
        self.assertEqual(result["processed_count"], 0)
        self.assertIn("deprecated", result["message"].lower())

    # ==================================================================
    # Scheduled wrapper (advisory lock)
    # ==================================================================
    def test_scheduled_wrapper_acquires_lock_and_runs(self):
        mt = self._make_membership_type(minimum_amount=12.0)
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)

        self._as_admin()
        result = dsac.auto_create_missing_dues_schedules_scheduled()
        self._track_created_schedules_for(member.name)
        # Returns the impl aggregate shape (not the skipped shape).
        for key in ("total_found", "created", "errors"):
            self.assertIn(key, result)
        self.assertNotIn("skipped", result)
        # Our member got an active schedule.
        self.assertIsNotNone(self._schedule_for(member.name))

    # NOTE: The skip-branch (lock-already-held) of the scheduled wrapper is not
    # unit-tested here because MariaDB GET_LOCK is re-entrant within a single DB
    # connection — holding the lock in the test session does not block the
    # in-process wrapper, so the skip path cannot be exercised deterministically
    # without a second connection. The positive path is covered above.

    # ==================================================================
    # create_dues_schedules_for_members — currency inherited from template
    # ==================================================================
    def test_create_for_members_inherits_template_currency(self):
        mt = self._make_membership_type(minimum_amount=17.0)
        # Give the template a non-default currency and verify it propagates.
        frappe.db.set_value("Membership Dues Schedule", mt.dues_schedule_template, "currency", "USD")
        frappe.db.commit()
        member = self._make_member()
        self._make_membership_without_schedule(member, mt)

        self._as_admin()
        result = dsac.create_dues_schedules_for_members(frappe.as_json([member.name]), send_emails=False)
        self._track_created_schedules_for(member.name)
        self.assertEqual(result["created_count"], 1)
        sched = self._schedule_for(member.name)
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", sched["name"], "currency"), "USD")

    # ==================================================================
    # create_dues_schedules_for_members — mixed success/error aggregation
    # ==================================================================
    def test_create_for_members_mixed_results(self):
        mt = self._make_membership_type(minimum_amount=15.0)
        ok_member = self._make_member()
        self._make_membership_without_schedule(ok_member, mt)
        bad_member = self._make_member()  # no membership -> error

        self._as_admin()
        result = dsac.create_dues_schedules_for_members(
            frappe.as_json([ok_member.name, bad_member.name]), send_emails=False
        )
        self._track_created_schedules_for(ok_member.name)
        self.assertEqual(result["total_members"], 2)
        self.assertEqual(result["created_count"], 1)
        self.assertEqual(result["error_count"], 1)
        self.assertTrue(any(bad_member.name in e for e in result["errors"]))
