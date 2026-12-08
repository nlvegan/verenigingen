"""#3179: an invalid SEPA Mandate status transition is refused in validate."""

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.doctype.sepa_mandate.test_sepa_mandate import create_test_member


class TestSEPAMandateTransitionEnforcement(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = create_test_member()

    def _mandate_in_status(self, status):
        """Insert a mandate directly in `status` (a new doc is not a transition)."""
        doc = frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "mandate_id": f"TEST-3179-{frappe.generate_hash(length=8)}",
                "member": self.member.name,
                "account_holder_name": self.member.full_name,
                "iban": "NL91ABNA0417164300",
                "sign_date": today(),
                "status": status,
                "mandate_type": "RCUR",
                "scheme": "SEPA",
                "used_for_memberships": 1,
            }
        )
        doc.insert()
        self.track_doc("SEPA Mandate", doc.name)
        return doc

    def test_draft_to_suspended_is_refused_and_not_persisted(self):
        mandate = self._mandate_in_status("Draft")
        mandate.status = "Suspended"
        with self.assertRaises(frappe.ValidationError) as ctx:
            mandate.save()
        self.assertIn("Draft", str(ctx.exception))
        self.assertIn("Suspended", str(ctx.exception))
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Draft")

    def test_active_to_suspended_is_allowed(self):
        """Control: a valid transition still saves."""
        mandate = self._mandate_in_status("Active")
        mandate.status = "Suspended"
        mandate.save()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Suspended")

    def test_cancelled_to_active_is_refused(self):
        """Terminal state: was silently reset by enforce_terminal_status, now a refusal."""
        mandate = self._mandate_in_status("Draft")
        mandate.status = "Cancelled"
        mandate.save()
        mandate.status = "Active"
        with self.assertRaises(frappe.ValidationError):
            mandate.save()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Cancelled")

    def test_unrelated_save_keeps_status_and_passes(self):
        """Control: same status is not a transition."""
        mandate = self._mandate_in_status("Active")
        mandate.notes = "touched"
        mandate.save()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Active")

    def test_date_derived_expiry_on_unrelated_save_is_not_refused(self):
        """A status the DATE rules derive is not a caller-requested transition.

        Probe shortcut: the past expiry_date is written with db.set_value to stand
        in for time passing. Starts from Draft because Draft -> Expired is NOT in the
        transition map: that makes the test fail if the check ever runs after the
        date derivation (Active -> Expired is valid and would hide it).
        """
        mandate = self._mandate_in_status("Draft")
        frappe.db.set_value(
            "SEPA Mandate",
            mandate.name,
            {
                "sign_date": frappe.utils.add_days(today(), -30),
                "expiry_date": frappe.utils.add_days(today(), -1),
            },
        )
        mandate.reload()
        mandate.notes = "unrelated edit"
        mandate.save()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Expired")

    def _expired_mandate_3266(self):
        """A real Expired row: a valid Active mandate whose expiry date then passes.

        Probe shortcut: the past dates are written with db.set_value to stand in for
        time passing; the Expired status itself is then derived by a REAL save.
        """
        mandate = self._mandate_in_status("Active")
        frappe.db.set_value(
            "SEPA Mandate",
            mandate.name,
            {
                "sign_date": frappe.utils.add_days(today(), -30),
                "expiry_date": frappe.utils.add_days(today(), -1),
            },
        )
        mandate.reload()
        mandate.notes = "let the date rule derive Expired"
        mandate.save()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Expired")
        mandate.reload()
        return mandate

    def test_expired_to_cancelled_sticks(self):
        """#3266 (ruling 2026-11-25): an explicit Cancelled on an Expired mandate persists."""
        mandate = self._expired_mandate_3266()
        mandate.status = "Cancelled"
        mandate.save()
        row = frappe.db.get_value(
            "SEPA Mandate", mandate.name, ["status", "is_active", "cancelled_date"], as_dict=True
        )
        self.assertEqual(row.status, "Cancelled")
        self.assertEqual(row.is_active, 0)
        self.assertEqual(str(row.cancelled_date), today())

    def test_expired_to_active_and_suspended_stay_refused(self):
        """Control: any other change away from Expired is still refused, status unchanged."""
        for target in ("Active", "Suspended", "Draft"):
            mandate = self._expired_mandate_3266()
            mandate.status = target
            with self.assertRaises(frappe.ValidationError):
                mandate.save()
            self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Expired", target)

    def test_active_with_past_expiry_cancelled_sticks(self):
        """A mandate past its expiry date must not be re-derived to Expired over an explicit Cancelled."""
        mandate = self._mandate_in_status("Active")
        frappe.db.set_value(
            "SEPA Mandate",
            mandate.name,
            {
                "sign_date": frappe.utils.add_days(today(), -30),
                "expiry_date": frappe.utils.add_days(today(), -1),
            },
        )
        mandate.reload()
        mandate.status = "Cancelled"
        mandate.save()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Cancelled")

    def test_suspended_with_past_expiry_is_still_derived_to_expired(self):
        """Control for the Cancelled carve-out: only Cancelled wins over the date rule.

        Probe shortcut: past dates via db.set_value stand in for time passing.
        """
        mandate = self._mandate_in_status("Active")
        mandate.status = "Suspended"
        mandate.save()
        frappe.db.set_value(
            "SEPA Mandate",
            mandate.name,
            {
                "sign_date": frappe.utils.add_days(today(), -30),
                "expiry_date": frappe.utils.add_days(today(), -1),
            },
        )
        mandate.reload()
        mandate.notes = "unrelated edit"
        mandate.save()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Expired")

    def test_cancelled_row_with_past_expiry_stays_cancelled_on_unrelated_save(self):
        mandate = self._expired_mandate_3266()
        mandate.status = "Cancelled"
        mandate.save()
        mandate.notes = "later edit"
        mandate.save()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Cancelled")

    def test_broken_set_value_override_is_gone(self):
        """#3266 item 2: the override called a nonexistent super().set_value; nothing called it."""
        mandate = self._mandate_in_status("Active")
        self.assertFalse(hasattr(frappe.model.document.Document, "set_value"))
        self.assertNotIn("set_value", vars(type(mandate)))

    def test_future_sign_date_keeps_draft_not_pending(self):
        """Pending is not a SEPA Mandate status option (ruling 2026-11-24): a future
        sign_date used to force "Pending" through set_status_based_on_dates.

        Service-level on a real persisted mandate: save() refuses a future sign_date
        ("Sign date cannot be in the future"), so the rule is only reachable directly.
        """
        from verenigingen.verenigingen_payments.services.sepa_mandate_lifecycle_service import (
            SEPAMandateLifecycleService,
        )

        mandate = self._mandate_in_status("Draft")
        mandate.sign_date = frappe.utils.add_days(today(), 10)
        self.assertEqual(SEPAMandateLifecycleService().set_status_based_on_dates(mandate), "Draft")
