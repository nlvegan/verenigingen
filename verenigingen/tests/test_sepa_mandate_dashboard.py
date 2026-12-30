"""Structural + behavioural gate for SEPA Mandate's Connections tab (#1261).

Why this needs a test at all:
    `sepa_mandate_dashboard.py` named a doctype that has never existed
    (`"Direct Debit Invoice"` in `non_standard_fieldnames`) -- dead, but harmless on
    its own since nothing ever looks that key up (Frappe indexes
    `non_standard_fieldnames` by the *item doctype*, and `"Direct Debit Invoice"` was
    never one of the `transactions` items).

    Separately, and with real impact: `"Direct Debit Batch"` **is** a live
    transaction item, has no override in `non_standard_fieldnames`, and falls back
    to the dashboard's default `fieldname`, `"sepa_mandate"`. Neither
    `Direct Debit Batch` nor its child table `Direct Debit Batch Invoice` has a
    field by that name. Measured on test_site_1 (2026-09-23), calling the exact
    server method the Desk UI calls when a SEPA Mandate form's Connections tab
    loads (`frappe.desk.notifications.get_open_count`) against a real, freshly
    inserted SEPA Mandate raised:

        MySQLdb.OperationalError: (1054, "Unknown column 'sepa_mandate' in 'WHERE'")

    -- an uncaught 500, not a graceful zero. The same measurement showed two more
    of the four `transactions` items are equally broken for the same reason
    (`SEPA Payment Retry` and `Sales Invoice` also have no `sepa_mandate` field, nor
    any other mandate-referencing field at all) -- so 3 of 4 items crash the tab,
    not just the one #1261 named. `get_external_links` is called unguarded (no
    try/except) for any item without an `internal_links` entry, so the first
    crashing item aborts the whole `get_open_count` call.

    Even if `"Direct Debit Batch"` were mapped to its child table's
    `mandate_reference` field (Frappe's filter builder *can* join a parent doctype
    to a Table field's child doctype -- see `frappe.utils.data.get_filter`), that
    field stores the mandate's `mandate_id` (its human reference, e.g.
    "TST0095C0447"), never its docname -- confirmed by
    `direct_debit_batch.py::validate_sequence_types`, which looks up
    `frappe.db.get_value("SEPA Mandate", {"mandate_id": invoice.mandate_reference}, "name")`.
    Frappe's dashboard mechanism always filters by `frm.doc.name` (the docname), so
    that mapping would never match anything -- a permanent, silent zero, not a real
    connection. There is no field anywhere in this data model that holds a SEPA
    Mandate's docname on `Direct Debit Batch`, `SEPA Payment Retry`, or
    `Sales Invoice`, so all three are dropped rather than "fixed" with a mapping
    that can never be correct.

    `Payment Entry` (`non_standard_fieldnames["Payment Entry"] = "remarks"`) was left
    by #1261 because `remarks` is a real field, so the query does not crash. #1318
    found it equally dead: `remarks` is ERPNext's free-text narrative, never a
    mandate docname, so the count was always 0. Payment Entry carries no field that
    holds a SEPA Mandate (its only SEPA field is `custom_sepa_batch`, a link to
    Direct Debit Batch, which reaches a mandate only via the mandate_id on a child
    row -- see above), so #1318 drops it too.
"""

import frappe

from verenigingen.tests.fixtures.dutch_validation_helpers import generate_valid_bsn
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.doctype.sepa_mandate.sepa_mandate_dashboard import get_data


def _referenced_doctypes(data):
    """Every doctype named by non_standard_fieldnames keys or transactions items."""
    referenced = set(data.get("non_standard_fieldnames", {}).keys())
    for group in data.get("transactions", []):
        referenced.update(group.get("items", []))
    return referenced


