"""#2380: the fake chargeback must have the shape of Mollie's real one.

A real Mollie chargeback has no ``status``; it carries ``createdAt`` and ``reversedAt`` (null until the
dispute is won). A fixture with a ``status`` field teaches tests a shape no booking path reads.
"""

import unittest

from verenigingen.tests.payment.mollie_api_data_factory import MollieApiDataFactory


class TestFactoryChargebackShape2380(unittest.TestCase):
    def test_a_chargeback_has_no_status_field(self):
        for _ in range(20):
            self.assertNotIn("status", MollieApiDataFactory().generate_chargeback_data())

    def test_a_chargeback_is_not_reversed_unless_asked(self):
        for _ in range(20):
            self.assertIsNone(MollieApiDataFactory().generate_chargeback_data()["reversedAt"])

    def test_a_reversed_chargeback_carries_reversed_at(self):
        row = MollieApiDataFactory().generate_chargeback_data(reversed=True)
        self.assertTrue(row["reversedAt"])
