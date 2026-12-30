"""
Real-DB integration coverage for verenigingen/api/payment_dashboard.py.

Exercises the payment-dashboard endpoints against genuine Member / SEPA Mandate /
Membership Dues Schedule / Sales Invoice / Payment Entry fixtures created via the
Enhanced Test Factory. NO business-logic mocking: expected values are derived from
the data each test creates.

The @*_api security decorators serialize each OperationResult into a plain dict for
in-process calls, so every assertion targets the dict shape the caller receives
(``result["success"]`` / ``result["data"]`` / ``result["error"]["message"]``), not
the internal OperationResult object.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_months, getdate, today

from verenigingen.services.billing.billing_period_calculator import calculate_next_invoice_date
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

from verenigingen.api.payment_dashboard import (
    download_payment_receipt,
    export_all_financial_data,
    export_payment_history_csv,
    get_dashboard_data,
    get_mandate_history,
    get_member_from_user,
    get_next_payment,
    get_payment_history,
    get_payment_method,
    get_payment_schedule,
    retry_failed_payment,
    save_notification_settings,
    validate_member_exists,
)


class TestPaymentDashboardAPI(EnhancedTestCase):
    """Genuine business-logic assertions for the payment dashboard API."""

    def setUp(self):
        super().setUp()
        # get_member_from_user is wrapped in @cache_with_ttl(300) whose cache lives
        # in a module-level closure dict that persists across tests in the same
        # process. The cache key for a no-arg call (user=None) is constant, so a
        # value resolved under one session leaks into later tests/users. Clear it so
        # each test resolves freshly.
        self._clear_member_user_cache()
        self.member = self.create_test_member(
            first_name="PayDash",
            last_name="Member",
            status="Active",
        )

    @staticmethod
    def _clear_member_user_cache():
        for cell in (get_member_from_user.__closure__ or ()):
            contents = cell.cell_contents
            if isinstance(contents, dict):
                contents.clear()

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _ensure_customer(self):
        """Create + link an ERPNext Customer for the member, returning its name."""
        member_doc = frappe.get_doc("Member", self.member.name)
        if not member_doc.customer:
            member_doc.create_customer()
            member_doc.reload()
        return member_doc.customer

    @staticmethod
    def _op_result_shape(result):
        """(success, error message, data) for an OperationResult dict, dropping
        its `timestamp` field -- two calls a millisecond apart are otherwise
        never equal, which is noise unrelated to what #1314's oracle tests
        compare (whether the RESPONSE distinguishes "doesn't exist" from
        "exists but isn't yours")."""
        return (
            result.get("success"),
            (result.get("error") or {}).get("message"),
            result.get("data"),
        )

    # ------------------------------------------------------------------
    # validate_member_exists / get_member_from_user
    # ------------------------------------------------------------------
    def test_validate_member_exists_returns_member_id(self):
        # Passing a real member id round-trips through get_member_from_user.
        resolved = validate_member_exists(self.member.name)
        self.assertEqual(resolved, self.member.name)

    def test_validate_member_exists_raises_for_unknown(self):
        with self.assertRaises(frappe.DoesNotExistError):
            validate_member_exists("MEMBER-DOES-NOT-EXIST-XYZ")

    def test_get_member_from_user_guest_returns_none(self):
        with self.set_user("Guest"):
            self.assertIsNone(get_member_from_user())

    def test_get_member_from_user_resolves_by_user_link(self):
        # Link a real User to the member, then resolve from that user's session.
        user_email = f"paydash.user.{self.member.name}@example.com".lower()
        if not frappe.db.exists("User", user_email):
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": user_email,
                    "first_name": "PayDash",
                    "last_name": "Linked",
                    "send_welcome_email": 0,
                    "roles": [{"role": "Verenigingen Member"}],
                }
            ).insert()
        frappe.db.set_value("Member", self.member.name, "user", user_email)
        frappe.db.commit()
        # bust the cache_with_ttl memoization keyed on the user argument
        resolved = get_member_from_user(user_email)
        self.assertEqual(resolved, self.member.name)

    # ------------------------------------------------------------------
    # get_dashboard_data
    # ------------------------------------------------------------------
    def test_get_dashboard_data_no_customer(self):
        # Member with no linked customer: counters are zero, no failed payments.
        result = get_dashboard_data(self.member.name)
        self.assertTrue(result["success"], msg=result)
        data = result["data"]
        self.assertEqual(data["total_paid_year"], 0.0)
        self.assertEqual(data["payment_count"], 0)
        self.assertFalse(data["has_failed_payments"])
        self.assertFalse(data["mandate_expiring_soon"])

    def test_get_dashboard_data_member_not_found(self):
        result = get_dashboard_data("MEMBER-DOES-NOT-EXIST-XYZ")
        self.assertFalse(result["success"])
        self.assertIn("not found", (result["error"]["message"] or "").lower())

    def test_get_dashboard_data_mandate_expiring_soon(self):
        # An active mandate expiring inside 30 days flips mandate_expiring_soon True.
        self.create_test_sepa_mandate(
            member=self.member.name,
            status="Active",
            expiry_date=add_days(today(), 10),
        )
        result = get_dashboard_data(self.member.name)
        self.assertTrue(result["success"], msg=result)
        self.assertTrue(result["data"]["mandate_expiring_soon"])

    def test_get_dashboard_data_mandate_far_expiry_not_flagged(self):
        # An active mandate expiring far in the future is NOT flagged.
        self.create_test_sepa_mandate(
            member=self.member.name,
            status="Active",
            expiry_date=add_days(today(), 200),
        )
        result = get_dashboard_data(self.member.name)
        self.assertTrue(result["success"], msg=result)
        self.assertFalse(result["data"]["mandate_expiring_soon"])

    # ------------------------------------------------------------------
    # get_payment_method
    # ------------------------------------------------------------------
    def test_get_payment_method_no_mandate(self):
        result = get_payment_method(self.member.name)
        self.assertTrue(result["success"], msg=result)
        self.assertFalse(result["data"]["has_active_mandate"])

    def test_get_payment_method_with_active_mandate(self):
        mandate = self.create_test_sepa_mandate(
            member=self.member.name,
            status="Active",
        )
        result = get_payment_method(self.member.name)
        self.assertTrue(result["success"], msg=result)
        data = result["data"]
        self.assertTrue(data["has_active_mandate"])
        self.assertEqual(data["mandate"]["mandate_id"], mandate.mandate_id)
        self.assertEqual(data["mandate"]["status"], "Active")
        # IBAN is returned formatted (grouped in 4s) -> strip whitespace to compare
        # against the stored (unformatted) value.
        self.assertEqual(
            data["mandate"]["iban"].replace(" ", ""),
            mandate.iban.replace(" ", ""),
        )

    def test_get_payment_method_member_not_found(self):
        result = get_payment_method("MEMBER-DOES-NOT-EXIST-XYZ")
        self.assertFalse(result["success"])
        self.assertIn("not found", (result["error"]["message"] or "").lower())

    # ------------------------------------------------------------------
    # get_mandate_history
    # ------------------------------------------------------------------
    def test_get_mandate_history_empty(self):
        result = get_mandate_history(self.member.name)
        self.assertTrue(result["success"], msg=result)
        self.assertEqual(result["data"], [])

    def test_get_mandate_history_enriches_records(self):
        mandate = self.create_test_sepa_mandate(member=self.member.name, status="Active")
        result = get_mandate_history(self.member.name)
        self.assertTrue(result["success"], msg=result)
        rows = result["data"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["mandate_id"], mandate.mandate_id)
        # Enrichment fields added by the endpoint.
        self.assertIn("iban_formatted", row)
        self.assertIn("bank_name", row)
        self.assertTrue(row["is_active"])

    def test_get_mandate_history_member_not_found(self):
        result = get_mandate_history("MEMBER-DOES-NOT-EXIST-XYZ")
        self.assertFalse(result["success"])

    # ------------------------------------------------------------------
    # get_payment_schedule / get_next_payment
    # ------------------------------------------------------------------
    def test_get_payment_schedule_no_active_schedule(self):
        result = get_payment_schedule(self.member.name)
        self.assertTrue(result["success"], msg=result)
        self.assertEqual(result["data"], [])

    def _active_schedule(self):
        """Return the member's single active (non-template) dues schedule doc.

        A Membership's after_insert auto-creates one active schedule; the factory
        reuses it rather than inserting a second (production allows only one active
        schedule per member). Expected values are therefore derived from the live
        schedule the endpoint actually reads, not from arbitrary factory args.
        """
        name = frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": self.member.name, "is_template": 0, "status": "Active"},
            "name",
        )
        self.assertIsNotNone(name, "Expected an active dues schedule for the member")
        return frappe.get_doc("Membership Dues Schedule", name)

    def test_get_payment_schedule_monthly_generates_future_entries(self):
        # Membership is required so an active dues schedule exists.
        self.create_test_membership(member_name=self.member.name)
        next_date = add_days(today(), 5)
        sched = self._active_schedule()
        sched.next_invoice_date = next_date
        sched.last_invoice_date = None
        sched.save()

        result = get_payment_schedule(self.member.name)
        self.assertTrue(result["success"], msg=result)
        schedule = result["data"]
        self.assertGreater(len(schedule), 0)
        first = schedule[0]
        # Amount is read straight from the schedule's dues_rate.
        self.assertEqual(first["amount"], frappe.utils.flt(sched.dues_rate, 2))
        self.assertEqual(first["status"], "Scheduled")
        # First scheduled date is the next_invoice_date (in the future).
        self.assertEqual(getdate(first["date"]), getdate(next_date))
        # All entries must be today or later (past dates are skipped).
        for entry in schedule:
            self.assertGreaterEqual(getdate(entry["date"]), getdate(today()))

    def test_get_payment_schedule_is_not_capped_by_last_invoice_date(self):
        # #2613: last_invoice_date is the PREVIOUS invoice; it never bounds the projection.
        # (This test used to assert the opposite, with last = next + 1 month, a state the
        # invoice flow never produces.)
        self.create_test_membership(member_name=self.member.name)
        next_date = add_days(today(), 5)
        sched = self._active_schedule()
        # Monthly so the projection holds several dates inside the 12-month horizon
        # (the fixture's default frequency yields a single one).
        sched.billing_frequency = "Monthly"
        sched.next_invoice_date = next_date
        sched.last_invoice_date = getdate(add_days(today(), -1))
        sched.save()

        result = get_payment_schedule(self.member.name)
        self.assertTrue(result["success"], msg=result)
        # expected list derived from the schedule's own frequency via the invoice chain
        horizon = add_months(getdate(next_date), 12)
        expected = [getdate(next_date)]
        while True:
            following = calculate_next_invoice_date(sched.billing_frequency, expected[-1])
            if following >= horizon:
                break
            expected.append(following)
        self.assertEqual([getdate(entry["date"]) for entry in result["data"]], expected)

    def test_get_next_payment_returns_first_schedule_entry(self):
        # Regression guard: get_next_payment calls get_payment_schedule (also a
        # @*_api endpoint) which returns a serialized dict in-process. Before the
        # fix it accessed .success/.data on that dict and always errored out.
        self.create_test_membership(member_name=self.member.name)
        next_date = add_days(today(), 7)
        sched = self._active_schedule()
        sched.next_invoice_date = next_date
        sched.last_invoice_date = None
        sched.save()

        schedule_result = get_payment_schedule(self.member.name)
        expected_first = schedule_result["data"][0]
        result = get_next_payment(self.member.name)
        self.assertTrue(result["success"], msg=result)
        self.assertIsNotNone(result["data"])
        self.assertEqual(result["data"]["date"], expected_first["date"])
        self.assertEqual(result["data"]["amount"], expected_first["amount"])
        self.assertEqual(result["data"]["description"], expected_first["description"])

    def test_get_next_payment_none_when_no_schedule(self):
        result = get_next_payment(self.member.name)
        self.assertTrue(result["success"], msg=result)
        self.assertIsNone(result["data"])

    # ------------------------------------------------------------------
    # get_payment_history
    # ------------------------------------------------------------------
    def test_get_payment_history_no_customer(self):
        result = get_payment_history(self.member.name)
        self.assertTrue(result["success"], msg=result)
        self.assertEqual(result["data"], [])

    def test_get_payment_history_with_invoice(self):
        customer = self._ensure_customer()
        invoice = self.create_test_sales_invoice(customer=customer)
        invoice.submit()
        result = get_payment_history(self.member.name)
        self.assertTrue(result["success"], msg=result)
        history = result["data"]
        ids = [h["id"] for h in history]
        self.assertIn(invoice.name, ids)
        entry = next(h for h in history if h["id"] == invoice.name)
        self.assertEqual(entry["type"], "invoice")
        self.assertEqual(entry["amount"], invoice.grand_total)

    def test_get_payment_history_status_filter(self):
        customer = self._ensure_customer()
        invoice = self.create_test_sales_invoice(customer=customer)
        invoice.submit()
        # Filtering on a status no row has yields an empty list.
        result = get_payment_history(self.member.name, status="NoSuchStatus")
        self.assertTrue(result["success"], msg=result)
        self.assertEqual(result["data"], [])

    def test_get_payment_history_year_filter_excludes_other_years(self):
        customer = self._ensure_customer()
        invoice = self.create_test_sales_invoice(customer=customer)
        invoice.submit()
        # Filter to a year far in the past -> current invoice excluded.
        result = get_payment_history(self.member.name, year=2000)
        self.assertTrue(result["success"], msg=result)
        self.assertNotIn(invoice.name, [h["id"] for h in result["data"]])

    def test_get_payment_history_member_not_found(self):
        result = get_payment_history("MEMBER-DOES-NOT-EXIST-XYZ")
        self.assertFalse(result["success"])

    # ------------------------------------------------------------------
    # export_payment_history_csv
    # ------------------------------------------------------------------
    def _admin_user_linked_to_member(self):
        """Create a real User with admin privileges linked to self.member.

        export_payment_history_csv is @high_security_api, so the acting user must
        hold an admin role PROFILE to clear the decorator AND be linked to the
        member so get_member_from_user() resolves the record. After the audit #2
        Rule-5 cap a bare role tops out at MEDIUM, so the same-named role profile
        ("Verenigingen Administrator") is required to reach HIGH.
        """
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        user_email = f"csv.admin.{self.member.name}@example.com".lower()
        if not frappe.db.exists("User", user_email):
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": user_email,
                    "first_name": "Csv",
                    "last_name": "Admin",
                    "send_welcome_email": 0,
                    "roles": [{"role": "Verenigingen Administrator"}, {"role": "System Manager"}],
                }
            ).insert()
        grant_matching_role_profiles(user_email, "Verenigingen Administrator")
        frappe.db.set_value("Member", self.member.name, "user", user_email)
        frappe.db.commit()
        return user_email

    def test_export_payment_history_csv_sets_response_file(self):
        user_email = self._admin_user_linked_to_member()
        with self.set_user(user_email):
            result = export_payment_history_csv()
        self.assertTrue(result["success"], msg=result)
        self.assertTrue(result["data"]["filename"].endswith(".csv"))
        # "download" (frappe's as_raw), NOT "csv": as_csv reads response["doctype"] /
        # ["result"], which this endpoint never sets, so it raised KeyError (#3748).
        self.assertEqual(frappe.local.response.type, "download")
        # The CSV always carries the header row even with no payment history.
        self.assertIn("Date", frappe.local.response.filecontent)

    def test_export_payment_history_csv_includes_invoice_row(self):
        # Regression guard for the dict-vs-OperationResult unwrap in the CSV path.
        customer = self._ensure_customer()
        invoice = self.create_test_sales_invoice(customer=customer)
        invoice.submit()
        user_email = self._admin_user_linked_to_member()
        with self.set_user(user_email):
            result = export_payment_history_csv()
        self.assertTrue(result["success"], msg=result)
        self.assertIn(invoice.name, frappe.local.response.filecontent)

    # ------------------------------------------------------------------
    # export_all_financial_data (#430 -- verenigingen.api.payment_dashboard had
    # never defined this; templates/pages/payment_dashboard.html's "Export All
    # Data" button called a method that did not exist)
    # ------------------------------------------------------------------
    def test_export_all_financial_data_sets_response_file(self):
        # Both section headers are unconditional writer.writerow() calls, so
        # asserting only their presence would pass even with zero rows in either
        # loop -- seed a real invoice and mandate so the row-writing code paths
        # actually run.
        customer = self._ensure_customer()
        invoice = self.create_test_sales_invoice(customer=customer)
        invoice.submit()
        mandate = self.create_test_sepa_mandate(member=self.member.name, status="Active")

        user_email = self._admin_user_linked_to_member()
        with self.set_user(user_email):
            result = export_all_financial_data()

        self.assertTrue(result["success"], msg=result)
        self.assertTrue(result["data"]["filename"].endswith(".csv"))
        self.assertEqual(frappe.local.response.type, "download")
        self.assertIn("Payment History", frappe.local.response.filecontent)
        self.assertIn("SEPA Mandate History", frappe.local.response.filecontent)
        self.assertIn(invoice.name, frappe.local.response.filecontent)
        self.assertIn(mandate.mandate_id, frappe.local.response.filecontent)

    def test_export_all_financial_data_no_member_for_user(self):
        with self.set_user("Administrator"):
            self._clear_member_user_cache()
            result = export_all_financial_data()
        self.assertFalse(result["success"], msg=result)
        self.assertEqual(result["error"]["message"], "No member found for current user")

    # ------------------------------------------------------------------
    # CSV exports are a real file download (#3748): the page navigates to the
    # method URL, so what matters is the response frappe BUILDS from
    # frappe.local.response, not only the dict the function returns.
    # ------------------------------------------------------------------
    @staticmethod
    def _built_http_response():
        from frappe.utils.response import build_response

        return build_response("json")

    def _assert_csv_attachment(self, response, filename):
        self.assertEqual(response.mimetype, "text/csv")
        disposition = response.headers.get("Content-Disposition")
        self.assertTrue(disposition.startswith("attachment"), msg=disposition)
        self.assertIn(filename, disposition)
        return response.get_data(as_text=True)

    def test_export_payment_history_csv_builds_a_csv_attachment(self):
        customer = self._ensure_customer()
        invoice = self.create_test_sales_invoice(customer=customer)
        invoice.submit()
        user_email = self._admin_user_linked_to_member()
        with self.set_user(user_email):
            export_payment_history_csv()
            body = self._assert_csv_attachment(self._built_http_response(), "payment_history_all.csv")
        self.assertIn(invoice.name, body)

    def test_export_all_financial_data_builds_a_csv_attachment(self):
        customer = self._ensure_customer()
        invoice = self.create_test_sales_invoice(customer=customer)
        invoice.submit()
        mandate = self.create_test_sepa_mandate(member=self.member.name, status="Active")
        user_email = self._admin_user_linked_to_member()
        with self.set_user(user_email):
            export_all_financial_data()
            body = self._assert_csv_attachment(self._built_http_response(), "financial_data_export.csv")
        self.assertIn(invoice.name, body)
        self.assertIn(mandate.mandate_id, body)

    def test_export_exports_only_the_callers_own_member_even_if_another_is_named(self):
        own_customer = self._ensure_customer()
        own_invoice = self.create_test_sales_invoice(customer=own_customer)
        own_invoice.submit()
        other = self.create_test_member(first_name="PayDashOther", last_name="Member", status="Active")
        other_doc = frappe.get_doc("Member", other.name)
        other_doc.create_customer()
        other_doc.reload()
        other_invoice = self.create_test_sales_invoice(customer=other_doc.customer)
        other_invoice.submit()
        user_email = self._admin_user_linked_to_member()
        for endpoint in (export_payment_history_csv, export_all_financial_data):
            with self.subTest(endpoint=endpoint.__name__), self.set_user(user_email):
                frappe.local.response = frappe._dict()
                # frappe.call drops kwargs the function does not declare, as the HTTP
                # dispatcher does, so a forged ``member`` reaches nothing.
                frappe.call(endpoint, member=other.name)
                body = self._built_http_response().get_data(as_text=True)
                self.assertIn(own_invoice.name, body)
                self.assertNotIn(other_invoice.name, body)

    def test_export_refusal_is_not_served_as_a_file(self):
        # Control: a caller with no member must get the JSON failure envelope, not a
        # download of nothing. Without the ``type`` reset the wrong fix (set the
        # download headers first) would turn every refusal into an empty attachment.
        with self.set_user("Administrator"):
            self._clear_member_user_cache()
            frappe.local.response = frappe._dict()
            result = export_payment_history_csv()
            self.assertFalse(result["success"], msg=result)
            self.assertNotEqual(frappe.local.response.get("type"), "download")
            self.assertEqual(self._built_http_response().mimetype, "application/json")

    # ------------------------------------------------------------------
    # Member self-service tier (#3748, maintainer ruling 2026-12-03): a plain
    # "Verenigingen Member" may call the dashboard endpoints for their OWN data.
    # ------------------------------------------------------------------
    def _plain_member_user(self, member_name, tag):
        """A real User holding ONLY the "Verenigingen Member" role profile (LOW tier)."""
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        email = f"plain.{tag}.{member_name}@example.com".lower()
        if not frappe.db.exists("User", email):
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": email,
                    "first_name": "Plain",
                    "last_name": tag.title(),
                    "send_welcome_email": 0,
                    "roles": [{"role": "Verenigingen Member"}],
                }
            ).insert()
        grant_matching_role_profiles(email, "Verenigingen Member")
        if member_name:
            frappe.db.set_value("Member", member_name, "user", email)
        self._clear_member_user_cache()
        return email

    def _plain_member_calls(self):
        return {
            "get_dashboard_data": lambda: get_dashboard_data(),
            "get_payment_method": lambda: get_payment_method(),
            "get_payment_history": lambda: get_payment_history(),
            "get_mandate_history": lambda: get_mandate_history(),
            "get_payment_schedule": lambda: get_payment_schedule(),
            "get_next_payment": lambda: get_next_payment(),
            "export_payment_history_csv": lambda: export_payment_history_csv(),
            "export_all_financial_data": lambda: export_all_financial_data(),
            "save_notification_settings": lambda: save_notification_settings({"email_notifications": True}),
        }

    def test_plain_member_reaches_every_dashboard_endpoint_for_own_data(self):
        user_email = self._plain_member_user(self.member.name, "own")
        for name, call in self._plain_member_calls().items():
            with self.subTest(endpoint=name), self.set_user(user_email):
                result = call()
                self.assertTrue(result["success"], msg=result)
        with self.set_user(user_email):
            # Receipt: unknown id is refused by the OWNERSHIP check, i.e. the tier let the call in.
            receipt = download_payment_receipt("ACC-PAY-DOES-NOT-EXIST-3748")
        self.assertFalse(receipt["success"], msg=receipt)
        self.assertIn("permission", receipt["error"]["message"].lower())

    def test_plain_member_gets_own_rows_and_never_another_members(self):
        own_invoice = self.create_test_sales_invoice(customer=self._ensure_customer())
        own_invoice.submit()
        other = self.create_test_member(first_name="PayDashVictim", last_name="Member", status="Active")
        other_doc = frappe.get_doc("Member", other.name)
        other_doc.create_customer()
        other_doc.reload()
        other_invoice = self.create_test_sales_invoice(customer=other_doc.customer)
        other_invoice.submit()
        user_email = self._plain_member_user(self.member.name, "own")
        with self.set_user(user_email):
            own = get_payment_history(self.member.name)
            self.assertIn(own_invoice.name, [h["id"] for h in own["data"]])
            for name, call in {
                "get_payment_history": lambda: get_payment_history(other.name),
                "get_dashboard_data": lambda: get_dashboard_data(other.name),
                "get_mandate_history": lambda: get_mandate_history(other.name),
            }.items():
                with self.subTest(endpoint=name):
                    try:
                        refused = call()
                    except frappe.PermissionError:
                        continue
                    self.assertFalse(refused["success"], msg=refused)
                    self.assertNotIn(other_invoice.name, frappe.as_json(refused))

    def test_plain_user_without_a_member_is_refused_every_dashboard_endpoint(self):
        user_email = self._plain_member_user(None, "memberless")
        for name, call in self._plain_member_calls().items():
            with self.subTest(endpoint=name), self.set_user(user_email):
                self._clear_member_user_cache()
                # No try/except: the refusal is the endpoint's own "no member" failure, and a
                # PermissionError here would be the tier refusing instead (what #3748 removes).
                result = call()
                if name == "get_next_payment":
                    # Pre-existing contract: "no member" is an empty success, never data.
                    self.assertIsNone(result["data"], msg=result)
                    continue
                self.assertFalse(result.get("success"), msg=(name, result))

    # ------------------------------------------------------------------
    # Staff cross-member access is exactly develop's (#3748 review B2): an admin ROLE
    # plus a real HIGH grant (a role PROFILE; a bare role is capped at MEDIUM), audited.
    # ------------------------------------------------------------------
    def _foreign_member_probe_calls(self, other_name):
        return {
            "get_dashboard_data": lambda: get_dashboard_data(other_name),
            "get_payment_method": lambda: get_payment_method(other_name),
            "get_payment_history": lambda: get_payment_history(other_name),
            "get_mandate_history": lambda: get_mandate_history(other_name),
            "get_payment_schedule": lambda: get_payment_schedule(other_name),
            "get_next_payment": lambda: get_next_payment(other_name),
        }

    def _staff_user(self, tag, with_profile):
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        email = f"staff.{tag}.{self.member.name}@example.com".lower()
        if not frappe.db.exists("User", email):
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": email,
                    "first_name": "Staff",
                    "last_name": tag.title(),
                    "send_welcome_email": 0,
                    "roles": [{"role": "Verenigingen Staff"}],
                }
            ).insert()
        if with_profile:
            grant_matching_role_profiles(email, "Verenigingen Staff")
        self.assertEqual(bool(frappe.get_all("Has Role", filters={"parent": email, "role": "Verenigingen Staff"})), True)
        own = self.create_test_member(first_name="Staff", last_name=tag.title(), status="Active")
        frappe.db.set_value("Member", own.name, "user", email)
        self._clear_member_user_cache()
        return email

    @staticmethod
    def _audit_counts_3748():
        import json
        from collections import Counter

        rows = frappe.get_all("API Audit Log", fields=["details"], limit_page_length=0)
        return Counter(json.loads(r.details or "{}").get("function") for r in rows)

    @staticmethod
    def _audit_rows_3748():
        """{row name: (event_type, details dict)} of the API Audit Log."""
        import json

        return {
            r.name: (r.event_type, json.loads(r.details or "{}"))
            for r in frappe.get_all(
                "API Audit Log", fields=["name", "event_type", "details"], limit_page_length=0
            )
        }

    def _new_audit_3748(self, before):
        return [v for k, v in self._audit_rows_3748().items() if k not in before]

    def _assert_foreign_refused_3748(self, name, call):
        """A refusal is a failure envelope that names the access denial, never a raised error."""
        result = call()
        self.assertFalse(result["success"], msg=(name, result))
        self.assertIn("Access denied", result["error"]["message"])

    def test_bare_role_staff_is_refused_a_foreign_member_as_on_develop(self):
        other = self.create_test_member(first_name="PayDashOther", last_name="Member", status="Active")
        user_email = self._staff_user("bare", with_profile=False)
        for name, call in self._foreign_member_probe_calls(other.name).items():
            with self.subTest(endpoint=name), self.set_user(user_email):
                self._assert_foreign_refused_3748(name, call)

    def test_staff_profile_reads_a_foreign_member_and_the_audit_row_is_written(self):
        other = self.create_test_member(first_name="PayDashOther", last_name="Member", status="Active")
        user_email = self._staff_user("profile", with_profile=True)
        # get_next_payment is audited under get_payment_schedule: the read the HIGH gate guarded on develop.
        audited = {"get_next_payment": "get_payment_schedule"}
        for name, call in self._foreign_member_probe_calls(other.name).items():
            with self.subTest(endpoint=name), self.set_user(user_email):
                before = self._audit_counts_3748()
                result = call()
                self.assertTrue(result["success"], msg=(name, result))
                delta = self._audit_counts_3748() - before
                self.assertEqual(dict(delta), {audited.get(name, name): 1})

    def test_a_refused_cross_member_attempt_writes_one_identical_failed_audit_row(self):
        """On develop every refusal wrote +1 (the decorator audits failures); enumeration must leave a
        trail again, and the row must not say whether the id exists."""
        other = self.create_test_member(first_name="PayDashVictim", last_name="Member", status="Active")
        audited = {"get_next_payment": "get_payment_schedule"}
        callers = {
            "plain member": self._plain_member_user(self.member.name, "own"),
            "bare-role staff": self._staff_user("bare", with_profile=False),
        }
        for who, user_email in callers.items():
            for name in self._foreign_member_probe_calls(other.name):
                rows = {}
                for label, target in (("unknown", "MEMBER-DOES-NOT-EXIST-3748"), ("foreign", other.name)):
                    with self.set_user(user_email):
                        before = self._audit_rows_3748()
                        self._foreign_member_probe_calls(target)[name]()
                        rows[label] = self._new_audit_3748(before)
                with self.subTest(caller=who, endpoint=name):
                    self.assertEqual(len(rows["unknown"]), 1, msg=rows)
                    self.assertEqual(rows["unknown"], rows["foreign"])
                    event_type, details = rows["foreign"][0]
                    self.assertEqual(event_type, "api_call_failed")
                    self.assertEqual(details["function"], audited.get(name, name))
                    self.assertEqual(details["security_level"], "high")
                    self.assertNotIn(other.name, frappe.as_json(details))

    def test_staff_audit_row_records_the_real_outcome_of_the_read(self):
        user_email = self._staff_user("profile", with_profile=True)
        other = self.create_test_member(first_name="PayDashOther", last_name="Member", status="Active")
        with self.set_user(user_email):
            before = self._audit_rows_3748()
            ok = get_payment_history(other.name)
            (served,) = self._new_audit_3748(before)
            before = self._audit_rows_3748()
            missing = get_payment_history("MEMBER-DOES-NOT-EXIST-3748")
            (failed,) = self._new_audit_3748(before)
        self.assertTrue(ok["success"], msg=ok)
        self.assertEqual(served[0], "api_call_success")
        self.assertFalse(missing["success"], msg=missing)
        self.assertEqual(failed[0], "api_call_failed")

    def test_board_member_profile_is_still_refused_a_foreign_member(self):
        other = self.create_test_member(first_name="PayDashOther", last_name="Member", status="Active")
        user_email, _ = self._board_member_user()
        for name, call in self._foreign_member_probe_calls(other.name).items():
            with self.subTest(endpoint=name), self.set_user(user_email):
                self._assert_foreign_refused_3748(name, call)

    def test_plain_member_foreign_probes_leak_no_iban_schedule_or_next_payment(self):
        other = self.create_test_member(first_name="PayDashVictim", last_name="Member", status="Active")
        mandate = self.create_test_sepa_mandate(member=other.name, status="Active")
        user_email = self._plain_member_user(self.member.name, "own")
        for name, call in self._foreign_member_probe_calls(other.name).items():
            if name not in ("get_payment_method", "get_payment_schedule", "get_next_payment"):
                continue
            with self.subTest(endpoint=name), self.set_user(user_email):
                try:
                    refused = call()
                except frappe.PermissionError:
                    continue
                self.assertFalse(refused["success"], msg=refused)
                self.assertNotIn(mandate.iban, frappe.as_json(refused))

    def test_plain_member_probe_refusal_is_quiet_and_identical_for_unknown_and_foreign_ids(self):
        other = self.create_test_member(first_name="PayDashVictim", last_name="Member", status="Active")
        user_email = self._plain_member_user(self.member.name, "own")
        observed = {}
        for label, target in (("unknown", "MEMBER-DOES-NOT-EXIST-3748"), ("foreign", other.name)):
            for name, call in self._foreign_member_probe_calls(target).items():
                with self.set_user(user_email):
                    errors_before = frappe.db.count("Error Log")
                    logs_before = len(frappe.local.message_log)
                    audits_before = len(self._audit_rows_3748())
                    try:
                        outcome = ("returned", self._op_result_shape(call()))
                    except frappe.PermissionError as exc:
                        outcome = ("raised", type(exc).__name__, str(exc))
                    observed.setdefault(name, {})[label] = (
                        outcome,
                        frappe.db.count("Error Log") - errors_before,
                        len(frappe.local.message_log) - logs_before,
                        len(self._audit_rows_3748()) - audits_before,
                    )
        for name, by_label in observed.items():
            with self.subTest(endpoint=name):
                self.assertEqual(by_label["unknown"], by_label["foreign"])
                self.assertEqual(by_label["foreign"][1], 0, msg="a refused probe must not write an Error Log row")
                self.assertEqual(by_label["foreign"][3], 1, msg="a refused probe writes exactly one audit row")

    def test_csv_exports_answer_get_because_the_page_navigates_to_them(self):
        # The dispatcher's own registry: a secured endpoint is POST-only unless it names GET,
        # and window.open() is a GET (#3748). The JSON endpoints stay POST-only.
        import verenigingen.api.payment_dashboard as module

        allowed = frappe.allowed_http_methods_for_whitelisted_func
        for name in ("export_payment_history_csv", "export_all_financial_data"):
            self.assertIn("GET", allowed[getattr(module, name)], msg=name)
        self.assertEqual(list(allowed[module.get_payment_history]), ["POST"])

    def test_dashboard_endpoints_stay_whitelisted_after_the_tier_move(self):
        import verenigingen.api.payment_dashboard as module

        for name in self._plain_member_calls():
            with self.subTest(endpoint=name):
                self.assertIn(getattr(module, name), frappe.whitelisted)

    def test_export_neutralises_formula_cells(self):
        # PROBE SHORTCUT: the Payment Entry is submitted by writing docstatus and remarks
        # directly; the export only reads those columns.
        customer = self._ensure_customer()
        payment = self.create_test_payment_entry(party_type="Customer", party=customer, paid_amount=25.0)
        frappe.db.set_value(
            "Payment Entry", payment.name, {"docstatus": 1, "remarks": "=HYPERLINK(\"http://x\")"}
        )
        user_email = self._plain_member_user(self.member.name, "csv")
        for endpoint in (export_payment_history_csv, export_all_financial_data):
            with self.subTest(endpoint=endpoint.__name__), self.set_user(user_email):
                frappe.local.response = frappe._dict()
                endpoint()
                body = self._built_http_response().get_data(as_text=True)
                self.assertIn(payment.name, body)
                self.assertIn("'=HYPERLINK", body)
                self.assertNotIn(",=HYPERLINK", body)

    # ------------------------------------------------------------------
    # save_notification_settings (#430 -- also never defined; the dashboard's
    # "Save Settings" button called it directly)
    # ------------------------------------------------------------------
    def test_save_notification_settings_persists_only_known_keys(self):
        user_email = self._admin_user_linked_to_member()
        with self.set_user(user_email):
            result = save_notification_settings(
                {
                    "email_notifications": True,
                    "reminder_notifications": False,
                    "not_a_real_setting": "should be dropped",
                }
            )
        self.assertTrue(result["success"], msg=result)
        stored = frappe.parse_json(
            frappe.db.get_value("Member", self.member.name, "payment_notification_preferences")
        )
        self.assertEqual(
            stored,
            # cbool (not bool()) normalizes to 0/1 -- see save_notification_settings.
            {"email_notifications": 1, "reminder_notifications": 0},
        )

    def test_save_notification_settings_ignores_member_override(self):
        """A caller cannot use the ``member`` frontend sends to edit someone else's row.

        The frontend always sends a ``member`` arg alongside ``settings``
        (templates/pages/payment_dashboard.html:1720-1721); frappe.call() drops
        any kwarg the target function doesn't declare, so this pins that
        save_notification_settings never grows a ``member`` parameter that
        would let a caller edit someone else's preferences.
        """
        other_member = self.create_test_member(first_name="Other", last_name="PayDash")
        user_email = self._admin_user_linked_to_member()
        with self.set_user(user_email):
            result = frappe.call(
                save_notification_settings,
                settings={"email_notifications": True},
                member=other_member.name,
            )
        self.assertTrue(result["success"], msg=result)
        self.assertIsNone(
            frappe.db.get_value("Member", other_member.name, "payment_notification_preferences")
        )
        self.assertIsNotNone(
            frappe.db.get_value("Member", self.member.name, "payment_notification_preferences")
        )

    # ------------------------------------------------------------------
    # retry_failed_payment
    # ------------------------------------------------------------------
    def test_retry_failed_payment_invoice_not_found(self):
        result = retry_failed_payment("ACC-SINV-DOES-NOT-EXIST")
        self.assertFalse(result["success"])
        self.assertIn("not found", (result["error"]["message"] or "").lower())

    # ------------------------------------------------------------------
    # cross-member ownership (#957-adjacent): a caller-supplied `member` must
    # be the caller's own record unless the caller holds an admin role.
    # ------------------------------------------------------------------
    def _board_member_user(self):
        """A non-admin user whose Role Profile clears the HIGH security level.

        "Verenigingen Chapter Board Member" is a real, common elected role
        that satisfies Rule 4 of the authorization policy (HIGH access via
        role profile), but holds none of Roles.ADMIN_ROLES -- see
        role_profile_helper.py's docstring for the Rule-5 cap this works
        around. That security-LEVEL check is orthogonal to member OWNERSHIP,
        which is what this test targets.
        """
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        user_email = f"board.probe.{self.member.name}@example.com".lower()
        if not frappe.db.exists("User", user_email):
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": user_email,
                    "first_name": "Board",
                    "last_name": "Probe",
                    "send_welcome_email": 0,
                    "roles": [{"role": "Verenigingen Member"}],
                }
            ).insert()
        grant_matching_role_profiles(user_email, "Verenigingen Chapter Board Member")

        attacker_member = self.create_test_member(first_name="Board", last_name="Probe", status="Active")
        frappe.db.set_value("Member", attacker_member.name, "user", user_email)

        from verenigingen.utils.constants import Roles

        self.assertFalse(
            set(frappe.get_roles(user_email)) & Roles.ADMIN_ROLES,
            "test setup: attacker must NOT hold an admin role",
        )
        return user_email, attacker_member.name

    def test_get_dashboard_data_refuses_cross_member_for_non_admin_board_role(self):
        user_email, _attacker_member = self._board_member_user()
        with self.set_user(user_email):
            result = get_dashboard_data(self.member.name)
        self.assertFalse(result["success"], msg=result)
        self.assertIn("permission", (result["error"]["message"] or "").lower())

    def test_get_dashboard_data_allows_own_member_for_non_admin_board_role(self):
        # Same non-admin board-profile user, reading their OWN dashboard, must
        # still succeed -- the ownership fix must not break self-service.
        user_email, attacker_member = self._board_member_user()
        with self.set_user(user_email):
            result = get_dashboard_data(attacker_member)
        self.assertTrue(result["success"], msg=result)

    def test_get_next_payment_refuses_cross_member_for_non_admin_board_role(self):
        # get_next_payment resolves `member` itself rather than going through
        # validate_member_exists -- a separate code path, needs its own test.
        user_email, _attacker_member = self._board_member_user()
        with self.set_user(user_email):
            result = get_next_payment(self.member.name)
        self.assertFalse(result["success"], msg=result)
        self.assertIn("permission", (result["error"]["message"] or "").lower())

    # ------------------------------------------------------------------
    # #1314: existence oracle. get_doc-before-permission-check let an
    # unauthorized caller tell "id doesn't exist" from "id exists but isn't
    # mine" apart -- for validate_member_exists (used by get_dashboard_data,
    # get_payment_method, get_payment_history, get_mandate_history,
    # get_payment_schedule), get_next_payment (its own code path),
    # retry_failed_payment (Sales Invoice id) and download_payment_receipt
    # (Payment Entry id). Each fix must make BOTH outcomes identical (same
    # exception type/message, or same OperationResult) for an unauthorized
    # caller, while a genuine owner or admin/staff still gets in.
    # ------------------------------------------------------------------

    def test_validate_member_exists_unauthorized_cannot_distinguish_unknown_from_foreign(self):
        """A non-admin board-profile user who is not the target member must get
        the IDENTICAL refusal (exception type AND message) for an unknown member
        id and an existing-but-foreign one -- otherwise the response shape leaks
        whether a Member id exists."""
        user_email, _attacker_member = self._board_member_user()

        def _call(member_id):
            with self.set_user(user_email):
                try:
                    validate_member_exists(member_id)
                    return (None, None)
                except Exception as e:
                    return (type(e), str(e))

        unknown = _call("MEMBER-DOES-NOT-EXIST-XYZ-1314")
        # self.member exists but is not the board-profile probe's own record.
        foreign = _call(self.member.name)

        self.assertEqual(unknown, foreign)
        self.assertIs(unknown[0], frappe.PermissionError)

    def test_get_next_payment_unauthorized_cannot_distinguish_unknown_from_foreign(self):
        """get_next_payment resolves `member` itself (not via validate_member_exists)
        and used to reveal a missing id as a silent success ("No member found for
        current user") while an existing-but-foreign id failed with a permission
        message -- distinguishable outcomes for an unauthorized caller."""
        user_email, _attacker_member = self._board_member_user()

        with self.set_user(user_email):
            unknown = get_next_payment("MEMBER-DOES-NOT-EXIST-XYZ-1314")
            foreign = get_next_payment(self.member.name)

        self.assertEqual(self._op_result_shape(unknown), self._op_result_shape(foreign))
        self.assertFalse(unknown["success"], msg=unknown)
        self.assertIn("permission", (unknown["error"]["message"] or "").lower())

    # ------------------------------------------------------------------
    # retry_failed_payment (Sales Invoice id) -- #1314
    # ------------------------------------------------------------------

    def _retry_probe_user(self):
        """A caller with a CRITICAL-capable Role Profile but no Sales Invoice write access --
        the unauthorized shape retry_failed_payment's own check (frappe.has_permission("Sales
        Invoice", "write") or invoice ownership) cares about.

        retry_failed_payment is LOW tier since #2596 (it was @critical_api), so the tier no
        longer matters to it. The probe must be neither the invoice's owner nor in
        Roles.PAYMENT_RETRY_ON_BEHALF_ROLES, so only the OWNERSHIP branch can let it through. It was a
        National Board Member while the endpoint also asked Sales Invoice write; that profile carries the
        Staff role, and the role now decides, so it may retry for a member. A chapter board member may not.
        """
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
        from verenigingen.utils.constants import Roles

        user_email = f"retry.probe.{self.member.name}@example.com".lower()
        if not frappe.db.exists("User", user_email):
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": user_email,
                    "first_name": "National",
                    "last_name": "BoardProbe",
                    "send_welcome_email": 0,
                    "roles": [{"role": "Verenigingen Member"}],
                }
            ).insert()
        grant_matching_role_profiles(user_email, "Verenigingen Chapter Board Member")

        attacker_member = self.create_test_member(
            first_name="National", last_name="BoardProbe", status="Active"
        )
        frappe.db.set_value("Member", attacker_member.name, "user", user_email)

        with self.set_user(user_email):
            self.assertFalse(
                frappe.has_permission("Sales Invoice", "write"),
                "test setup: probe must NOT have Sales Invoice write access",
            )
            self.assertFalse(
                Roles.PAYMENT_RETRY_ON_BEHALF_ROLES & set(frappe.get_roles()), "test setup: probe may retry for others"
            )
        return user_email, attacker_member.name

    def test_retry_failed_payment_unauthorized_cannot_distinguish_unknown_from_foreign(self):
        user_email, _attacker_member = self._retry_probe_user()
        victim_invoice = self.create_test_sales_invoice(self.member.name, grand_total=50.0)
        victim_invoice.db_set("member", self.member.name)

        with self.set_user(user_email):
            unknown = retry_failed_payment("ACC-SINV-DOES-NOT-EXIST-1314")
            foreign = retry_failed_payment(victim_invoice.name)

        self.assertEqual(self._op_result_shape(unknown), self._op_result_shape(foreign))
        self.assertFalse(unknown["success"], msg=unknown)
        self.assertIn("permission", (unknown["error"]["message"] or "").lower())

    def test_retry_failed_payment_allows_own_invoice_for_non_admin_board_role(self):
        """Positive control: the ownership branch (no Sales Invoice write, but
        the invoice IS the caller's own) must still let the caller through --
        the fix must not turn is_owner into unreachable dead code."""
        user_email, attacker_member = self._retry_probe_user()
        own_invoice = self.create_test_sales_invoice(attacker_member, grand_total=50.0)
        own_invoice.db_set("member", attacker_member)

        with self.set_user(user_email):
            result = retry_failed_payment(own_invoice.name)

        # Ownership passes; the call proceeds into the real retry-scheduling
        # logic (which may itself succeed or fail depending on SEPA state) --
        # what matters here is that it is NOT refused for lack of permission.
        if not result["success"]:
            self.assertNotIn("permission", (result["error"]["message"] or "").lower())

    def test_retry_failed_payment_admin_gets_clear_not_found(self):
        """Positive control: a caller who DOES hold Sales Invoice write access
        (ambient Administrator session, same convention as
        test_retry_failed_payment_invoice_not_found) must still get a distinct
        "Invoice not found" for a genuinely missing id."""
        result = retry_failed_payment("ACC-SINV-DOES-NOT-EXIST-1314")
        self.assertFalse(result["success"], msg=result)
        self.assertIn("not found", (result["error"]["message"] or "").lower())

    # ------------------------------------------------------------------
    # Regression guard (PR #1335 review): `member` is a custom, OPTIONAL
    # field on Sales Invoice -- measured on veg11: 3009 of 3471 Sales
    # Invoices have it NULL, 1495 of those outstanding. The first version of
    # the #1314 fix used a single `invoice_member is None` check for BOTH
    # "no such invoice" and "a real invoice whose member is blank", so a
    # staff caller (has_write=True, who never needed ownership at all) got a
    # false "Invoice not found" on a real, common-case invoice.
    # ------------------------------------------------------------------

    def test_retry_failed_payment_staff_succeeds_on_null_member_invoice(self):
        """A real invoice with member=NULL must not read as "doesn't exist"
        for a staff caller (ambient Administrator, has Sales Invoice write)."""
        invoice = self.create_test_sales_invoice(self.member.name, grand_total=50.0)
        invoice.db_set("member", None)

        result = retry_failed_payment(invoice.name)

        # The call must reach the real retry-scheduling logic (which may
        # itself succeed or fail on SEPA-state grounds) -- what must NOT
        # happen is the existence/ownership guard misreporting "not found".
        if not result["success"]:
            self.assertNotIn("not found", (result["error"]["message"] or "").lower())

    def test_retry_failed_payment_unauthorized_null_member_matches_unknown_message(self):
        """A null-member invoice must fail CLOSED for a non-staff caller, with
        the IDENTICAL refusal an unknown id gets -- not a distinguishable
        "not found" that would reopen #1314's oracle for the common
        null-member case."""
        user_email, _attacker_member = self._retry_probe_user()
        invoice = self.create_test_sales_invoice(self.member.name, grand_total=50.0)
        invoice.db_set("member", None)

        with self.set_user(user_email):
            null_member = retry_failed_payment(invoice.name)
            unknown = retry_failed_payment("ACC-SINV-DOES-NOT-EXIST-1314-B")

        self.assertEqual(self._op_result_shape(null_member), self._op_result_shape(unknown))
        self.assertFalse(null_member["success"], msg=null_member)
        self.assertIn("permission", (null_member["error"]["message"] or "").lower())

    def test_retry_failed_payment_null_member_does_not_match_caller_with_no_member(self):
        """The is_owner comparison must not let None == None grant access: a
        caller who resolves to no Member record at all must not match a
        null-member invoice."""
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        user_email = f"nomember.probe.{self.member.name}@example.com".lower()
        if not frappe.db.exists("User", user_email):
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": user_email,
                    "first_name": "NoMember",
                    "last_name": "Probe",
                    "send_welcome_email": 0,
                    "roles": [{"role": "Verenigingen Member"}],
                }
            ).insert()
        # Deliberately NOT linked to any Member record -- get_member_from_user()
        # must resolve to None for this user. The profile must not carry a role that may retry for a
        # member (a national board member's does), or that role would answer instead of the ownership check.
        grant_matching_role_profiles(user_email, "Verenigingen Chapter Board Member")

        invoice = self.create_test_sales_invoice(self.member.name, grand_total=50.0)
        invoice.db_set("member", None)

        with self.set_user(user_email):
            self.assertIsNone(
                get_member_from_user(), "test setup: probe must resolve to no Member record"
            )
            result = retry_failed_payment(invoice.name)

        self.assertFalse(result["success"], msg=result)
        self.assertIn("permission", (result["error"]["message"] or "").lower())

    # ------------------------------------------------------------------
    # download_payment_receipt (Payment Entry id) -- #1314
    # ------------------------------------------------------------------

    def test_download_payment_receipt_unauthorized_cannot_distinguish_unknown_from_foreign(self):
        user_email, attacker_member = self._board_member_user()

        victim_customer = self._ensure_customer()
        victim_payment = self.create_test_payment_entry(
            party_type="Customer", party=victim_customer, paid_amount=25.0
        )

        with self.set_user(user_email):
            unknown = download_payment_receipt("ACC-PAY-DOES-NOT-EXIST-1314")
            foreign = download_payment_receipt(victim_payment.name)

        self.assertEqual(self._op_result_shape(unknown), self._op_result_shape(foreign))
        self.assertFalse(unknown["success"], msg=unknown)
        self.assertIn("permission", (unknown["error"]["message"] or "").lower())

    def test_download_payment_receipt_allows_own_payment(self):
        """Positive control: a caller downloading a receipt for a Payment Entry
        that genuinely belongs to them (party == their own Customer) must clear
        the OWNERSHIP check and reach PDF generation.

        The actual wkhtmltopdf render is stubbed at frappe.utils.pdf.get_pdf --
        the external-binary boundary frappe.get_print(as_pdf=True) calls
        internally (frappe/utils/print_utils.py: `from frappe.utils.pdf import
        get_pdf` then `return get_pdf(html, ...)`), NOT the print-view HTML
        generation above it, so the real ownership/business logic under test
        here still runs unmocked. This mirrors an existing, deliberate pattern
        in this app (verenigingen/tests/setup/__init__.py's
        disable_workflow_action_emails()): the test site's fake host_name
        (frappe.utils.get_url() == "http://test_site_1") has no real listener,
        so wkhtmltopdf's own network fetch for the print HTML's asset URLs
        either errors (measured locally: OSError HostNotFoundError) or hangs
        (measured on CI, PR #1335: the whole shard hung until the 60-minute
        cancellation, with an orphaned wkhtmltopdf process still alive) --
        neither of which this test is about. Tier 1 (tests/backend/unit/):
        the test-quality-enforcer allows all mocks here; the module docstring's
        "NO business-logic mocking" still holds -- get_pdf is Frappe's own
        external-process wrapper, not this app's logic."""
        user_email, attacker_member = self._board_member_user()

        # create_customer() is itself @critical_api-gated; "Verenigingen Chapter
        # Board Member" only clears HIGH/MEDIUM/LOW (see
        # _retry_probe_user's docstring), so this setup step runs
        # under the ambient (Administrator) test session, not the probe user.
        attacker_doc = frappe.get_doc("Member", attacker_member)
        attacker_doc.create_customer()
        attacker_doc.reload()
        own_customer = attacker_doc.customer

        own_payment = self.create_test_payment_entry(
            party_type="Customer", party=own_customer, paid_amount=25.0
        )

        with patch("frappe.utils.pdf.get_pdf", return_value=b"%PDF-1.4 fake receipt"):
            with self.set_user(user_email):
                result = download_payment_receipt(own_payment.name)

        self.assertTrue(result["success"], msg=result)
        self.assertEqual(result["data"]["filename"], f"payment_receipt_{own_payment.name}.pdf")
