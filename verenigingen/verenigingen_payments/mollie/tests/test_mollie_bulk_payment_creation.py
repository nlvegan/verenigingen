"""
Integration coverage for
``verenigingen/templates/pages/mollie_bulk_payment_creation.py``.

This admin page turns a CSV upload into Mollie subscriptions charged against
members' SEPA mandates. It is financially sensitive and was 0% covered. The
entry points are:

  - ``get_context``           - page render + role gate
  - ``has_admin_access``      - role allow/deny logic
  - ``sanitize_csv_field``    - CSV-injection escaping (pure)
  - ``validate_csv_members``  - parse CSV, validate each member + mandate
                                (NO payment creation, reads REAL Member/Mandate)
  - ``create_bulk_payments``  - create Mollie subscriptions in bulk
  - ``get_webhook_url``       - configured webhook URL

Test philosophy (this repo runs an aggressive test-quality-enforcer):
  - ONLY the Mollie SDK boundary is faked. ``FakeSDKClient`` records the calls
    made against it and returns realistic Mollie-shaped objects. No network is
    touched and no live Mollie credentials are needed - the same proven seam as
    ``tests/test_mollie_debug_service.py``: patch
    ``MollieSettings.get_mollie_client`` (so ``sdk_client`` is the fake) and
    ``MollieClient._get_api_key``.
  - The DocType side runs for real: ``validate_csv_members`` looks up REAL
    Member records (with/without a stored ``mollie_mandate_id``) and the
    assertions check the actual classification (valid vs warning vs error) and
    the per-member payload the create path forwards to the SDK.

Hence the integration name (no ``_unit`` suffix).
"""

import json
from unittest.mock import patch

import frappe
from mollie.api.objects.subscription import Subscription

# ---------------------------------------------------------------------------
# Module under test.
# ---------------------------------------------------------------------------
import verenigingen.templates.pages.mollie_bulk_payment_creation as page
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.mollie_sdk_pages import SdkPage

# ---------------------------------------------------------------------------
# Patch seam (proven). MollieClient.__init__ reads the API key directly, and
# ``sdk_client`` lazily calls MollieSettings.get_mollie_client(); patching both
# lets a real MollieClient be constructed wired to the fake SDK. The page's own
# duplicate-check path calls ``Mollie Settings.get_mollie_client()`` directly,
# which the first patch also covers.
# ---------------------------------------------------------------------------
_GET_MOLLIE_CLIENT = (
    "verenigingen.verenigingen_payments.doctype.mollie_settings."
    "mollie_settings.MollieSettings.get_mollie_client"
)
_GET_API_KEY = "verenigingen.verenigingen_payments.mollie.core.client.MollieClient._get_api_key"

_VALID_IBAN = "NL91ABNA0417164300"


# ---------------------------------------------------------------------------
# Fake Mollie SDK.
#
# Mock justified: the Mollie SDK is a third-party HTTP client for an external
# payment API; it cannot run in tests. This fake mimics only the small slice of
# the SDK surface the page touches (customers.get -> mandates/subscriptions)
# and records create/list calls for assertion.
# ---------------------------------------------------------------------------


# Rows with an unquoted comma that still fit the header, as (columns, cells) after the id columns, and
# the same row as it should be written. Both Mollie pages refuse the first and accept the second.
ROWS_SPLIT_BY_A_COMMA_4799 = (
    ("amount,description", "42,50 EUR", "42.50,EUR"),
    ("amount,description", "42,50 EUR,", "42.50,EUR"),
    ("amount,description", "42,5 euro per maand", "42.50,per maand"),
    ("amount,description", "42,50€", "42.50,"),
    ("amount,description", "1,250.00 EUR", "1250.00,EUR"),
    ("amount,description", "1250,5000", "1250.50,"),
    ("description,amount,note", "Dues, 2025,1250", '"Dues, 2025",1250,'),
    ("name,amount,note", "Jansen, 12,1250,", '"Jansen, 12",1250,'),
    ("amount,description", "42,12345", "42.00,12345"),
)


class _Recorder:
    def __init__(self):
        self.subscriptions_created = []  # list of (customer_id, data)
        self.customers_fetched = []
        self.subscription_lists = []
        self.idempotency_keys = []  # key sent with each create (parallel to subscriptions_created)


class _Sub(Subscription):
    """A REAL mollie SDK ``Subscription`` (a dict subclass), not a hand-rolled attribute bag.

    The page reads these objects with the SDK's snake_case properties; the API's own
    camelCase keys (``startDate``) are dict keys, NOT attributes. The previous fake set
    ``self.startDate`` as an attribute, which real objects never have, and so hid #4010
    (the duplicate guard read ``getattr(sub, "startDate")`` and was always None).
    """

    def __init__(self, sub_id="sub_FAKE0001", status="active", amount=None, start_date=None):
        super().__init__(
            {
                "resource": "subscription",
                "id": sub_id,
                "status": status,
                "amount": amount if amount is not None else {"value": "25.00", "currency": "EUR"},
                "interval": "1 month",
                "description": "Fake subscription",
                "createdAt": "2025-01-01T00:00:00+00:00",
                "startDate": start_date,
                "nextPaymentDate": None,
            },
            None,
        )


class _Mandate:
    def __init__(self, mandate_id="mdt_FAKE0001", status="valid", method="directdebit"):
        self.id = mandate_id
        self.status = status
        self.method = method
        self.created_at = "2025-01-01T00:00:00+00:00"
        self.signature_date = "2024-12-31"
        self.mandate_reference = "REF-001"
        self.details = {
            "consumerName": "Jan Tester",
            "consumerAccount": _VALID_IBAN,
            "consumerBic": "ABNANL2A",
        }


