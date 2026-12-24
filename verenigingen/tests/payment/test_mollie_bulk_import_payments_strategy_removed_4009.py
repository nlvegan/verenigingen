"""
#4009 (maintainer ruling 2026-12-24): the Mollie bulk import no longer has a "payments" strategy.

It booked one deposit per Mollie payment whatever its status. The strategy is gone, and a
strategy the importer does not know is refused with a message: it must not finish as
"completed" with nothing imported, and must not be run as another strategy.

The HTTP transport is stubbed below every ``requests`` session, so nothing leaves the process
and each test can say which Mollie endpoints were asked.
"""

import re
from datetime import datetime, timezone
from unittest.mock import patch

import frappe

from verenigingen.tests.payment.test_bulk_transaction_importer_sweep import (
    _BulkImporterSweepBase,
    _payment,
)
from verenigingen.tests.support.mollie_transport_stub import stub_mollie_transport
from verenigingen.verenigingen.doctype.mt940_import import mt940_import as controller
from verenigingen.verenigingen_payments.clients.bulk_transaction_importer import (
    estimate_bulk_import_size,
    run_bulk_import,
)

_FROM = "2024-03-01"
_TO = "2024-03-31"
_FROM_DT = datetime(2024, 3, 1, tzinfo=timezone.utc)
_TO_DT = datetime(2024, 3, 31, tzinfo=timezone.utc)

# "payments_only" and "balances_only" are the DocType's words, not the importer's.
_REFUSED_BY_IMPORTER = ("payments", "payments_only", "balances", "nonsense")
_REFUSED_BY_ENDPOINT = ("payments", "payments_only", "nonsense")
_BLANK = ("", None)


class _MollieBulkStrategyBase4009(_BulkImporterSweepBase):
    def setUp(self):
        super().setUp()
        paid = _payment(f"tr_4009_paid_{self.uid}", value="60.00")
        failed = _payment(f"tr_4009_failed_{self.uid}", value="75.00", status="failed")
        settlement = {
            "id": f"stl_4009_{self.uid}",
            "reference": f"ref-4009-{self.uid}",
            "amount": {"value": "58.50", "currency": "EUR"},
            "settledAt": "2024-03-12T00:00:00.000Z",
        }
        self.requested_paths = stub_mollie_transport(
            self, {"payments": [paid, failed], "settlements": [settlement]}
        )

    def _booked(self):
        """Deposits this test's own payments and settlement led to."""
        return frappe.get_all(
            "Bank Transaction",
            filters={"reference_number": ["like", f"%_4009_%{self.uid}"], "docstatus": ["!=", 2]},
            pluck="deposit",
        )

    def _import_records(self):
        return frappe.get_all(
            "MT940 Import", filters={"bank_account": self.bank_account}, pluck="name", order_by="name asc"
        )

    def _assert_nothing_happened(self, records_before):
        self.assertEqual(self.requested_paths, [])
        self.assertEqual(self._booked(), [])
        self.assertEqual(self._import_records(), records_before)


class TestImporterRefusesUnknownStrategies4009(_MollieBulkStrategyBase4009):
    def test_import_refuses_before_asking_mollie_or_writing_anything(self):
        before = self._import_records()
        for strategy in _REFUSED_BY_IMPORTER:
            with self.subTest(strategy=strategy):
                with self.assertRaises(frappe.ValidationError) as refused:
                    self.imp.import_transactions(
                        _FROM_DT, _TO_DT, strategy, self.company, self.bank_account
                    )
                self.assertIn(f'"{strategy}"', str(refused.exception))
                self.assertIn("hybrid, settlements", str(refused.exception))
                self._assert_nothing_happened(before)

    def test_estimate_refuses_instead_of_answering_zero(self):
        for strategy in _REFUSED_BY_IMPORTER:
            with self.subTest(strategy=strategy):
                with self.assertRaises(frappe.ValidationError):
                    self.imp.estimate_import_size(_FROM_DT, _TO_DT, strategy)
        self.assertIn('"payments"', estimate_bulk_import_size(_FROM, _TO, "payments")["error"])
        self.assertEqual(self.requested_paths, [])

    def test_endpoint_reports_failed_with_the_reason(self):
        self.expectErrorLog("Bulk Import API")
        before = self._import_records()
        result = run_bulk_import(_FROM, _TO, "payments", self.company, self.bank_account)
        self.assertEqual(result["status"], "failed")
        self.assertIn('"payments"', result["error"])
        self._assert_nothing_happened(before)

    def test_control_supported_strategies_book_the_settlement_and_never_ask_for_payments(self):
        default = run_bulk_import(_FROM, _TO, company=self.company, bank_account=self.bank_account)
        self.assertEqual((default["strategy"], default["status"]), ("hybrid", "completed"))
        self.assertEqual(self._booked(), [58.5])
        self.imp.import_transactions(_FROM_DT, _TO_DT, "settlements", self.company, self.bank_account)
        self.assertEqual(self._booked(), [58.5])
        self.assertEqual(self.requested_paths, ["/v2/settlements", "/v2/settlements"])

    def test_blank_strategy_means_hybrid_for_the_import_and_the_estimate(self):
        for blank in _BLANK:
            with self.subTest(strategy=blank):
                result = run_bulk_import(_FROM, _TO, blank, self.company, self.bank_account)
                self.assertEqual((result["strategy"], result["status"]), ("hybrid", "completed"))
                estimate = estimate_bulk_import_size(_FROM, _TO, blank)
                self.assertEqual((estimate["strategy"], estimate["settlements_count"]), ("hybrid", 1))
        self.assertEqual(self._booked(), [58.5])


