"""
Unit coverage for the Mollie Subscription Recreation admin tool — no Mollie key,
no network. Runs in CI.

verenigingen/templates/pages/mollie_subscription_recreation.py is real operational
code (a CSV-driven tool that cancels and recreates broken Mollie subscriptions with
corrected next-invoice dates). The bulk of its logic is pure and side-effect-free
and is tested here directly:

- parse_amount_string        : tolerant amount parsing across Mollie's formats
- sanitize_csv_field         : CSV-injection guard (formula-prefix escaping)
- sanitize_description       : None/blank -> default; trims
- generate_unique_description: suffix / timestamp uniqueness
- retry_api_call             : exponential-backoff retry wrapper
- has_admin_access           : role gate
- get_context                : permission throw + context assembly

The whitelisted endpoints (parse_and_validate_csv / recreate_subscriptions /
export_subscriptions_from_customers) reach Mollie through MollieDebugService. Their
pure early-exit paths (CSV size limits, missing columns, malformed dates, empty
payloads, base64 limits) are tested without any Mollie call; the validation-with-
Mollie path is exercised with the SERVICE BOUNDARY ONLY mocked (debug_subscription /
debug_mandate / debug_customer) — every line of the endpoint's own parsing,
branching and result-assembly logic runs for real.

Mocking note: MollieDebugService is the thin wrapper over the Mollie HTTP SDK; it is
the external boundary, not app business logic, so patching it is the same boundary the
test-quality policy permits for Mollie. Hence the *_unit.py name.
"""

import base64
import json
from unittest.mock import patch

import frappe

from verenigingen.templates.pages import mollie_subscription_recreation as msr
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.mollie.tests.test_mollie_bulk_payment_creation import (
    ROWS_SPLIT_BY_A_COMMA_4799,
)

_SERVICE = "verenigingen.templates.pages.mollie_subscription_recreation.MollieDebugService"


class TestRecreationPureHelpers(EnhancedTestCase):
    """The pure, deterministic helper functions — no Frappe state, no Mollie."""

    # --- parse_amount_string -------------------------------------------------

    def test_parse_amount_eur_suffix(self):
        self.assertEqual(msr.parse_amount_string("25.00 EUR"), 25.0)

    def test_parse_amount_plain_string(self):
        self.assertEqual(msr.parse_amount_string("25.00"), 25.0)

    def test_parse_amount_float(self):
        self.assertEqual(msr.parse_amount_string(25.0), 25.0)

    def test_parse_amount_none_is_zero(self):
        self.assertEqual(msr.parse_amount_string(None), 0.0)

    def test_parse_amount_garbage_is_zero(self):
        self.assertEqual(msr.parse_amount_string("not-a-number"), 0.0)

    def test_parse_amount_empty_string_is_zero(self):
        self.assertEqual(msr.parse_amount_string(""), 0.0)

    # --- sanitize_csv_field --------------------------------------------------

    def test_sanitize_csv_escapes_formula_prefixes(self):
        for dangerous in ("=cmd", "+1", "-2", "@SUM", "\tx", "\rx"):
            escaped = msr.sanitize_csv_field(dangerous)
            self.assertTrue(escaped.startswith("'"), f"{dangerous!r} not escaped")

    def test_sanitize_csv_leaves_safe_value(self):
        self.assertEqual(msr.sanitize_csv_field("Monthly dues"), "Monthly dues")

    def test_sanitize_csv_empty_passthrough(self):
        self.assertEqual(msr.sanitize_csv_field(""), "")

    # --- sanitize_description ------------------------------------------------

    def test_sanitize_description_default_on_none(self):
        self.assertEqual(msr.sanitize_description(None), "Membership dues")

    def test_sanitize_description_default_on_blank(self):
        self.assertEqual(msr.sanitize_description("   "), "Membership dues")

    def test_sanitize_description_trims(self):
        self.assertEqual(msr.sanitize_description("  Annual fee  "), "Annual fee")

    # --- generate_unique_description -----------------------------------------

    def test_generate_unique_description_with_custom_suffix(self):
        self.assertEqual(msr.generate_unique_description("Dues", "renewal"), "Dues (renewal)")

    def test_generate_unique_description_defaults_to_timestamp(self):
        result = msr.generate_unique_description("Dues")
        self.assertTrue(result.startswith("Dues (updated "))
        self.assertTrue(result.endswith(")"))

    # --- retry_api_call ------------------------------------------------------

    def test_retry_api_call_returns_first_success(self):
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            return "ok"

        self.assertEqual(msr.retry_api_call(fn, max_attempts=3), "ok")
        self.assertEqual(calls["n"], 1)

    def test_retry_api_call_retries_then_succeeds(self):
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            if calls["n"] < 3:
                raise RuntimeError("transient")
            return "recovered"

        # backoff_factor 0 -> no real sleep delay (2**attempt * 0 == 0).
        self.assertEqual(msr.retry_api_call(fn, max_attempts=3, backoff_factor=0.0), "recovered")
        self.assertEqual(calls["n"], 3)

    def test_retry_api_call_raises_after_exhausting_attempts(self):
        def fn():
            raise ValueError("always fails")

        with self.assertRaises(ValueError):
            msr.retry_api_call(fn, max_attempts=2, backoff_factor=0.0)