class _SubCollection:
    def __init__(self, recorder, customer_id, subs, raise_on_create=False):
        self._recorder = recorder
        self._customer_id = customer_id
        self._subs = subs
        self._raise_on_create = raise_on_create

    def list(self, limit=None):
        self._recorder.subscription_lists.append(self._customer_id)
        return list(self._subs)

    def get(self, subscription_id):
        for s in self._subs:
            if s.id == subscription_id:
                return s
        return _Sub(sub_id=subscription_id)

    def create(self, data=None, idempotency_key="", **params):
        self._recorder.subscriptions_created.append((self._customer_id, data))
        self._recorder.idempotency_keys.append(idempotency_key)
        if self._raise_on_create:
            # Simulate the Mollie SDK rejecting the create (e.g. revoked mandate,
            # API 422). The real MollieClient.create_subscription re-raises and the
            # service turns it into an error response.
            raise RuntimeError("Mollie API rejected subscription create")
        return _Sub(sub_id="sub_CREATED1", status="active", start_date=(data or {}).get("startDate"))


class _MandateCollection:
    def __init__(self, mandates):
        self._mandates = mandates

    def list(self):
        return SdkPage(self._mandates)

    def get(self, mandate_id):
        for m in self._mandates:
            if m.id == mandate_id:
                return m
        return _Mandate(mandate_id=mandate_id)


class _FakeCustomer:
    def __init__(self, recorder, customer_id, subs, mandates, raise_on_create=False):
        self.id = customer_id
        self.name = "Test Customer"
        self.email = "customer@example.com"
        self.created_at = "2025-01-01T00:00:00+00:00"
        self.mode = "test"
        self.subscriptions = _SubCollection(recorder, customer_id, subs, raise_on_create=raise_on_create)
        self.mandates = _MandateCollection(mandates)


class _FakeCustomers:
    def __init__(self, recorder, subs, mandates, not_found_ids, raise_on_create=False):
        self._recorder = recorder
        self._subs = subs
        self._mandates = mandates
        self._not_found_ids = not_found_ids or set()
        self._raise_on_create = raise_on_create

    def get(self, customer_id):
        self._recorder.customers_fetched.append(customer_id)
        if customer_id in self._not_found_ids:
            raise RuntimeError(f"No customer exists with token {customer_id}")
        return _FakeCustomer(
            self._recorder, customer_id, self._subs, self._mandates, raise_on_create=self._raise_on_create
        )


class _FakePayments:
    def list(self, **params):
        return []


class FakeSDKClient:
    """Stand-in for ``mollie.api.client.Client``."""

    def __init__(self, subs=None, mandates=None, customer_not_found_ids=None, raise_on_create=False):
        self.recorder = _Recorder()
        subs = subs if subs is not None else []
        mandates = mandates if mandates is not None else [_Mandate()]
        self.customers = _FakeCustomers(
            self.recorder, subs, mandates, customer_not_found_ids, raise_on_create=raise_on_create
        )
        self.payments = _FakePayments()


class _MultiPatch:
    def __init__(self, *patches):
        self._patches = patches

    def __enter__(self):
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


def _patch_sdk(sdk):
    """Route every Mollie SDK access through ``sdk`` (no live credentials)."""
    return _MultiPatch(
        patch(_GET_MOLLIE_CLIENT, return_value=sdk),
        patch(_GET_API_KEY, return_value="test_fake"),
    )


# ---------------------------------------------------------------------------
# Helpers for building future-dated charge dates relative to "now" so the page's
# "must be in the future / within 1 year" checks pass deterministically.
# ---------------------------------------------------------------------------
def _future_date(days=30):
    return frappe.utils.add_days(frappe.utils.nowdate(), days)


class _BulkPageTest(EnhancedTestCase):
    """Common base: administrator user."""

    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")

    def tearDown(self):
        frappe.set_user("Administrator")
        super().tearDown()

    # --- factory helpers (ignore_permissions only lives in helpers) ----------
    def _make_member(self, customer_id, mandate_id=None, status="Active"):
        kwargs = {"mollie_customer_id": customer_id, "status": status}
        if mandate_id is not None:
            kwargs["mollie_mandate_id"] = mandate_id
        return self.create_test_member(**kwargs)

    def _csv(self, *customer_ids, header="customer_id"):
        lines = [header] + list(customer_ids)
        return "\n".join(lines) + "\n"

    def _make_unprivileged_user(self):
        """Create + track a low-privilege Website User (none of the admin roles)."""
        email = f"cdeny-{frappe.generate_hash(length=8)}@example.com"
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "CDeny",
                "send_welcome_email": 0,
                "user_type": "Website User",
            }
        )
        user.insert(ignore_permissions=True)
        self.track_doc("User", user.name)
        return user.name


# ===========================================================================
# sanitize_csv_field - CSV-injection escaping (pure)
# ===========================================================================
class TestSanitizeCsvField(EnhancedTestCase):
    def test_escapes_each_dangerous_leading_char(self):
        for ch in ("=", "+", "-", "@", "\t", "\r"):
            payload = f"{ch}cmd|calc"
            escaped = page.sanitize_csv_field(payload)
            self.assertTrue(
                escaped.startswith("'"),
                f"field starting with {ch!r} must be prefixed with an apostrophe",
            )
            self.assertEqual(escaped, "'" + payload)

    def test_safe_value_is_unchanged(self):
        self.assertEqual(page.sanitize_csv_field("cst_12345"), "cst_12345")
        self.assertEqual(page.sanitize_csv_field("Jan Tester"), "Jan Tester")

    def test_empty_and_falsey_passthrough(self):
        self.assertEqual(page.sanitize_csv_field(""), "")
        self.assertIsNone(page.sanitize_csv_field(None))