class TestImportDocumentStrategies4009(_MollieBulkStrategyBase4009):
    def setUp(self):
        super().setUp()
        # Validate against the options this branch ships, also on a site not migrated to them yet.
        shipped = frappe.get_file_json(
            frappe.get_app_path(
                "verenigingen", "verenigingen", "doctype", "mt940_import", "mt940_import.json"
            )
        )
        self.options = next(
            f["options"] for f in shipped["fields"] if f["fieldname"] == "mollie_import_strategy"
        )
        field = frappe.get_meta("MT940 Import").get_field("mollie_import_strategy")
        options = patch.object(field, "options", self.options)
        options.start()
        self.addCleanup(options.stop)

    def _create(self, strategy):
        result = controller.create_mollie_bulk_import(_FROM, _TO, strategy, self.company, self.bank_account)
        if result.get("import_doc_name"):
            self.created_records.append(("MT940 Import", result["import_doc_name"]))
        return result

    def _legacy_record(self, docstatus=0):
        """An import stored while "payments_only" was still an option."""
        name = self._create("hybrid")["import_doc_name"]
        frappe.db.set_value(
            "MT940 Import", name, {"mollie_import_strategy": "payments_only", "docstatus": docstatus}
        )
        return frappe.get_doc("MT940 Import", name)

    def test_create_refuses_instead_of_making_a_hybrid_import(self):
        self.expectErrorLog("Mollie Bulk Import Creation")
        before = self._import_records()
        for strategy in _REFUSED_BY_ENDPOINT:
            with self.subTest(strategy=strategy):
                result = self._create(strategy)
                self.assertFalse(result["success"], result)
                self.assertIn(f'"{strategy}"', result["error"])
                self.assertEqual(self._import_records(), before)

    def test_create_takes_a_blank_strategy_as_hybrid(self):
        for blank in _BLANK:
            with self.subTest(strategy=blank):
                created = self._create(blank)
                self.assertTrue(created["success"], created)
                self.assertEqual(
                    frappe.db.get_value(
                        "MT940 Import", created["import_doc_name"], "mollie_import_strategy"
                    ),
                    "hybrid",
                )

    def test_every_offered_strategy_is_accepted_and_runs(self):
        """The DocType's options and the /mt940_import page's options, from the shipped files."""
        page = frappe.read_file(
            frappe.get_app_path("verenigingen", "templates", "pages", "mt940_import.html"), raise_not_found=True
        )
        select = re.search(r'<select[^>]*id="mollie_strategy".*?</select>', page, re.S).group(0)
        on_page = re.findall(r'<option value="([^"]+)"', select)
        self.assertEqual(on_page, ["hybrid", "settlements"])
        self.assertEqual(self.options.split("\n"), ["hybrid", "balances_only"])
        for strategy in on_page + self.options.split("\n"):
            with self.subTest(strategy=strategy):
                created = self._create(strategy)
                self.assertTrue(created["success"], created)
                doc = frappe.get_doc("MT940 Import", created["import_doc_name"])
                self.assertEqual(doc.process_mollie_bulk_import()["status"], "completed")
        self.assertEqual(set(self.requested_paths), {"/v2/settlements"})

    def test_stored_payments_only_draft_opens_but_cannot_be_saved_or_run(self):
        self.expectErrorLog("MT940 Import Submit")
        doc = self._legacy_record()
        before = self._import_records()
        self.assertEqual(doc.mollie_import_strategy, "payments_only")
        with self.assertRaises(frappe.ValidationError) as refused:
            doc.save()
        self.assertIn('"payments_only"', str(refused.exception))

        result = controller.submit_import(doc.name)
        self.assertFalse(result["success"], result)
        self.assertIn('"payments_only"', result["error"])
        self.assertEqual(frappe.db.get_value("MT940 Import", doc.name, "docstatus"), 0)
        self._assert_nothing_happened(before)

        doc = frappe.get_doc("MT940 Import", doc.name)
        doc.mollie_import_strategy = "hybrid"
        doc.save()
        self.assertEqual(
            frappe.db.get_value("MT940 Import", doc.name, "mollie_import_strategy"), "hybrid"
        )

    def test_run_of_a_stored_payments_only_record_is_refused_not_run_as_hybrid(self):
        """Behind the options check, which Frappe skips under ``frappe.flags.in_import``."""
        doc = self._legacy_record()
        before = self._import_records()
        result = doc.process_mollie_bulk_import()
        self.assertFalse(result.get("success"), result)
        self.assertIn('"payments_only"', result.get("message", ""))
        self._assert_nothing_happened(before)

    def test_submitted_payments_only_record_stays_in_the_history_and_can_be_cancelled(self):
        doc = self._legacy_record(docstatus=1)
        history = {row["name"]: row for row in controller.get_mollie_bulk_import_history()}
        self.assertEqual(history[doc.name]["mollie_import_strategy"], "payments_only")
        doc.cancel()
        self.assertEqual(frappe.db.get_value("MT940 Import", doc.name, "docstatus"), 2)