class TestRecreationAccessAndContext(EnhancedTestCase):
    """Role gate + get_context, run as real users."""

    def setUp(self):
        super().setUp()
        # Real privileged (non-superuser) account: the tool is open to
        # Verenigingen Staff. Test the real role boundary, not the Administrator
        # superuser.
        self.privileged_user = self.create_test_user(
            f"msr-priv-{frappe.generate_hash(length=6)}@test.com", roles=["Verenigingen Staff"]
        )

    def tearDown(self):
        frappe.set_user("Administrator")
        super().tearDown()

    def test_has_admin_access_true_for_privileged_role(self):
        with self.set_user(self.privileged_user.name):
            self.assertTrue(msr.has_admin_access())

    def test_has_admin_access_false_for_guest(self):
        frappe.set_user("Guest")
        self.assertFalse(msr.has_admin_access())

    def test_get_context_throws_for_guest(self):
        frappe.set_user("Guest")
        context = frappe._dict()
        with self.assertRaises(frappe.PermissionError):
            msr.get_context(context)

    def test_get_context_populates_for_privileged_role(self):
        with self.set_user(self.privileged_user.name):
            context = frappe._dict()
            msr.get_context(context)
        self.assertEqual(context.no_cache, 1)
        self.assertTrue(context.show_sidebar)
        self.assertIn("Mollie", context.title)
        self.assertTrue(hasattr(context, "csrf_token"))
        # populate_mollie_context sets these.
        self.assertIn("mollie_configured", context)


class TestRecreationCSVValidationEarlyExits(EnhancedTestCase):
    """parse_and_validate_csv pure-Python guards (no Mollie call reached)."""

    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")

    def tearDown(self):
        frappe.set_user("Administrator")
        super().tearDown()

    def test_rejects_oversize_csv(self):
        huge = "x" * (msr.MAX_CSV_SIZE + 1)
        result = msr.parse_and_validate_csv(huge)
        self.assertEqual(result["status"], "error")
        self.assertIn("too large", result["error"])

    def test_rejects_missing_required_columns(self):
        result = msr.parse_and_validate_csv("foo,bar\n1,2\n")
        self.assertEqual(result["status"], "error")
        self.assertIn("Required columns", result["error"])

    def test_rejects_when_no_valid_rows(self):
        # Header present but rows lack both ids.
        result = msr.parse_and_validate_csv("customer_id,subscription_id\n,\n")
        self.assertEqual(result["status"], "error")
        self.assertIn("No valid rows", result["error"])

    def test_rejects_bad_global_date_format(self):
        csv = "customer_id,subscription_id\ncst_x,sub_y\n"
        result = msr.parse_and_validate_csv(csv, planned_next_invoice_date="01-01-2026")
        self.assertEqual(result["status"], "error")
        self.assertIn("date format", result["error"].lower())


