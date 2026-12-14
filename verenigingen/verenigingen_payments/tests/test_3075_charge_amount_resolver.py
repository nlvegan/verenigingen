# Copyright (c) 2026, Verenigingen
# License: MIT

"""
One resolver for the Sales Invoice charge-amount rule (#3075).

The rule "a Sales Invoice charges its outstanding_amount; refuse unless docstatus == 1 and
outstanding > 0" lived three times (guest PaymentHook route, MollieGateway, ING). This pins
all three callers to ``charge_amount.sales_invoice_charge_amount``:

* agreement: the same documents give the same figure through every caller;
* delegation: replacing the resolver changes every caller's answer, so a caller that grows
  its own copy again reddens here.

Documents are SimpleNamespace stand-ins carrying only the fields the rule reads (the rule is
pure); the real-invoice flows stay covered by the #2225 / #3023 modules.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from verenigingen.verenigingen_payments.hooks.api import _resolve_reference_amount
from verenigingen.verenigingen_payments.ing_checkout.api.payment import _ing_amount_to_charge
from verenigingen.verenigingen_payments.utils import charge_amount
from verenigingen.verenigingen_payments.utils.payment_gateways import MollieGateway

_RESOLVER = (
    "verenigingen.verenigingen_payments.utils.charge_amount.sales_invoice_charge_amount"
)


def _inv3075(docstatus=1, outstanding=100.0, grand_total=100.0):
    return SimpleNamespace(
        doctype="Sales Invoice", docstatus=docstatus, outstanding_amount=outstanding, grand_total=grand_total
    )


def _via_hooks3075(doc):
    return _resolve_reference_amount("Sales Invoice", doc)


def _via_mollie3075(doc):
    return MollieGateway._amount_to_charge(doc)


def _via_ing3075(doc):
    return _ing_amount_to_charge(doc, 0.01)


CALLERS = {"hooks": _via_hooks3075, "mollie": _via_mollie3075, "ing": _via_ing3075}
# (label, doc, expected charge or None for refusal)
CASES = [
    ("unpaid", _inv3075(outstanding=100.0), 100.0),
    ("partly paid", _inv3075(outstanding=40.0, grand_total=100.0), 40.0),
    ("credit-noted partly", _inv3075(outstanding=25.5, grand_total=100.0), 25.5),
    ("settled", _inv3075(outstanding=0.0), None),
    ("over-credited", _inv3075(outstanding=-5.0), None),
    ("draft mirrors grand_total", _inv3075(docstatus=0, outstanding=100.0), None),
    ("cancelled", _inv3075(docstatus=2, outstanding=100.0), None),
    ("outstanding None", _inv3075(outstanding=None), None),
]


class TestChargeAmountResolver3075(unittest.TestCase):
    def test_resolver_rule(self):
        for label, doc, expected in CASES:
            with self.subTest(label):
                self.assertEqual(charge_amount.sales_invoice_charge_amount(doc), expected)

    def test_every_caller_agrees_with_the_rule(self):
        for name, call in CALLERS.items():
            for label, doc, expected in CASES:
                with self.subTest(caller=name, case=label):
                    got = call(doc)
                    # hooks fails closed with 0.0, the others with None
                    self.assertEqual(got, expected if expected is not None else (0.0 if name == "hooks" else None))

    def test_every_caller_delegates_to_the_resolver(self):
        sentinel = 123.45
        for name, call in CALLERS.items():
            with self.subTest(caller=name), patch(_RESOLVER, return_value=sentinel):
                self.assertEqual(call(_inv3075(outstanding=40.0)), sentinel)

    def test_every_caller_maps_the_refusal_from_the_resolver(self):
        # control: a fully payable invoice is refused only because the resolver says so
        for name, call in CALLERS.items():
            with self.subTest(caller=name), patch(_RESOLVER, return_value=None):
                self.assertIn(call(_inv3075(outstanding=40.0)), (None, 0.0))