# ===========================================================================
# has_admin_access / get_context - role gate
# ===========================================================================
class TestRoleGate(_BulkPageTest):
    def test_administrator_is_allowed(self):
        # setUp already runs as Administrator.
        self.assertTrue(page.has_admin_access())

    def test_plain_member_user_is_denied(self):
        # A user with none of the privileged roles the page requires.
        user = self._make_unprivileged_user()
        with self.set_user(user):
            self.assertFalse(page.has_admin_access())

    def test_get_context_denies_unprivileged_user(self):
        user = self._make_unprivileged_user()
        with self.set_user(user):
            ctx = frappe._dict()
            with self.assertRaises(frappe.PermissionError):
                page.get_context(ctx)

    def test_get_context_allows_administrator(self):
        # setUp already runs as Administrator.
        with _patch_sdk(FakeSDKClient()):
            ctx = frappe._dict()
            returned = page.get_context(ctx)
        self.assertEqual(returned.no_cache, 1)
        self.assertTrue(returned.show_sidebar)


# ===========================================================================
# validate_csv_members - REAL Member + mandate classification (no creation)
# ===========================================================================
class TestValidateCsvMembers(_BulkPageTest):
    def test_member_with_stored_valid_mandate_is_valid(self):
        cid = "cst_VAL0001"
        self._make_member(cid, mandate_id="mdt_VAL0001", status="Active")
        sdk = FakeSDKClient(mandates=[_Mandate("mdt_VAL0001", status="valid")])

        with _patch_sdk(sdk):
            res = page.validate_csv_members(
                self._csv(cid),
                global_charge_date=_future_date(30),
                global_amount="25.00",
                global_description="Dues",
            )

        self.assertEqual(res["status"], "success")
        row = res["results"][0]
        self.assertEqual(row["customer_id"], cid)
        self.assertEqual(row["status"], "valid")
        self.assertTrue(row["mandate_valid"])
        self.assertEqual(row["mandate_id"], "mdt_VAL0001")
        self.assertEqual(row["amount"], 25.0)

    def test_unknown_customer_id_is_error(self):
        # No member exists with this Mollie customer id.
        with _patch_sdk(FakeSDKClient()):
            res = page.validate_csv_members(
                self._csv("cst_NOBODY99"),
                global_charge_date=_future_date(30),
                global_amount="25.00",
            )
        row = res["results"][0]
        self.assertEqual(row["status"], "error")
        self.assertIn("Member not found with this customer ID", row["issues"])

    def test_member_with_invalid_stored_mandate_is_error(self):
        cid = "cst_BADMDT01"
        self._make_member(cid, mandate_id="mdt_BAD0001", status="Active")
        # SDK reports the mandate is invalid (e.g. revoked).
        sdk = FakeSDKClient(mandates=[_Mandate("mdt_BAD0001", status="invalid")])

        with _patch_sdk(sdk):
            res = page.validate_csv_members(
                self._csv(cid),
                global_charge_date=_future_date(30),
                global_amount="25.00",
            )
        row = res["results"][0]
        self.assertEqual(row["status"], "error")
        self.assertFalse(row["mandate_valid"])
        self.assertTrue(any("Mandate status is invalid" in i for i in row["issues"]))

    def test_member_without_stored_mandate_discovers_valid_one_from_mollie(self):
        cid = "cst_DISC0001"
        # No mollie_mandate_id stored -> page falls back to debug_customer() and
        # scans the customer's mandates for a valid one.
        self._make_member(cid, mandate_id=None, status="Active")
        sdk = FakeSDKClient(mandates=[_Mandate("mdt_DISC0001", status="valid")])

        with _patch_sdk(sdk):
            res = page.validate_csv_members(
                self._csv(cid),
                global_charge_date=_future_date(30),
                global_amount="25.00",
            )
        row = res["results"][0]
        self.assertTrue(row["mandate_valid"])
        self.assertEqual(row["mandate_id"], "mdt_DISC0001")
        self.assertTrue(any("Mandate found via Mollie API" in i for i in row["issues"]))

    def test_member_without_mandate_and_none_valid_is_error(self):
        cid = "cst_NOMDT001"
        self._make_member(cid, mandate_id=None, status="Active")
        sdk = FakeSDKClient(mandates=[_Mandate("mdt_X", status="invalid")])

        with _patch_sdk(sdk):
            res = page.validate_csv_members(
                self._csv(cid),
                global_charge_date=_future_date(30),
                global_amount="25.00",
            )
        row = res["results"][0]
        self.assertEqual(row["status"], "error")
        self.assertIn("No valid mandate found", row["issues"])

    def test_inactive_member_is_warning_not_blocking(self):
        cid = "cst_INACT001"
        self._make_member(cid, mandate_id="mdt_INACT01", status="Suspended")
        sdk = FakeSDKClient(mandates=[_Mandate("mdt_INACT01", status="valid")])

        with _patch_sdk(sdk):
            res = page.validate_csv_members(
                self._csv(cid),
                global_charge_date=_future_date(30),
                global_amount="25.00",
            )
        row = res["results"][0]
        # Valid mandate but non-Active status -> warning, with a status issue.
        self.assertEqual(row["status"], "warning")
        self.assertTrue(any("Member status is Suspended" in i for i in row["issues"]))

    def test_missing_amount_is_error(self):
        cid = "cst_NOAMT001"
        self._make_member(cid, mandate_id="mdt_NOAMT01", status="Active")
        sdk = FakeSDKClient(mandates=[_Mandate("mdt_NOAMT01", status="valid")])

        with _patch_sdk(sdk):
            res = page.validate_csv_members(
                self._csv(cid),
                global_charge_date=_future_date(30),
                global_amount="",  # no amount anywhere
            )
        row = res["results"][0]
        self.assertEqual(row["status"], "error")
        self.assertIn("Amount is required", row["issues"])

    def test_member_id_suffix_appended_to_description(self):
        cid = "cst_SUFFIX01"
        member = self._make_member(cid, mandate_id="mdt_SUF0001", status="Active")
        sdk = FakeSDKClient(mandates=[_Mandate("mdt_SUF0001", status="valid")])

        with _patch_sdk(sdk):
            res = page.validate_csv_members(
                self._csv(cid),
                global_charge_date=_future_date(30),
                global_amount="25.00",
                global_description="Dues",
                include_member_id_suffix=True,
            )
        row = res["results"][0]
        self.assertIn("voor lidnummer", row["description"])
        self.assertIn(str(member.member_id), row["description"])

    def test_a_repeated_column_that_is_read_refuses_the_file_4771(self):
        """The last one won: "25.00,250.00" became a valid row of 250.00, or another member was charged."""
        self.expectErrorLog("Bulk payment validation error")
        cid = f"cst_{frappe.generate_hash(length=10)}"
        self._make_member(cid, mandate_id="mdt_REP0001", status="Active")
        first, second = _future_date(30), _future_date(60)
        for header, row, column, positions in (
            ("customer_id,amount,amount", f"{cid},25.00,250.00", "amount", "2, 3"),
            ("customer_id,amount,Amount ", f"{cid},25.00,250.00", "amount", "2, 3"),
            ("customer_id,amount,customer_id", f"cst_other,25.00,{cid}", "customer_id", "1, 3"),
            ("customer_id,charge_date,charge_date", f"{cid},{first},{second}", "charge_date", "2, 3"),
            ("customer_id,description,description", f"{cid},a,b", "description", "2, 3"),
        ):
            with self.subTest(header=header), _patch_sdk(FakeSDKClient(mandates=[_Mandate("mdt_REP0001")])):
                res = page.validate_csv_members(
                    f"{header}\n{row}\n", global_charge_date=first, global_amount="25.00"
                )
                self.assertEqual(res["status"], "error", msg=res)
                self.assertIn(f"'{column}' column occurs more than once (columns {positions})", res["error"])
                # create_bulk_payments gets the rows of this answer, so there is nothing to create.
                self.assertNotIn("results", res)

    def test_a_repeated_column_that_is_not_read_is_accepted_4771(self):
        cid = f"cst_{frappe.generate_hash(length=10)}"
        self._make_member(cid, mandate_id="mdt_REP0002", status="Active")
        with _patch_sdk(FakeSDKClient(mandates=[_Mandate("mdt_REP0002")])):
            res = page.validate_csv_members(
                f"customer_id,amount,note,note,,\n{cid},25.00,a,b,,\n", global_charge_date=_future_date(30)
            )
        self.assertEqual(res["status"], "success", msg=res)
        self.assertEqual([(r["status"], r["amount"]) for r in res["results"]], [("valid", 25.0)])

    def _validate_4799(self, content, global_amount="25.00", global_charge_date=None):
        with _patch_sdk(FakeSDKClient(mandates=[_Mandate("mdt_4799")])):
            return page.validate_csv_members(
                content, global_amount=global_amount, global_charge_date=global_charge_date or _future_date(30)
            )

    def test_columns_are_recognised_in_any_capitals_and_spaces_4799(self):
        """'Amount' was ignored, so each row got the global amount and was valid."""
        cid = f"cst_{frappe.generate_hash(length=10)}"
        self._make_member(cid, mandate_id="mdt_4799", status="Active")
        date = _future_date(60)
        for header in (
            "customer_id,Amount,Charge_Date,Description",
            " Customer_ID , AMOUNT,charge_date ,DESCRIPTION",
            '\ufeffCUSTOMER_ID,"amount ",\u00a0Charge_date,description',
        ):
            with self.subTest(header=header):
                res = self._validate_4799(f"{header}\n{cid},250.00,{date},Dues\n")
                self.assertEqual(res["status"], "success", msg=res)
                row = res["results"][0]
                found = [row[key] for key in ("status", "amount", "charge_date", "description")]
                self.assertEqual(found, ["valid", 250.0, date, "Dues"])
                self.assertEqual(res["unknown_columns"], [])

    def test_a_column_that_only_resembles_one_that_is_read_refuses_the_file_4799(self):
        self.expectErrorLog("Bulk payment validation error")
        cid = f"cst_{frappe.generate_hash(length=10)}"
        self._make_member(cid, mandate_id="mdt_4799", status="Active")
        for resembling, column in (
            ("Amount (EUR)", "amount"),
            ("amount_eur", "amount"),
            ("Ammount", "amount"),
            ("Amout", "amount"),
            ("Bedrag", "amount"),
            ("Total amount 2025", "amount"),
            ("Amt", "amount"),
            ("Contributie", "amount"),
            ("Tarief", "amount"),
            ("Betrag", "amount"),
            ("dues_rate", "amount"),
            ("Amount <b> & co", "amount"),  # not escaped: the page does that
            ("Contributiebedrag", "amount"),
            ("Charge date", "charge_date"),
            ("chargedate", "charge_date"),
            ("Chage_date", "charge_date"),
            ("Date", "charge_date"),
            ("Incassodatum", "charge_date"),
        ):
            with self.subTest(resembling):
                res = self._validate_4799(f"customer_id,{resembling}\n{cid},250.00\n")
                self.assertEqual(res["status"], "error", msg=res)
                self.assertIn(f"'{resembling}'", res["error"])
                self.assertIn(f"'{column}'", res["error"])
                self.assertNotIn("results", res)

    def test_a_missing_customer_id_column_names_the_columns_that_were_found_4799(self):
        for header in ("Customer ID,amount", "customer_id;amount", "klant,amount"):
            with self.subTest(header):
                res = self._validate_4799(f"{header}\ncst_a,250.00\n")
                self.assertEqual(res["status"], "error", msg=res)
                self.assertIn("Required column: customer_id", res["error"])
                self.assertIn(header.split(",")[0], res["error"])

    def test_unknown_columns_are_named_and_do_not_refuse_the_file_4799(self):
        """A resembling column next to the real one is not in doubt either."""
        cid = f"cst_{frappe.generate_hash(length=10)}"
        self._make_member(cid, mandate_id="mdt_4799", status="Active")
        res = self._validate_4799(
            f"customer_id,amount,Account,Birth_date,Discount,amount paid,,\n{cid},250.00,a,b,c,99,,\n"
        )
        self.assertEqual(res["status"], "success", msg=res)
        self.assertEqual(res["results"][0]["amount"], 250.0)
        self.assertEqual(res["unknown_columns"], ["Account", "Birth_date", "Discount", "amount paid"])
        for header, row in (("customer_id,Account,Birth_date,Discount", f"{cid},a,b,c"), ("customer_id", cid)):
            res = self._validate_4799(f"{header}\n{row}\n")
            self.assertEqual(res["results"][0]["amount"], 25.0, msg=res)
            self.assertEqual(res["unknown_columns"], header.split(",")[1:])

    def test_an_amount_that_cannot_be_read_does_not_become_the_global_amount_4799(self):
        cid = f"cst_{frappe.generate_hash(length=10)}"
        self._make_member(cid, mandate_id="mdt_4799", status="Active")
        for text in ("250,00", "€ 250.00", "0", "-5", "nan", "inf", "2_50", "1.250"):
            with self.subTest(text):
                row = self._validate_4799(f'customer_id,amount\n{cid},"{text}"\n')["results"][0]
                self.assertEqual((row["status"], row["amount"]), ("error", None))
                self.assertIn(f"'{text}'", row["issues"][0])
        # The page promises the global amount to a row without an amount.
        for text in ("", " "):
            row = self._validate_4799(f"customer_id,amount\n{cid},{text}\n")["results"][0]
            self.assertEqual((row["status"], row["amount"]), ("valid", 25.0))

    def test_a_row_that_a_comma_has_shifted_is_refused_4799(self):
        """An unquoted '42,50' was a valid row of 42.00, and '1,250.00' one of 1.00."""
        cid = f"cst_{frappe.generate_hash(length=10)}"
        self._make_member(cid, mandate_id="mdt_4799", status="Active")
        date = _future_date(60)
        for header, rest in (
            ("customer_id,amount", "42,50"),
            ("customer_id,amount", "1,250.00"),
            ("customer_id,description,amount", "Dues, 2025,42.50"),
            ("customer_id,description,amount,charge_date", "Dues, 2025,42.50"),
            ("customer_id,description,amount,charge_date", "Dues, 2025,1250.00"),
            ("customer_id,amount,description", "42,50"),
            ("customer_id,amount,description", "42,5"),
            ("customer_id,amount,description", "1,250"),
            ("customer_id,amount,charge_date,description", f"42,50,{date}"),
            ("customer_id,amount,", "42,50"),
            ("customer_id,amount,,", "42.00,,x"),
        ):
            with self.subTest(header=header, rest=rest):
                res = self._validate_4799(f"{header}\n{cid},{rest}\n")
                row = res["results"][0]
                self.assertEqual((row["status"], row["amount"]), ("error", None), msg=row)
                self.assertIn("the row", " ".join(row["issues"]).lower())

    def test_an_amount_split_over_two_columns_is_refused_and_the_advice_repairs_it_4799(self):
        """'42,50 EUR' was a valid row of 42.00, 'Dues, 2025,1250' one of 2025.00."""
        cid = f"cst_{frappe.generate_hash(length=10)}"
        self._make_member(cid, mandate_id="mdt_4799", status="Active")
        for header, split, repaired in ROWS_SPLIT_BY_A_COMMA_4799:
            with self.subTest(header=header, split=split):
                row = self._validate_4799(f"customer_id,{header}\n{cid},{split}\n")["results"][0]
                self.assertEqual((row["status"], row["amount"]), ("error", None), msg=row)
                row = self._validate_4799(f"customer_id,{header}\n{cid},{repaired}\n")["results"][0]
                self.assertEqual((row["status"], row["issues"]), ("valid", []), msg=row)

    def test_a_refused_amount_gives_one_issue_that_says_what_to_do_4799(self):
        cid = f"cst_{frappe.generate_hash(length=10)}"
        self._make_member(cid, mandate_id="mdt_4799", status="Active")
        for rest, part in (
            ("42,50", "Write the amount with a point and two decimals, such as 25.00"),
            ('"42,50",x', "Write it as 1250.00"),
        ):
            with self.subTest(rest):
                row = self._validate_4799(f"customer_id,amount,description\n{cid},{rest}\n")["results"][0]
                self.assertEqual((row["status"], len(row["issues"])), ("error", 1), msg=row)
                self.assertIn(part, row["issues"][0])
        # A row that has no amount at all still says so.
        row = self._validate_4799(f"customer_id\n{cid}\n", global_amount="")["results"][0]
        self.assertEqual((row["status"], row["issues"]), ("error", ["Amount is required"]))

    def test_a_row_that_no_comma_has_shifted_stays_valid_4799(self):
        cid = f"cst_{frappe.generate_hash(length=10)}"
        self._make_member(cid, mandate_id="mdt_4799", status="Active")
        date = _future_date(60)
        for header, rest, amount in (
            ("customer_id,amount", "42.50,,", 42.5),
            ("customer_id,amount,,", "42,,", 42.0),
            ("customer_id,amount,description", "42", 42.0),
            ("customer_id,amount,description", "42,1e kwartaal 2027", 42.0),
            ("customer_id,amount,description", "42,2027", 42.0),
            ("customer_id,amount,description", "42,2 europese lidmaatschappen", 42.0),
            ("customer_id,amount,description", "42,12 termijnen per jaar", 42.0),
            ("customer_id,amount,description", '42.00,"50"', 42.0),
            ("customer_id,amount,charge_date", f"42,{date}", 42.0),
            ("customer_id,description,amount", '"Dues, 2025",42.50', 42.5),
        ):
            with self.subTest(header=header, rest=rest):
                row = self._validate_4799(f"{header}\n{cid},{rest}\n")["results"][0]
                self.assertEqual((row["status"], row["amount"]), ("valid", amount), msg=row)

    def test_a_charge_date_that_cannot_be_used_does_not_become_the_global_date_4799(self):
        cid = f"cst_{frappe.generate_hash(length=10)}"
        self._make_member(cid, mandate_id="mdt_4799", status="Active")
        for text in ("31-12-2099", "x", _future_date(-1), _future_date(500)):
            with self.subTest(text):
                row = self._validate_4799(f"customer_id,charge_date\n{cid},{text}\n")["results"][0]
                self.assertEqual((row["status"], row["charge_date"]), ("error", None), msg=row)
        for text in ("", " "):
            row = self._validate_4799(f"customer_id,charge_date\n{cid},{text}\n")["results"][0]
            self.assertEqual((row["status"], row["charge_date"]), ("valid", _future_date(30)))

    # -- input guards ---------------------------------------------------------
    def test_invalid_interval_rejected(self):
        with _patch_sdk(FakeSDKClient()):
            res = page.validate_csv_members(self._csv("cst_x"), payment_interval="5 months")
        self.assertEqual(res["status"], "error")
        self.assertIn("Invalid interval", res["error"])

    def test_payment_times_below_one_rejected(self):
        with _patch_sdk(FakeSDKClient()):
            res = page.validate_csv_members(self._csv("cst_x"), payment_times=0)
        self.assertEqual(res["status"], "error")
        self.assertIn("at least 1", res["error"])

    def test_payment_times_over_cap_rejected(self):
        with _patch_sdk(FakeSDKClient()):
            res = page.validate_csv_members(self._csv("cst_x"), payment_times=101)
        self.assertEqual(res["status"], "error")
        self.assertIn("cannot exceed 100", res["error"])

    def test_oversized_csv_rejected(self):
        big = "customer_id\n" + ("cst_x\n" * 1) + ("A" * (page.MAX_CSV_SIZE + 10))
        with _patch_sdk(FakeSDKClient()):
            res = page.validate_csv_members(big)
        self.assertEqual(res["status"], "error")
        self.assertIn("too large", res["error"])

    def test_too_many_rows_rejected(self):
        rows = [f"cst_{i}" for i in range(page.MAX_CSV_ROWS + 1)]
        csv_content = self._csv(*rows)
        with _patch_sdk(FakeSDKClient()):
            res = page.validate_csv_members(
                csv_content,
                global_charge_date=_future_date(30),
                global_amount="25.00",
            )
        self.assertEqual(res["status"], "error")
        self.assertIn("Too many rows", res["error"])

    def test_missing_customer_id_column_rejected(self):
        with _patch_sdk(FakeSDKClient()):
            res = page.validate_csv_members("wrong_column\ncst_x\n")
        self.assertEqual(res["status"], "error")
        self.assertIn("Required column: customer_id", res["error"])

    def test_past_global_charge_date_rejected(self):
        past = frappe.utils.add_days(frappe.utils.nowdate(), -5)
        with _patch_sdk(FakeSDKClient()):
            res = page.validate_csv_members(
                self._csv("cst_x"),
                global_charge_date=past,
                global_amount="25.00",
            )
        self.assertEqual(res["status"], "error")
        self.assertIn("must be in the future", res["error"])

    def test_negative_global_amount_rejected(self):
        with _patch_sdk(FakeSDKClient()):
            res = page.validate_csv_members(
                self._csv("cst_x"),
                global_charge_date=_future_date(30),
                global_amount="-10",
            )
        self.assertEqual(res["status"], "error")
        self.assertIn("must be positive", res["error"])

    def test_access_denied_for_unprivileged_user(self):
        # The @high_security_api decorator enforces authentication BEFORE the
        # function body runs and raises a framework PermissionError for a user
        # with no privileged profile/role. (The body's own has_admin_access()
        # guard never executes for such users - the decorator blocks first.)
        self._make_member("cst_VDENY001")
        user = self._make_unprivileged_user()
        with self.set_user(user):
            with _patch_sdk(FakeSDKClient()):
                with self.assertRaises(frappe.PermissionError):
                    page.validate_csv_members(self._csv("cst_VDENY001"))