class TestRecreationCSVValidationWithService(EnhancedTestCase):
    """The full parse_and_validate_csv path with only the Mollie SDK boundary mocked."""

    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")

    def tearDown(self):
        frappe.set_user("Administrator")
        super().tearDown()

    def test_valid_active_subscription_with_valid_mandate(self):
        csv = "customer_id,subscription_id\ncst_abc,sub_abc\n"
        with patch(_SERVICE) as MockSvc:
            svc = MockSvc.return_value
            svc.debug_subscription.return_value = {
                "subscription_data": {
                    "amount": "25.00 EUR",
                    "next_payment_date": "2099-02-01",
                    "status": "active",
                    "interval": "1 month",
                    "description": "Monthly dues",
                    "mandate_id": "mdt_abc",
                }
            }
            svc.debug_mandate.return_value = {"mandate_data": {"status": "valid"}}
            result = msr.parse_and_validate_csv(csv, skip_date_validation=True)

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["total_rows"], 1)
        row = result["results"][0]
        self.assertEqual(row["status"], "valid")
        self.assertEqual(row["current_amount"], 25.0)
        self.assertTrue(row["mandate_valid"])

    def test_a_repeated_column_that_is_read_refuses_the_file_4771(self):
        """The last customer_id won, so another customer's subscription could be recreated."""
        for header, column, positions in (
            ("customer_id,subscription_id,customer_id", "customer_id", "1, 3"),
            ("customer_id,subscription_id,Subscription_ID", "subscription_id", "2, 3"),
            ("customer_id,subscription_id,description,description", "description", "3, 4"),
            ("customer_id,subscription_id,next_payment_date,next_payment_date", "next_payment_date", "3, 4"),
        ):
            with self.subTest(header=header), patch(_SERVICE) as MockSvc:
                result = msr.parse_and_validate_csv(f"{header}\ncst_a,sub_a,cst_b,x\n")
                self.assertEqual(result["status"], "error", msg=result)
                self.assertIn(
                    f"'{column}' column occurs more than once (columns {positions})", result["error"]
                )
                self.assertNotIn("results", result)
                MockSvc.return_value.debug_subscription.assert_not_called()

    def test_the_amount_column_is_not_read_so_a_repeat_is_accepted_4771(self):
        with patch(_SERVICE) as MockSvc:
            svc = MockSvc.return_value
            svc.debug_subscription.return_value = {
                "subscription_data": {"amount": "25.00 EUR", "status": "active", "interval": "1 month"}
            }
            result = msr.parse_and_validate_csv(
                "customer_id,subscription_id,amount,amount\ncst_a,sub_a,30.00,300.00\n"
            )
        self.assertEqual(result["status"], "success", msg=result)
        self.assertEqual(result["results"][0]["planned_amount"], 25.0)

    def test_export_refuses_a_repeated_customer_id_4771(self):
        self.expectErrorLog("Export subscriptions error")
        with patch(_SERVICE) as MockSvc:
            result = msr.export_subscriptions_from_customers("customer_id,name,customer_id\ncst_a,Jan,cst_b\n")
            self.assertEqual(result["status"], "error", msg=result)
            self.assertIn("'customer_id' column occurs more than once (columns 1, 3)", result["error"])
            MockSvc.return_value.debug_customer.assert_not_called()

    def _validate_4799(self, content, **kwargs):
        # The subscription's own date lies ahead, so that rows without one can be run
        kwargs.setdefault("skip_date_validation", True)
        with patch(_SERVICE) as MockSvc:
            MockSvc.return_value.debug_subscription.return_value = {
                "subscription_data": {
                    "amount": "25.00 EUR",
                    "status": "active",
                    "description": "Old",
                    "next_payment_date": "2099-03-01",
                }
            }
            return msr.parse_and_validate_csv(content, **kwargs), MockSvc.return_value

    def test_columns_are_recognised_in_any_capitals_and_spaces_4799(self):
        """'Next_Payment_Date' was ignored, so the subscription kept its own date."""
        result, _service = self._validate_4799(
            "Customer_ID, subscription_ID ,Description,NEXT_PAYMENT_DATE\ncst_a,sub_a,New,2099-01-02\n"
        )
        self.assertEqual(result["status"], "success", msg=result)
        row = result["results"][0]
        found = [row[k] for k in ("customer_id", "subscription_id", "planned_description")]
        self.assertEqual(found, ["cst_a", "sub_a", "New"])
        self.assertEqual(row["planned_next_invoice_date"], "2099-01-02")

    def test_a_column_that_only_resembles_the_date_refuses_the_file_4799(self):
        for resembling in ("Next payment date", "next_payment_dat", "next_invoice_date", "Date"):
            with self.subTest(resembling):
                result, service = self._validate_4799(
                    f"customer_id,subscription_id,{resembling}\ncst_a,sub_a,2099-01-02\n"
                )
                self.assertEqual(result["status"], "error", msg=result)
                self.assertIn(f"'{resembling}'", result["error"])
                self.assertIn("'next_payment_date'", result["error"])
                service.debug_subscription.assert_not_called()

    def test_a_row_that_a_comma_has_shifted_is_refused_4799(self):
        """'42,50' gave the description '50' and the global date, with status valid."""
        ids = "customer_id,subscription_id"
        for header, rest in (
            (f"{ids},amount,description", "42,50"),
            (f"{ids},amount,description,next_payment_date", "42,50,New,2099-01-02"),
            (f"{ids},description", "Dues, 2025"),
            (f"{ids},description,", "Dues, 2025"),
        ):
            with self.subTest(header=header, rest=rest):
                result, service = self._validate_4799(
                    f"{header}\ncst_a,sub_a,{rest}\ncst_b,sub_b\n", planned_next_invoice_date="2099-05-05"
                )
                rows = result["results"]
                self.assertEqual([r["customer_id"] for r in rows], ["cst_a", "cst_b"])
                self.assertEqual([r["status"] for r in rows], ["error", "valid"], msg=rows)
                self.assertIn("the row", rows[0]["error"].lower())
                self.assertIsNone(rows[0]["planned_amount"])
                service.debug_subscription.assert_called_once_with("sub_b", "cst_b")

    def test_an_amount_split_over_two_columns_is_refused_and_the_advice_repairs_it_4799(self):
        """The amount is not used here, but '42,50 EUR' made '50 EUR' the new description."""
        for header, split, repaired in ROWS_SPLIT_BY_A_COMMA_4799:
            with self.subTest(header=header, split=split):
                ids = f"customer_id,subscription_id,{header}\ncst_a,sub_a"
                result, service = self._validate_4799(f"{ids},{split}\n")
                self.assertEqual(result["results"][0]["status"], "error", msg=result)
                self.assertIn("Write the amount with a point", result["results"][0]["error"])
                service.debug_subscription.assert_not_called()
                result, _service = self._validate_4799(f"{ids},{repaired}\n")
                self.assertEqual(result["results"][0]["status"], "valid", msg=result)
        for description in ("2027", "1e kwartaal 2027"):
            result, _service = self._validate_4799(
                f"customer_id,subscription_id,amount,description\ncst_a,sub_a,42,{description}\n"
            )
            row = result["results"][0]
            self.assertEqual((row["status"], row["planned_description"]), ("valid", description))

    def test_a_date_that_cannot_be_read_refuses_the_row_4799(self):
        for given in ("", "2099-05-05"):
            with self.subTest(given):
                result, service = self._validate_4799(
                    "customer_id,subscription_id,next_payment_date\ncst_a,sub_a,02-01-2099\n",
                    planned_next_invoice_date=given,
                )
                row = result["results"][0]
                self.assertEqual(row["status"], "error", msg=row)
                self.assertIn("'02-01-2099'", row["error"])
                service.debug_subscription.assert_not_called()

    def test_a_refused_row_is_not_recreated_4799(self):
        """Its old subscription would be cancelled first, before the create fails."""
        result, _service = self._validate_4799(
            "customer_id,subscription_id,next_payment_date\ncst_a,sub_a,x\n"
        )
        row = {**result["results"][0], "current_interval": "1 month", "current_mandate_id": "mdt_a"}
        payload = base64.b64encode(json.dumps([{**row, "mandate_valid": True}]).encode()).decode()
        with patch(_SERVICE) as MockSvc:
            answer = msr.recreate_subscriptions(payload)
            MockSvc.return_value.admin_cancel_subscription.assert_not_called()
        self.assertEqual([r["status"] for r in answer["results"]], ["error"], msg=answer)

    def test_the_export_of_this_page_is_read_back_without_a_refusal_4799(self):
        header = "customer_id,subscription_id,amount,interval,description,next_payment_date,mandate_id"
        for amount in ("42.00", "42"):
            result, _service = self._validate_4799(
                f"{header}\ncst_a,sub_a,{amount},1 month,Dues,2099-01-02,mdt_a\n"
            )
            self.assertEqual(result["results"][0]["status"], "valid", msg=result)

    def test_unknown_columns_are_named_but_not_those_of_the_export_4799(self):
        export = "customer_id,subscription_id,amount,interval,description,next_payment_date,mandate_id"
        result, _service = self._validate_4799(f"{export},Omschrijving\ncst_a,sub_a,1,2,3,,4,5\n")
        self.assertEqual((result["status"], result["unknown_columns"]), ("success", ["Omschrijving"]))

    def test_a_missing_id_column_names_the_columns_that_were_found_4799(self):
        result, _service = self._validate_4799("customer_id,Subscription ID\ncst_a,sub_a\n")
        self.assertEqual(result["status"], "error")
        self.assertIn("Subscription ID", result["error"])

    def test_export_recognises_customer_id_in_any_capitals_and_spaces_4799(self):
        with patch(_SERVICE) as MockSvc:
            MockSvc.return_value.debug_customer.return_value = {"subscriptions": []}
            msr.export_subscriptions_from_customers("Name, Customer_ID\nJan,cst_a\n")
            MockSvc.return_value.debug_customer.assert_called_once_with("cst_a")

    def test_export_refuses_a_customer_id_that_differs_only_in_capitals_4799(self):
        self.expectErrorLog("Export subscriptions error")
        with patch(_SERVICE) as MockSvc:
            result = msr.export_subscriptions_from_customers("customer_id,Customer_ID\ncst_a,cst_b\n")
            self.assertIn("occurs more than once (columns 1, 2)", result["error"])
            MockSvc.return_value.debug_customer.assert_not_called()

    def test_blocks_non_active_subscription(self):
        csv = "customer_id,subscription_id\ncst_abc,sub_abc\n"
        with patch(_SERVICE) as MockSvc:
            svc = MockSvc.return_value
            svc.debug_subscription.return_value = {
                "subscription_data": {
                    "amount": "25.00",
                    "status": "canceled",
                    "interval": "1 month",
                    "description": "Monthly",
                    "mandate_id": None,
                }
            }
            result = msr.parse_and_validate_csv(csv, skip_date_validation=True)

        row = result["results"][0]
        # A non-active subscription is blocked: status flips to "error" and the
        # current status is reported. (The endpoint computes an internal `errors`
        # list but only surfaces `warnings` + `status` in the row, so we assert on
        # what is actually returned.)
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["current_status"], "canceled")

    def test_warns_on_invalid_mandate(self):
        csv = "customer_id,subscription_id\ncst_abc,sub_abc\n"
        with patch(_SERVICE) as MockSvc:
            svc = MockSvc.return_value
            svc.debug_subscription.return_value = {
                "subscription_data": {
                    "amount": "25.00",
                    "status": "active",
                    "interval": "1 month",
                    "description": "Monthly",
                    "mandate_id": "mdt_bad",
                    "next_payment_date": "2099-02-01",
                }
            }
            svc.debug_mandate.return_value = {"mandate_data": {"status": "invalid"}}
            result = msr.parse_and_validate_csv(csv, skip_date_validation=True)

        row = result["results"][0]
        self.assertEqual(row["status"], "warning")
        self.assertFalse(row["mandate_valid"])

    def test_csv_description_override_marks_changed(self):
        csv = "customer_id,subscription_id,description\ncst_abc,sub_abc,Brand new desc\n"
        with patch(_SERVICE) as MockSvc:
            svc = MockSvc.return_value
            svc.debug_subscription.return_value = {
                "subscription_data": {
                    "amount": "25.00",
                    "status": "active",
                    "interval": "1 month",
                    "description": "Old desc",
                    "mandate_id": "mdt_abc",
                }
            }
            svc.debug_mandate.return_value = {"mandate_data": {"status": "valid"}}
            result = msr.parse_and_validate_csv(csv, skip_date_validation=True)

        row = result["results"][0]
        self.assertTrue(row["description_changed"])
        self.assertEqual(row["planned_description"], "Brand new desc")

    def test_propagates_subscription_fetch_error(self):
        csv = "customer_id,subscription_id\ncst_abc,sub_missing\n"
        with patch(_SERVICE) as MockSvc:
            svc = MockSvc.return_value
            svc.debug_subscription.return_value = {"error": "Subscription not found"}
            result = msr.parse_and_validate_csv(csv, skip_date_validation=True)

        row = result["results"][0]
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["error"], "Subscription not found")


