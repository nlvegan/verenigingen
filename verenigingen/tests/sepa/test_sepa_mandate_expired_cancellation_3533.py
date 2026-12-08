"""#3533: process_mandate_cancellation must cancel an Expired mandate.

Maintainer ruling 2026-11-25 on #3266: Expired -> Cancelled is the one allowed exit
from Expired. The service used to return "already expired" and do nothing.

Real persisted mandates, real saves. Probe shortcut: the past dates are written with
db.set_value to stand in for time passing; the Expired status itself is derived by a
REAL save.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.services.sepa_mandate_lifecycle_service import (
    SEPAMandateLifecycleService,
)

SEND_BOUNDARY = "verenigingen.services.communication.compatibility.send_sepa_email"


class TestSEPAMandateExpiredCancellation3533(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.service = SEPAMandateLifecycleService()
        self.member = self.create_test_member()

    def _mandate_in_state_3533(self, expired):
        mandate = self.create_test_sepa_mandate(member=self.member.name, status="Active")
        if expired:
            frappe.db.set_value(
                "SEPA Mandate",
                mandate.name,
                {"sign_date": add_days(today(), -30), "expiry_date": add_days(today(), -1)},
            )
            mandate.reload()
            mandate.notes = "let the date rule derive Expired"
            mandate.save()
            mandate.reload()
            self.assertEqual(mandate.status, "Expired", "control: the fixture really is Expired")
        return mandate

    def _link_status_3533(self, mandate):
        return frappe.db.get_value(
            "Member SEPA Mandate Link",
            {"parent": self.member.name, "sepa_mandate": mandate.name},
            "status",
        )

    def test_expired_mandate_is_cancelled_and_the_cancel_sticks(self):
        mandate = self._mandate_in_state_3533(expired=True)

        with patch(SEND_BOUNDARY):
            result = self.service.process_mandate_cancellation(mandate, "Member request")
        mandate.save()

        self.assertTrue(result["success"], result["errors"])
        self.assertNotIn("already", " ".join(result["warnings"]).lower())
        row = frappe.db.get_value(
            "SEPA Mandate",
            mandate.name,
            ["status", "is_active", "cancelled_date", "cancellation_reason"],
            as_dict=True,
        )
        self.assertEqual(row.status, "Cancelled")
        self.assertEqual(row.is_active, 0)
        self.assertEqual(str(row.cancelled_date), today())
        self.assertEqual(row.cancellation_reason, "Member request")
        self.assertEqual(self._link_status_3533(mandate), "Cancelled")

    def test_already_cancelled_mandate_is_still_a_no_op(self):
        """Control: a real Cancelled row keeps the 'already cancelled' warning, nothing is rewritten."""
        mandate = self._mandate_in_state_3533(expired=False)
        mandate.status = "Cancelled"
        mandate.cancelled_date = "2020-01-31"
        mandate.save()

        result = self.service.process_mandate_cancellation(mandate, "again")

        self.assertTrue(result["success"])
        self.assertTrue(any("already cancelled" in w for w in result["warnings"]), result["warnings"])
        self.assertEqual(str(frappe.db.get_value("SEPA Mandate", mandate.name, "cancelled_date")), "2020-01-31")
