"""A REST payload must not be able to switch a Direct Debit Batch into "automated
processing", and a row whose mandate_reference matches no Active mandate is refused
whatever the flag (#3476, stacked on #3048).

`validate_sequence_types` only THROWS on a critical error (here: "No active mandate found
for reference") when the batch is not automated. The signal used to be a plain attribute,
`batch._automated_processing`, and `frappe.get_doc(dict)` copies every payload key onto the
document, so a REST caller could set it: the batch then saved with a row whose bank data
comes from NO mandate, which the #3048 ruling forbids. Two independent defences:

(a) the signal is `doc.flags.automated_processing`, which `get_doc(dict)` does not set;
(b) validate refuses a row with no Active mandate under any flag.

The REST tests dispatch the real `frappe.client.insert` / `frappe.client.submit` as a user
whose only role is `Verenigingen Staff`. Probe shortcuts: none for the refusals; the
submit probe first saves its draft through an ordinary insert (valid mandate), then
swaps the row's mandate reference with `frappe.db.set_value` to stand in for any writer
that skips the parent's validate (declared in that test).
"""

import frappe
from frappe.utils import today

from verenigingen.tests.sepa.test_dd_batch_duplicate_invoice_guard import _DuplicateInvoiceBase
from verenigingen.verenigingen_payments.api import dd_batch_optimizer

NO_MANDATE_3476 = "NO-SUCH-MANDATE-3476"


class _Rest3476Base(_DuplicateInvoiceBase):
    OTHER_IBAN = "NL39RABO0300065264"

    def setUp(self):
        super().setUp()
        self._staff_3476 = self._staff_only_user_3476()

    def _staff_only_user_3476(self):
        email = f"staff-3476-{frappe.generate_hash(length=8)}@example.com"
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "Staff3476",
                "send_welcome_email": 0,
                "roles": [{"role": "Verenigingen Staff"}],
            }
        ).insert()
        self._track("User", user.name)
        self.assertEqual(
            sorted(r for r in frappe.get_roles(user.name) if r == "Verenigingen Staff"),
            ["Verenigingen Staff"],
        )
        self.assertNotIn("System Manager", frappe.get_roles(user.name))
        return user.name

    def _payload_3476(self, rows, key):
        payload = {
            "doctype": "Direct Debit Batch",
            "batch_date": today(),
            "batch_description": f"rest-3476 {frappe.generate_hash(length=6)}",
            "batch_type": "CORE",
            "sequence_type": "FRST",
            "currency": "EUR",
            "status": "Draft",
            "invoices": [dict(r) for r in rows],
        }
        if key:
            # Every spelling a client could try: the old attribute, a plain field-like key, and a
            # `flags` dict. A reader that honoured any of them would let the payload downgrade the
            # refusal (review of #3476: `self.get("automated_processing")` survived otherwise).
            payload["_automated_processing"] = 1
            payload["automated_processing"] = 1
            payload["flags"] = {"automated_processing": 1}
        return frappe.as_json(payload)

    def _as_staff_3476(self, fn):
        original = frappe.session.user
        frappe.set_user(self._staff_3476)
        try:
            return fn()
        finally:
            frappe.set_user(original)

    def _rest_insert_3476(self, rows, key):
        return self._as_staff_3476(lambda: frappe.client.insert(self._payload_3476(rows, key)))

    def _no_mandate_row_3476(self):
        row = self._member_mandate_row(25.0, "1990-01-01")
        row["mandate_reference"] = NO_MANDATE_3476
        row["iban"] = self.OTHER_IBAN
        return row