class TestRecreateSubscriptionsEarlyExits(EnhancedTestCase):
    """recreate_subscriptions payload-guard paths (base64 decode / size)."""

    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")

    def tearDown(self):
        frappe.set_user("Administrator")
        super().tearDown()

    def test_requires_payload(self):
        result = msr.recreate_subscriptions("")
        self.assertEqual(result["status"], "error")
        self.assertIn("required", result["error"].lower())

    def test_rejects_oversize_encoded_payload(self):
        # Larger than max_encoded_size (MAX_SUBSCRIPTIONS_PAYLOAD_SIZE * 1.4).
        oversize = "A" * (int(msr.MAX_SUBSCRIPTIONS_PAYLOAD_SIZE * 1.4) + 1)
        result = msr.recreate_subscriptions(oversize)
        self.assertEqual(result["status"], "error")
        self.assertIn("too large", result["error"].lower())

    def test_rejects_undecodable_base64(self):
        # Valid-length but not valid base64 of utf-8.
        result = msr.recreate_subscriptions("!!!!notbase64!!!!")
        self.assertEqual(result["status"], "error")
        self.assertIn("decode", result["error"].lower())

    def test_missing_interval_reports_per_row_error(self):
        payload = [
            {
                "customer_id": "cst_abc",
                "subscription_id": "sub_abc",
                "planned_amount": 25.0,
                "planned_next_invoice_date": "2026-02-01",
                # current_interval intentionally omitted
                "current_mandate_id": "mdt_abc",
                "mandate_valid": True,
            }
        ]
        encoded = base64.b64encode(json.dumps(payload).encode()).decode()
        # No Mollie call should be reached: the missing-interval guard fires first,
        # but patch the service anyway so an accidental call can't hit the network.
        with patch(_SERVICE):
            result = msr.recreate_subscriptions(encoded)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["summary"]["errors"], 1)
        self.assertIn("interval", result["results"][0]["error"].lower())