class TestSepaMandateDashboard(EnhancedTestCase):
    def test_no_dead_doctype_references(self):
        """#1261: every doctype the dashboard names (as a non_standard_fieldnames
        key or a transactions item) must actually exist."""
        data = get_data()
        referenced = _referenced_doctypes(data)

        # Control: the collector must see names when there are some, or the
        # assertion below would be vacuous now that this dashboard names none.
        self.assertEqual(
            _referenced_doctypes(
                {"non_standard_fieldnames": {"Gone A": "x"}, "transactions": [{"items": ["Gone B"]}]}
            ),
            {"Gone A", "Gone B"},
        )

        missing = sorted(d for d in referenced if not frappe.db.exists("DocType", d))
        self.assertEqual(
            missing,
            [],
            f"sepa_mandate_dashboard.py references doctypes with no DocType record: {missing}",
        )

    def _insert_minimal_test_mandate(self):
        """A real SEPA Mandate with no `member` set (the field is optional --
        "Leave blank for non-member donors" -- and this test is about dashboard
        link mechanics, not member linkage). Inserted with ignore_permissions
        because this test runs as whatever user the harness leaves active, not
        because the mandate's own permission boundary is under test here (that
        boundary has its own tests elsewhere)."""
        return frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "mandate_id": f"TEST-DASH-{frappe.generate_hash(length=8)}",
                "account_holder_name": "Dashboard Test Holder",
                "iban": "NL91ABNA0417164300",
                "sign_date": frappe.utils.today(),
            }
        ).insert(ignore_permissions=True)

    def test_get_open_count_does_not_crash_for_a_real_mandate(self):
        """#1261/#1318: the real Desk code path (frappe.desk.notifications.get_open_count)
        must not raise for a real SEPA Mandate, and must offer no connection that
        can never match."""
        mandate = self._insert_minimal_test_mandate()

        from frappe.desk.notifications import get_open_count

        # get_open_count() calls frappe.db.set_execution_timeout(1) (SET SESSION
        # max_statement_time = 1) and never restores it -- a frappe core gap this
        # app cannot fix directly (apps/frappe/ is framework code). Left alone,
        # every later test sharing this process's DB connection inherits a
        # permanent 1s statement ceiling: any query that legitimately runs (or
        # blocks) for more than a second is killed with MariaDB error 1969
        # ("max_statement_time exceeded") instead of completing normally.
        # Measured: this is exactly what broke
        # test_base_history_manager_row_lock.TestBaseHistoryManagerLocksItsParentRow
        # .test_the_lock_is_taken_before_anything_is_read_or_written when this
        # test ran earlier in the same CI shard -- its deliberate 2-second
        # innodb_lock_wait_timeout wait never got the chance to fire because the
        # leaked 1s max_statement_time killed the query first, and that MariaDB
        # error is not one BaseHistoryManager treats as a lock conflict, so it
        # was swallowed into an ordinary failed result instead of raised (#1350).
        original_timeout = frappe.db.sql("SELECT @@session.max_statement_time")[0][0]
        self.addCleanup(frappe.db.sql, f"SET SESSION max_statement_time = {int(original_timeout)}")

        result = get_open_count("SEPA Mandate", mandate.name)
        found_doctypes = {d["doctype"] for d in result["count"]["external_links_found"]}

        # #1318: Payment Entry was mapped via free-text `remarks` (always 0).
        self.assertNotIn("Payment Entry", found_doctypes)
        # #2738 + #2882: the offered connections are exactly Donation, the Periodic
        # Donation Agreement (both hold the mandate's docname in `sepa_mandate`) and the
        # member's Membership Dues Schedules; ING Checkout Mandate, Payment Plan and the
        # SEPA Operation Audit Log are deliberately not offered.
        self.assertEqual(found_doctypes, {"Donation", "Periodic Donation Agreement", "Membership Dues Schedule"})

        # #1261's fix: these three had no field that could ever hold this
        # mandate's docname, so they are no longer offered as connections at all.
        self.assertNotIn("Direct Debit Batch", found_doctypes)
        self.assertNotIn("SEPA Payment Retry", found_doctypes)
        self.assertNotIn("Sales Invoice", found_doctypes)

    def test_reports_entry_survives(self):
        """#1318: dropping the dead Payment Entry item must leave the working
        Mandate Usage Report link in place."""
        self.assertTrue(get_data()["reports"])

    # --- #2738: Donation.sepa_mandate is a real Link, so Donations are a connection -----

    def _mandate_with_linked_donation(self):
        """A real mandate plus a real Donation pointing at it, and a second Donation
        that points at a DIFFERENT mandate (the control: it must not be counted).

        Probe shortcut, stated: the test factory does not accept `sepa_mandate`, so the
        link is written with `db.set_value` on the Donation, standing in for whoever
        fills the field on the form."""
        mandate = self._insert_minimal_test_mandate()
        other_mandate = self._insert_minimal_test_mandate()
        donation = self.create_test_donation(donor_name="Mandate Dash Donor")
        other_donation = self.create_test_donation(donor_name="Mandate Dash Other Donor")
        frappe.db.set_value("Donation", donation.name, "sepa_mandate", mandate.name)
        frappe.db.set_value("Donation", other_donation.name, "sepa_mandate", other_mandate.name)
        return mandate, donation

    def _donation_connection(self, mandate_name):
        return [d for d in self._all_connections(mandate_name) if d["doctype"] == "Donation"]

    def _all_connections(self, mandate_name):
        """Counts as the Desk form fetches them: the dashboard's own `method`, with the
        items its own (permission-filtered) `transactions` list offers."""
        data = get_data()
        items = [i for group in data["transactions"] for i in group["items"]]
        method = frappe.get_attr(data["method"])
        original_timeout = frappe.db.sql("SELECT @@session.max_statement_time")[0][0]
        self.addCleanup(frappe.db.sql, f"SET SESSION max_statement_time = {int(original_timeout)}")
        return method("SEPA Mandate", mandate_name, items)["count"]["external_links_found"]

    def test_dashboard_offers_donation_through_the_default_fieldname(self):
        """#2738: Donation has a `sepa_mandate` field, which is the dashboard's default
        `fieldname`, so no `non_standard_fieldnames` entry may be needed or present."""
        data = get_data()  # as the harness user, who can read Donation
        self.assertIn("Donation", _referenced_doctypes(data))
        self.assertEqual(data["fieldname"], "sepa_mandate")
        self.assertNotIn("Donation", data.get("non_standard_fieldnames", {}))

    def test_get_open_count_counts_only_donations_linked_to_this_mandate(self):
        mandate, donation = self._mandate_with_linked_donation()

        connections = self._donation_connection(mandate.name)

        self.assertEqual(len(connections), 1, connections)
        self.assertEqual(connections[0]["fieldname"], "sepa_mandate")
        self.assertEqual(connections[0]["count"], 1)

    def test_donation_count_is_not_shown_to_a_user_who_cannot_read_donations(self):
        """A Verenigingen Staff user can read SEPA Mandate but has no Donation permission.
        The connections panel must not tell them how many Donations a mandate has."""
        mandate, _donation = self._mandate_with_linked_donation()
        email = f"mandate-dash-{frappe.generate_hash(length=8)}@example.com"
        self.create_test_user_with_roles(email=email, roles=["Verenigingen Staff"])

        original_user = frappe.session.user
        self.addCleanup(frappe.set_user, original_user)
        frappe.set_user(email)
        self.assertTrue(frappe.has_permission("SEPA Mandate", "read", doc=mandate.name))
        self.assertFalse(frappe.has_permission("Donation", "read"))

        connections = self._donation_connection(mandate.name)

        self.assertEqual([c for c in connections if c["count"]], [], connections)

    def _switch_to_dashboard_viewer(self, email):
        original_user = frappe.session.user
        self.addCleanup(frappe.set_user, original_user)
        frappe.set_user(email)

    def test_reader_still_sees_the_count_and_the_dashboard_is_not_cached_across_users(self):
        """Both call orders in one process: a Donation reader then Staff, then Staff then
        the reader. A dashboard cached by the first caller would serve the second."""
        mandate, _donation = self._mandate_with_linked_donation()
        staff = f"mandate-dash-{frappe.generate_hash(length=8)}@example.com"
        self.create_test_user_with_roles(email=staff, roles=["Verenigingen Staff"])
        reader = "Administrator"

        for order in ([reader, staff, reader], [staff, reader, staff]):
            for user in order:
                self._switch_to_dashboard_viewer(user)
                counts = [c["count"] for c in self._donation_connection(mandate.name)]
                expected = [1] if user == reader else []
                self.assertEqual(counts, expected, f"user={user} order={order}")

    def test_a_failing_permission_check_withholds_the_group(self):
        from unittest import mock

        with mock.patch.object(frappe, "has_permission", side_effect=RuntimeError("boom")):
            data = get_data()
        self.assertEqual(data["transactions"], [])

    # --- #2882: Periodic Donation Agreement and the member's Membership Dues Schedules ---

    def _mandate_for_member_with_schedule(self):
        """A mandate whose member has a real dues schedule, a second mandate/member pair
        whose schedule is the control, and a Periodic Donation Agreement on the mandate.

        Probe shortcut, stated: `Periodic Donation Agreement.sepa_mandate` is written with
        `db.set_value` after the agreement is created through its real API."""
        from verenigingen.api.periodic_donation_operations import create_periodic_agreement

        membership_type = self.create_test_membership_type()
        member, schedule = self.create_test_member_with_schedule(
            first_name="MandateDash",
            last_name="Own",
            membership_type_name=membership_type.name,
            start_date=frappe.utils.today(),
        )
        other_member, other_schedule = self.create_test_member_with_schedule(
            first_name="MandateDash",
            last_name="Other",
            membership_type_name=membership_type.name,
            start_date=frappe.utils.today(),
        )
        mandate = self._insert_minimal_test_mandate()
        frappe.db.set_value("SEPA Mandate", mandate.name, "member", member.name)
        donor = self.create_test_donor(
            donor_type="Individual", anbi_consent=1, bsn_citizen_service_number=generate_valid_bsn()
        )
        agreement_name = create_periodic_agreement(
            donor=donor.name, annual_amount=1200, payment_frequency="Monthly", payment_method="Bank Transfer"
        )["data"]["agreement"]
        self.track_doc("Periodic Donation Agreement", agreement_name)
        frappe.db.set_value("Periodic Donation Agreement", agreement_name, "sepa_mandate", mandate.name)
        self.assertNotEqual(schedule.name, other_schedule.name)
        return mandate, schedule, other_schedule, agreement_name

    def _connection(self, mandate_name, doctype):
        return [d for d in self._all_connections(mandate_name) if d["doctype"] == doctype]

    def test_reader_sees_own_member_schedules_and_the_agreement(self):
        mandate, schedule, other_schedule, agreement = self._mandate_for_member_with_schedule()

        dues = self._connection(mandate.name, "Membership Dues Schedule")
        self.assertEqual(len(dues), 1, dues)
        # Control: the other member's schedule exists and is readable, yet is not listed.
        self.assertTrue(frappe.db.exists("Membership Dues Schedule", other_schedule.name))
        own = set(frappe.get_all("Membership Dues Schedule", filters={"member": schedule.member}, pluck="name"))
        self.assertEqual(set(dues[0]["names"]), own)
        self.assertIn(schedule.name, dues[0]["names"])
        self.assertNotIn(other_schedule.name, dues[0]["names"])
        self.assertEqual(dues[0]["count"], len(own))

        pda = self._connection(mandate.name, "Periodic Donation Agreement")
        self.assertEqual([d["count"] for d in pda], [1], pda)
        self.assertEqual(pda[0]["fieldname"], "sepa_mandate")

    def test_mandate_without_member_lists_no_schedules(self):
        mandate = self._insert_minimal_test_mandate()
        self.create_test_member_with_schedule(
            first_name="MandateDash",
            last_name="Unrelated",
            membership_type_name=self.create_test_membership_type().name,
            start_date=frappe.utils.today(),
        )
        dues = self._connection(mandate.name, "Membership Dues Schedule")
        self.assertEqual([(d["count"], d["names"]) for d in dues], [(0, [])])

    def _only_system_managers_read(self, doctype):
        """Custom DocPerm on ``doctype`` for System Manager only: a Custom DocPerm
        replaces the stock permission set, so Staff (who may read SEPA Mandate) loses read.
        Removed again on cleanup, with the permission cache cleared."""
        perm = frappe.get_doc(
            {
                "doctype": "Custom DocPerm",
                "parent": doctype,
                "parenttype": "DocType",
                "parentfield": "permissions",
                "role": "System Manager",
                "permlevel": 0,
                "read": 1,
            }
        ).insert()

        def _undo():
            frappe.delete_doc("Custom DocPerm", perm.name, force=True)
            frappe.clear_cache(doctype=doctype)

        self.addCleanup(_undo)
        frappe.clear_cache(doctype=doctype)

    def test_user_without_dues_schedule_read_gets_no_group_and_no_count(self):
        mandate, schedule, _other, _agreement = self._mandate_for_member_with_schedule()
        self._only_system_managers_read("Membership Dues Schedule")
        email = f"mandate-dash-{frappe.generate_hash(length=8)}@example.com"
        self.create_test_user_with_roles(email=email, roles=["Verenigingen Staff"])
        self._switch_to_dashboard_viewer(email)
        self.assertTrue(frappe.has_permission("SEPA Mandate", "read", doc=mandate.name))
        self.assertFalse(frappe.has_permission("Membership Dues Schedule", "read"))

        offered = {i for g in get_data()["transactions"] for i in g["items"]}
        self.assertNotIn("Membership Dues Schedule", offered)
        self.assertEqual(self._connection(mandate.name, "Membership Dues Schedule"), [])

        # A direct call that names the group anyway must not leak the count either.
        direct = frappe.get_attr(get_data()["method"])(
            "SEPA Mandate", mandate.name, ["Membership Dues Schedule", "Periodic Donation Agreement"]
        )["count"]["external_links_found"]
        # Staff read agreements, so that group is there and shows the call itself was answered.
        self.assertEqual([row["doctype"] for row in direct], ["Periodic Donation Agreement"])

    def test_a_user_without_agreement_read_sees_dues_schedules_only(self):
        """Each group follows its own doctype's permission. The role Staff was the user without the right
        on agreements until it got read and write on them; the right is now taken away for the test."""
        mandate, schedule, _other, _agreement = self._mandate_for_member_with_schedule()
        self._only_system_managers_read("Periodic Donation Agreement")
        email = f"mandate-dash-{frappe.generate_hash(length=8)}@example.com"
        self.create_test_user_with_roles(email=email, roles=["Verenigingen Staff"])
        self._switch_to_dashboard_viewer(email)
        self.assertFalse(frappe.has_permission("Periodic Donation Agreement", "read"))

        found = {d["doctype"] for d in self._all_connections(mandate.name)}
        self.assertEqual(found, {"Membership Dues Schedule"})

    def test_other_connection_doctypes_are_not_offered(self):
        offered = {i for g in get_data()["transactions"] for i in g["items"]}
        self.assertTrue({"Membership Dues Schedule", "Periodic Donation Agreement"} <= offered)
        for doctype in ("ING Checkout Mandate", "Payment Plan", "SEPA Operation Audit Log"):
            self.assertNotIn(doctype, offered)

    def test_method_refuses_other_doctypes(self):
        method = frappe.get_attr(get_data()["method"])
        with self.assertRaises(frappe.PermissionError):
            method("Member", "anything", [])

    def test_caller_who_cannot_read_the_mandate_is_refused_before_any_dues_lookup(self):
        """A Verenigingen Member may read Membership Dues Schedule at doctype level but has no
        read on this mandate: the call must raise PermissionError and return no schedule names.
        The refusal comes from the #2889 delegation, so the dues lookup must run after it."""
        mandate, schedule, _other, _agreement = self._mandate_for_member_with_schedule()
        email = f"mandate-dash-{frappe.generate_hash(length=8)}@example.com"
        self.create_test_user_with_roles(email=email, roles=["Verenigingen Member"])
        self._switch_to_dashboard_viewer(email)
        self.assertTrue(frappe.has_permission("Membership Dues Schedule", "read"))
        self.assertFalse(frappe.has_permission("SEPA Mandate", "read", doc=mandate.name))

        method = frappe.get_attr(get_data()["method"])
        with self.assertRaises(frappe.PermissionError):
            method("SEPA Mandate", mandate.name, ["Membership Dues Schedule"])