class TestRestPayloadCannotAutomate3476(_Rest3476Base):
    def _refused_3476(self, key):
        row = self._no_mandate_row_3476()
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._rest_insert_3476([row], key)
        self.assertRegex(str(ctx.exception), r"(?i)no active (SEPA )?mandate")
        return str(ctx.exception)

    def test_no_active_mandate_row_is_refused_through_rest_without_the_key(self):
        self._refused_3476(key=False)

    def test_no_active_mandate_row_is_refused_through_rest_with_the_key(self):
        self._refused_3476(key=True)
        self.assertFalse(frappe.db.exists("Direct Debit Batch Invoice", {"mandate_reference": NO_MANDATE_3476}))

    def test_control_valid_row_still_saves_through_rest_with_the_key_ignored(self):
        row = self._member_mandate_row(25.0, "1990-01-01")
        saved = self._rest_insert_3476([row], key=True)
        self._track("Direct Debit Batch", saved["name"])
        batch = frappe.get_doc("Direct Debit Batch", saved["name"])
        self.assertEqual(len(batch.invoices), 1)
        self.assertFalse(batch.flags.get("automated_processing"))

    def test_the_key_in_a_payload_does_not_downgrade_other_sequence_type_criticals(self):
        """The key must not switch off the recorded-not-thrown downgrade for ANY critical,
        not only the no-mandate one: a row with a valid mandate but RCUR on a mandate's
        first usage is a critical, refused through REST with the key and without it."""
        for key in (False, True):
            row = self._member_mandate_row(25.0, "1990-01-01")
            row["sequence_type"] = "RCUR"
            with self.assertRaises(frappe.ValidationError) as ctx:
                self._rest_insert_3476([row], key)
            self.assertIn("RCUR used for first mandate usage", str(ctx.exception), key)

    def test_the_key_in_a_payload_does_not_become_the_signal(self):
        doc = frappe.get_doc({"doctype": "Direct Debit Batch", "_automated_processing": 1})
        self.assertFalse(doc.flags.get("automated_processing"))
        doc = frappe.get_doc({"doctype": "Direct Debit Batch", "flags": {"automated_processing": 1}})
        self.assertFalse(doc.flags.get("automated_processing"))

    def test_a_row_with_no_active_mandate_is_refused_in_python_automation_too(self):
        """(b) alone: even the in-process automated flag cannot carry a no-mandate row."""
        row = self._no_mandate_row_3476()
        batch = self._unsaved_batch([row], automated=True)
        with self.assertRaises(frappe.ValidationError) as ctx:
            batch.insert()
        self.assertIn("no active SEPA mandate", str(ctx.exception))

    def test_a_cancelled_mandate_row_is_refused_in_python_automation_too(self):
        row = self._member_mandate_row(25.0, "1990-01-01")
        frappe.db.set_value("SEPA Mandate", {"mandate_id": row["mandate_reference"]}, "status", "Cancelled")
        batch = self._unsaved_batch([row], automated=True)
        with self.assertRaises(frappe.ValidationError):
            batch.insert()


class TestSubmitPathCannotCarryNoMandateRow3476(_Rest3476Base):
    def test_submit_with_the_key_in_the_payload_is_refused_for_a_no_mandate_row(self):
        """Probe shortcut: the draft is saved with a valid mandate, then its row is pointed
        at no mandate by `db.set_value` (a writer that skips the parent's validate). The
        real `frappe.client.submit` then carries the key in the payload."""
        row = self._member_mandate_row(25.0, "1990-01-01")
        saved = self._rest_insert_3476([row], key=False)
        name = saved["name"]
        self._track("Direct Debit Batch", name)
        frappe.db.set_value(
            "Direct Debit Batch Invoice",
            frappe.get_doc("Direct Debit Batch", name).invoices[0].name,
            "mandate_reference",
            NO_MANDATE_3476,
            update_modified=False,
        )
        doc = frappe.get_doc("Direct Debit Batch", name).as_dict()
        doc["_automated_processing"] = 1
        with self.assertRaises(frappe.ValidationError):
            self._as_staff_3476(lambda: frappe.client.submit(frappe.as_json(doc)))
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, "docstatus"), 0)


class TestAutomatedProducersStillWork3476(_Rest3476Base):
    def test_control_the_optimizer_producer_still_creates_a_valid_batch(self):
        row = self._member_mandate_row(25.0, "1990-01-01")
        batch = dd_batch_optimizer.create_dd_batch_document([row], today(), 1, {})
        self.assertTrue(batch)
        self._track("Direct Debit Batch", batch.name)
        self.assertEqual([r.invoice for r in batch.invoices], [row["invoice"]])
        self.assertTrue(batch.flags.get("automated_processing"))

    def test_the_optimizer_drops_a_no_mandate_row_before_insert(self):
        """The producer, not validate, drops it: the valid row ships, the other is left out."""
        good = self._member_mandate_row(25.0, "1990-01-01")
        bad = self._no_mandate_row_3476()
        batch = dd_batch_optimizer.create_dd_batch_document([bad, good], today(), 1, {})
        self.assertTrue(batch)
        self._track("Direct Debit Batch", batch.name)
        self.assertEqual([r.invoice for r in batch.invoices], [good["invoice"]])
