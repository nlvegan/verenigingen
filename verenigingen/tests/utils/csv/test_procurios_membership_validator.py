import unittest
from datetime import date

from verenigingen.utils.csv.data_transformers import map_payment_period_to_billing_frequency
from verenigingen.utils.csv.procurios_membership_validator import (
    ProcuriosMembershipValidator,
)


class TestProcuriosMembershipValidator(unittest.TestCase):
    def setUp(self):
        self.v = ProcuriosMembershipValidator(today=date(2026, 7, 15))

    def _row(self, **over):
        base = {
            "Debiteur Id": "67017",
            "Debiteur Naam": "Amanda de Nijs",
            "Type": "Maandlid",
            "Looptijd": "1 Maand",
            "Ingangsdatum": "2022-11-27",
            "Opgezegd": "",
            "Einddatum": "",
            "Normale prijs (type)": "2.5",
            "Id": "7112",
        }
        base.update(over)
        return base

    def test_required_columns_missing(self):
        missing = self.v.check_required_columns(["Debiteur Id", "Type"])
        self.assertIn("Ingangsdatum", missing)
        self.assertIn("Id", missing)

    def test_active_row(self):
        rows, errors = self.v.validate_and_map([self._row()])
        self.assertEqual(errors, [])
        r = rows[0]
        self.assertEqual(r.debiteur_id, "67017")
        self.assertEqual(r.procurios_membership_id, "7112")
        self.assertEqual(r.status, "Active")
        self.assertEqual(r.payment_period, "Maandelijks")
        self.assertEqual(r.start_date, "2022-11-27")
        self.assertEqual(r.dues_rate, 2.5)
        self.assertIsNone(r.cancellation_date)

    def test_cancelled_row_sets_status_and_date(self):
        rows, _ = self.v.validate_and_map([self._row(Opgezegd="2023-05-01")])
        self.assertEqual(rows[0].status, "Cancelled")
        self.assertEqual(rows[0].cancellation_date, "2023-05-01")

    def test_expired_row_past_einddatum(self):
        rows, _ = self.v.validate_and_map([self._row(Einddatum="2024-01-01")])
        self.assertEqual(rows[0].status, "Expired")
        self.assertEqual(rows[0].cancellation_date, "2024-01-01")

    def test_jaarlid_payment_period(self):
        rows, _ = self.v.validate_and_map([self._row(Type="Jaarlid", Looptijd="1 Jaar")])
        self.assertEqual(rows[0].payment_period, "Jaarlijks")

    def test_duplicate_type_column_takes_membership_type(self):
        # csv.DictReader collapses duplicate headers; validator must read the
        # de-duplicated single "Type" value, not crash.
        rows, _ = self.v.validate_and_map([self._row(Type="Jaarlid")])
        self.assertEqual(rows[0].procurios_type, "Jaarlid")

    def test_extract_membership_types_distinct_sorted(self):
        data = [self._row(), self._row(Type="Jaarlid"), self._row(Type="Maandlid")]
        self.assertEqual(self.v.extract_membership_types(data), ["Jaarlid", "Maandlid"])

    def test_missing_required_value_is_row_error(self):
        rows, errors = self.v.validate_and_map([self._row(**{"Debiteur Id": ""})])
        self.assertEqual(rows, [])
        self.assertTrue(any("Debiteur Id" in e for e in errors))

    def test_comma_decimal_dues_rate(self):
        rows, _ = self.v.validate_and_map([self._row(**{"Normale prijs (type)": "2,5"})])
        self.assertEqual(rows[0].dues_rate, 2.5)

    def test_kwartaal_payment_period(self):
        rows, _ = self.v.validate_and_map([self._row(Type="Kwartaallid", Looptijd="1 Kwartaal")])
        self.assertEqual(rows[0].payment_period, "Kwartaal")

    def test_cancelled_cascade_falls_back_to_einddatum_then_today(self):
        rows, _ = self.v.validate_and_map([self._row(Opgezegd="ja", Einddatum="2023-05-01")])
        self.assertEqual(rows[0].status, "Cancelled")
        self.assertEqual(rows[0].cancellation_date, "2023-05-01")

        rows, _ = self.v.validate_and_map([self._row(Opgezegd="ja", Einddatum="")])
        self.assertEqual(rows[0].status, "Cancelled")
        self.assertEqual(rows[0].cancellation_date, "2026-07-15")

    def test_dues_rate_falls_back_to_abonnement_column(self):
        rows, _ = self.v.validate_and_map(
            [self._row(**{"Normale prijs (type)": "", "Normale prijs (abonnement)": "20"})]
        )
        self.assertEqual(rows[0].dues_rate, 20.0)

    def test_4934_period_texts_and_the_frequency_they_mean(self):
        expected = {
            "Monthly": ["1 Maand", "maand", "per maand", "Maandelijks", "MAANDELIJKS", " 1  maand ", "1maand"],
            "Quarterly": ["3 maanden", "per 3 maanden", "1 Kwartaal", "per kwartaal", "driemaandelijks"],
            "Semi-Annual": ["6 maanden", "half jaar", "per half jaar", "Halfjaar", "halfjaarlijks", "2 kwartalen"],
            "Annual": ["12 maanden", "12 MAANDEN", "1 Jaar", "jaar", "per jaar", "Jaarlijks", "4 kwartalen"],
        }
        for frequency, texts in expected.items():
            for text in texts:
                with self.subTest(looptijd=text):
                    rows, errors = self.v.validate_and_map([self._row(Looptijd=text)])
                    self.assertEqual(errors, [])
                    self.assertEqual(
                        map_payment_period_to_billing_frequency(rows[0].payment_period), frequency
                    )

    def test_4934_a_period_that_cannot_be_billed_is_a_row_error_with_the_text(self):
        for text in [
            "2 maanden", "24 maanden", "2 jaar", "0 maanden", "-1 maand", "1,5 jaar", "13 maanden",
            "maanden", "1 maand of 1 jaar", "onbekend", "4 weken", "eenmalig",
        ]:  # fmt: skip
            with self.subTest(looptijd=text):
                rows, errors = self.v.validate_and_map([self._row(Looptijd=text)])
                self.assertEqual(rows, [])
                self.assertEqual(len(errors), 1)
                self.assertIn(f"Row 2: payment period '{text}'", errors[0])
                self.assertIn("make this membership by hand", errors[0])

    def test_4934_an_empty_period_or_no_column_is_a_row_error(self):
        without_column = self._row()
        del without_column["Looptijd"]
        for row in (self._row(Looptijd="  "), self._row(Looptijd=None), without_column):
            rows, errors = self.v.validate_and_map([row])
            self.assertEqual(rows, [])
            self.assertIn("Row 2: column 'Looptijd' (payment period) is empty", errors[0])

    def test_4934_a_membership_that_ended_needs_no_period(self):
        for ended in ({"Opgezegd": "2023-05-01"}, {"Einddatum": "2024-01-01"}):
            rows, errors = self.v.validate_and_map([self._row(Looptijd="2 jaar", **ended)])
            self.assertEqual(errors, [])
            self.assertEqual(rows[0].payment_period, "")

    def test_4934_only_who_asks_for_it_hears_that_a_period_is_unknown(self):
        for text in ("", None, "onbekend"):
            self.assertIsNone(map_payment_period_to_billing_frequency(text, unknown=None))
            self.assertEqual(map_payment_period_to_billing_frequency(text), "Annual")  # MijnRood relies on it