# ===========================================================================
# create_bulk_payments - stub ONLY the Mollie subscription-creation boundary
# ===========================================================================
class TestCreateBulkPayments(_BulkPageTest):
    def _payment(self, **over):
        base = {
            "customer_id": "cst_CREATE01",
            "member_name": "Jan Tester",
            "amount": 25.0,
            "charge_date": _future_date(30),
            "description": "Membership payment",
            "mandate_id": "mdt_CREATE01",
            "interval": "1 month",
            "times": 1,
        }
        base.update(over)
        return base

    def test_a_refused_row_is_not_paid_and_does_not_stop_the_others_4799(self):
        """amount None raised in the middle of the batch, after earlier payments were created."""
        rows = [
            self._payment(),
            self._payment(status="error"),
            self._payment(amount=None),
            self._payment(amount="42,50"),
            self._payment(amount=float("nan")),
            self._payment(amount=float("inf")),
            self._payment(customer_id="cst_CREATE02", status="valid"),
        ]
        sdk = FakeSDKClient()
        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps(rows))
        self.assertEqual(res["status"], "completed", msg=res)
        self.assertEqual(
            [r["status"] for r in res["results"]], ["success", *["error"] * 5, "success"], msg=res
        )
        self.assertEqual(
            [cid for cid, _data in sdk.recorder.subscriptions_created], ["cst_CREATE01", "cst_CREATE02"]
        )
        json.dumps(res, allow_nan=False)

    def test_creates_subscription_with_correct_payload(self):
        sdk = FakeSDKClient()
        payment = self._payment()
        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps([payment]))

        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["summary"]["success"], 1)
        self.assertEqual(res["summary"]["errors"], 0)
        self.assertEqual(res["summary"]["total_amount"], 25.0)

        # The SDK received exactly one create with the per-member payload.
        self.assertEqual(len(sdk.recorder.subscriptions_created), 1)
        cust, data = sdk.recorder.subscriptions_created[0]
        self.assertEqual(cust, "cst_CREATE01")
        self.assertEqual(data["mandateId"], "mdt_CREATE01")
        self.assertEqual(data["interval"], "1 month")
        self.assertEqual(data["times"], 1)
        self.assertEqual(data["startDate"], payment["charge_date"])
        self.assertEqual(data["amount"], {"currency": "EUR", "value": "25.00"})

        row = res["results"][0]
        self.assertEqual(row["status"], "success")
        self.assertEqual(row["payment_id"], "sub_CREATED1")

    def test_times_defaults_to_one_when_omitted(self):
        # When the per-payment JSON omits ``times`` (e.g. an older frontend, or a
        # row built before the field existed), the create path must default to a
        # single charge - it must NOT fall through to an unlimited subscription.
        sdk = FakeSDKClient()
        payment = self._payment()
        del payment["times"]
        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps([payment]))

        self.assertEqual(res["summary"]["success"], 1)
        _cust, data = sdk.recorder.subscriptions_created[0]
        self.assertEqual(data.get("times"), 1)

    def test_multi_payment_times_forwarded(self):
        # A multi-payment plan selected during validation (e.g. 12 charges) must
        # reach the SDK as times=12 - it must not silently collapse to one.
        sdk = FakeSDKClient()
        payment = self._payment(times=12)
        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps([payment]))

        self.assertEqual(res["summary"]["success"], 1)
        _cust, data = sdk.recorder.subscriptions_created[0]
        self.assertEqual(data["times"], 12)
        self.assertEqual(data["interval"], "1 month")

    def test_service_error_is_reported_and_excluded_from_total(self):
        # When the underlying create fails (SDK rejects it), the row is an error
        # and its amount must NOT inflate the batch total_amount.
        sdk = FakeSDKClient(raise_on_create=True)
        payment = self._payment(amount=25.0)
        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps([payment]))

        # The create was attempted (reached the SDK) but failed.
        self.assertEqual(len(sdk.recorder.subscriptions_created), 1)
        self.assertEqual(res["summary"]["errors"], 1)
        self.assertEqual(res["summary"]["success"], 0)
        self.assertEqual(res["summary"]["total_amount"], 0.0)
        row = res["results"][0]
        self.assertEqual(row["status"], "error")
        self.assertIsNone(row["payment_id"])

    def test_missing_mandate_is_reported_error_without_sdk_call(self):
        sdk = FakeSDKClient()
        payment = self._payment(mandate_id=None)
        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps([payment]))
        self.assertEqual(res["summary"]["errors"], 1)
        self.assertEqual(res["results"][0]["error"], "No valid mandate ID")
        self.assertEqual(len(sdk.recorder.subscriptions_created), 0)

    def test_non_positive_amount_is_reported_error(self):
        sdk = FakeSDKClient()
        payment = self._payment(amount=0)
        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps([payment]))
        self.assertEqual(res["summary"]["errors"], 1)
        self.assertEqual(res["results"][0]["error"], "Invalid amount")
        self.assertEqual(len(sdk.recorder.subscriptions_created), 0)

    def test_missing_charge_date_is_reported_error(self):
        sdk = FakeSDKClient()
        payment = self._payment(charge_date=None)
        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps([payment]))
        self.assertEqual(res["summary"]["errors"], 1)
        self.assertIn("Charge date is required", res["results"][0]["error"])
        self.assertEqual(len(sdk.recorder.subscriptions_created), 0)

    def test_duplicate_subscription_is_skipped(self):
        charge = _future_date(30)
        # An existing ACTIVE subscription with the same start date + amount.
        existing = _Sub(sub_id="sub_EXISTING", status="active", start_date=charge)
        sdk = FakeSDKClient(subs=[existing])
        payment = self._payment(charge_date=charge, amount=25.0)

        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps([payment]))

        self.assertEqual(res["summary"]["skipped"], 1)
        self.assertEqual(res["summary"]["success"], 0)
        row = res["results"][0]
        self.assertEqual(row["status"], "skipped")
        self.assertEqual(row["payment_id"], "sub_EXISTING")
        # No new subscription was created.
        self.assertEqual(len(sdk.recorder.subscriptions_created), 0)

    def test_existing_subscription_with_other_start_date_does_not_block_creation(self):
        # Control (#4010): a real, active subscription for the same amount but another
        # start date is a different charge, so the row must still be created.
        charge = _future_date(30)
        other = _Sub(sub_id="sub_OTHERDATE", status="active", start_date=_future_date(60))
        sdk = FakeSDKClient(subs=[other])

        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps([self._payment(charge_date=charge, amount=25.0)]))

        self.assertEqual(res["summary"]["skipped"], 0)
        self.assertEqual(res["summary"]["success"], 1)
        self.assertEqual(len(sdk.recorder.subscriptions_created), 1)

    def test_existing_subscription_with_other_amount_does_not_block_creation(self):
        charge = _future_date(30)
        other = _Sub(
            sub_id="sub_OTHERAMT",
            status="active",
            start_date=charge,
            amount={"value": "40.00", "currency": "EUR"},
        )
        sdk = FakeSDKClient(subs=[other])

        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps([self._payment(charge_date=charge, amount=25.0)]))

        self.assertEqual(res["summary"]["skipped"], 0)
        self.assertEqual(len(sdk.recorder.subscriptions_created), 1)

    def test_resubmitting_a_bulk_run_creates_no_second_subscription(self):
        # The #4010 harm end to end: after a timeout the operator submits the same run
        # again. The first run's subscription is now listed by Mollie (as a real SDK
        # object); the second run must skip it rather than create another.
        charge = _future_date(30)
        sdk = FakeSDKClient()
        payload = json.dumps([self._payment(charge_date=charge, amount=25.0)])

        with _patch_sdk(sdk):
            first = page.create_bulk_payments(payload)
            self.assertEqual(first["summary"]["success"], 1)
            created_for, data = sdk.recorder.subscriptions_created[0]
            sdk.customers._subs.append(
                _Sub(sub_id="sub_CREATED1", status="active", start_date=data["startDate"], amount=data["amount"])
            )
            second = page.create_bulk_payments(payload)

        self.assertEqual(second["summary"]["skipped"], 1)
        self.assertEqual(second["summary"]["success"], 0)
        self.assertEqual(len(sdk.recorder.subscriptions_created), 1)

    def test_create_sends_a_deterministic_idempotency_key(self):
        # The key the page computes must reach Mollie (it was discarded, #4010): the same
        # customer/amount/date gives the same key, a different date gives a different one.
        sdk = FakeSDKClient()
        same = self._payment(charge_date=_future_date(30), amount=25.0)
        other_date = self._payment(charge_date=_future_date(31), amount=25.0)

        with _patch_sdk(sdk):
            page.create_bulk_payments(json.dumps([same]))
            page.create_bulk_payments(json.dumps([same]))
            page.create_bulk_payments(json.dumps([other_date]))

        keys = sdk.recorder.idempotency_keys
        self.assertEqual(len(keys), 3)
        self.assertTrue(keys[0])
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[0], keys[2])

    def test_cancelled_existing_subscription_does_not_block_creation(self):
        charge = _future_date(30)
        cancelled = _Sub(sub_id="sub_CANCELLED", status="canceled", start_date=charge)
        sdk = FakeSDKClient(subs=[cancelled])
        payment = self._payment(charge_date=charge, amount=25.0)

        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps([payment]))

        # Cancelled sub is ignored -> a fresh subscription is created.
        self.assertEqual(res["summary"]["success"], 1)
        self.assertEqual(len(sdk.recorder.subscriptions_created), 1)

    def test_mixed_batch_counts_success_and_error(self):
        sdk = FakeSDKClient()
        good = self._payment(customer_id="cst_GOOD", mandate_id="mdt_GOOD")
        bad = self._payment(customer_id="cst_BAD", mandate_id=None)
        with _patch_sdk(sdk):
            res = page.create_bulk_payments(json.dumps([good, bad]))
        self.assertEqual(res["summary"]["total"], 2)
        self.assertEqual(res["summary"]["success"], 1)
        self.assertEqual(res["summary"]["errors"], 1)

    def test_empty_payload_rejected(self):
        with _patch_sdk(FakeSDKClient()):
            res = page.create_bulk_payments("")
        self.assertEqual(res["status"], "error")
        self.assertIn("Payments data is required", res["error"])

    def test_oversized_payload_rejected(self):
        big = "[" + ("0" * (page.MAX_PAYMENTS_PAYLOAD_SIZE + 10)) + "]"
        with _patch_sdk(FakeSDKClient()):
            res = page.create_bulk_payments(big)
        self.assertEqual(res["status"], "error")
        self.assertIn("payload too large", res["error"])

    def test_invalid_json_rejected(self):
        with _patch_sdk(FakeSDKClient()):
            res = page.create_bulk_payments("{not json")
        self.assertEqual(res["status"], "error")
        self.assertIn("Invalid JSON", res["error"])

    def test_access_denied_for_unprivileged_user(self):
        user = self._make_unprivileged_user()
        with self.set_user(user):
            # @high_security_api blocks the unprivileged caller at the decorator
            # boundary, before the body's has_admin_access() guard.
            with _patch_sdk(FakeSDKClient()):
                with self.assertRaises(frappe.PermissionError):
                    page.create_bulk_payments(json.dumps([self._payment()]))


# ===========================================================================
# get_webhook_url - environment parameter from Mollie Settings
# ===========================================================================
class TestGetWebhookUrl(_BulkPageTest):
    def test_url_targets_webhook_method_and_has_env_param(self):
        url = page.get_webhook_url()
        # The webhook endpoint lives at mollie.api.webhooks.mollie_payment_webhook;
        # the old verenigingen.utils.payment_gateways path never existed (it was the
        # 404 bug fixed in 54e5009c). Assert the real, whitelisted endpoint.
        self.assertIn(
            "/api/method/verenigingen.verenigingen_payments.mollie.api.webhooks.mollie_payment_webhook",
            url,
        )
        self.assertRegex(url, r"\?env=(test|live)$")