class TestExportSubscriptionsEarlyExits(EnhancedTestCase):
    """export_subscriptions_from_customers guard + assembly paths."""

    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")

    def tearDown(self):
        frappe.set_user("Administrator")
        super().tearDown()

    def test_rejects_missing_customer_id_column(self):
        result = msr.export_subscriptions_from_customers("foo\n1\n")
        self.assertEqual(result["status"], "error")
        self.assertIn("customer_id", result["error"])

    def test_warns_when_no_active_subscriptions(self):
        csv = "customer_id\ncst_abc\n"
        with patch(_SERVICE) as MockSvc:
            svc = MockSvc.return_value
            svc.debug_customer.return_value = {"subscriptions": []}
            result = msr.export_subscriptions_from_customers(csv)
        self.assertEqual(result["status"], "warning")
        self.assertIn("No active subscriptions", result["error"])

    def test_exports_active_subscription_rows(self):
        csv = "customer_id\ncst_abc\n"
        with patch(_SERVICE) as MockSvc:
            svc = MockSvc.return_value
            svc.debug_customer.return_value = {
                "subscriptions": [
                    {
                        "id": "sub_abc",
                        "status": "active",
                        "amount": "25.00 EUR",
                        "interval": "1 month",
                        "description": "Monthly dues",
                        "next_payment_date": "2026-02-01",
                        "mandate_id": "mdt_abc",
                    }
                ]
            }
            result = msr.export_subscriptions_from_customers(csv)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["subscription_count"], 1)
        self.assertIn("sub_abc", result["csv_content"])
        self.assertIn("25.00", result["csv_content"])
