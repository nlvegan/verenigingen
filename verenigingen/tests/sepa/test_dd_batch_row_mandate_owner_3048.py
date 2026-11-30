"""A Direct Debit Batch row's mandate must belong to the row's member (#3048 item 2).

`DirectDebitBatch.validate` only asked that SOME Active mandate carry the row's
`mandate_reference`; the row's `member` was never compared to the mandate's owner, so
any writer of the doctype could put member B's mandate on member A's row. Every row
becomes a transaction in the SEPA XML, so that debits B's account for A's invoice.

Round 3 (maintainer ruling on #3048, 2026-11-27): no free IBAN correction. `validate`
also requires the row's IBAN to equal its mandate's IBAN (normalized), and
`update_mandate` / `update_iban` refill a row from the member's Active mandate instead of
writing a caller-supplied IBAN or mandate reference.

Fixtures are real members, mandates and invoices; the batches go through real
`insert()` / `save()` / `submit()`. The one shortcut is `_plant_foreign_mandate`, which
writes the child row with `frappe.db.set_value` to stand in for `update_mandate`'s
child-row `save()` (which does not run the parent's `validate`) so the SUBMIT path can
be reached with a foreign mandate already on a saved draft.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.sepa.test_dd_batch_duplicate_invoice_guard import _DuplicateInvoiceBase
from verenigingen.verenigingen_payments.api import dd_batch_api


class TestRowMandateMustBelongToRowMember(_DuplicateInvoiceBase):
    def _row_with_other_members_mandate(self):
        """Member A's invoice row carrying member B's real Active mandate."""
        row = self._member_mandate_row(25.0, "1990-01-01")
        other = self._member_with_membership("1991-02-02")
        other_mandate = self._sepa.create_test_sepa_mandate(member=other.name, status="Active")
        self.assertNotEqual(other_mandate.member, row["member"])
        row["mandate_reference"] = other_mandate.mandate_id
        row["iban"] = other_mandate.iban
        return row, other

    def _assert_refused_without_other_member_data(self, ctx, row, other):
        message = str(ctx.exception)
        self.assertIn("does not belong", message)
        self.assertIn(row["invoice"], message)
        mandate_owner_iban = frappe.db.get_value("SEPA Mandate", {"member": other.name}, "iban")
        for leaked in (other.name, other.full_name, mandate_owner_iban, row["mandate_reference"]):
            self.assertNotIn(leaked, message)

    def test_foreign_mandate_is_refused_on_insert(self):
        row, other = self._row_with_other_members_mandate()
        batch = self._unsaved_batch([row])

        with self.assertRaises(frappe.ValidationError) as ctx:
            batch.insert()

        self._assert_refused_without_other_member_data(ctx, row, other)

    def test_foreign_mandate_is_refused_in_automated_processing_too(self):
        """`flags.automated_processing` downgrades sequence-type criticals to a recorded
        status that nothing reads; ownership must not take that route."""
        row, other = self._row_with_other_members_mandate()
        batch = self._unsaved_batch([row], automated=True)

        with self.assertRaises(frappe.ValidationError) as ctx:
            batch.insert()

        self._assert_refused_without_other_member_data(ctx, row, other)

    def test_resaving_a_draft_after_swapping_in_a_foreign_mandate_is_refused(self):
        row, other = self._row_with_other_members_mandate()
        own = self._member_mandate_row(30.0, "1992-03-03")
        batch = self._unsaved_batch([own])
        batch.insert()
        self._track("Direct Debit Batch", batch.name)

        batch.invoices[0].mandate_reference = row["mandate_reference"]
        with self.assertRaises(frappe.ValidationError) as ctx:
            batch.save()

        self.assertIn("does not belong", str(ctx.exception))

    def test_submit_refuses_a_foreign_mandate_planted_on_a_saved_draft(self):
        row, other = self._row_with_other_members_mandate()
        own = self._member_mandate_row(30.0, "1992-03-03")
        batch = self._unsaved_batch([own])
        batch.insert()
        self._track("Direct Debit Batch", batch.name)
        self._plant_foreign_mandate(batch, row["mandate_reference"])

        batch = frappe.get_doc("Direct Debit Batch", batch.name)
        with self.assertRaises(frappe.ValidationError) as ctx:
            batch.submit()

        self.assertIn("does not belong", str(ctx.exception))
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "docstatus"), 0)

    def test_update_mandate_resolution_ignores_a_foreign_mandate_reference(self):
        """The real operator route: a caller-supplied foreign `new_mandate_reference` is
        no longer written at all (round 3); the row is refilled from its OWN member's
        Active mandate and the batch still saves."""
        row, other = self._row_with_other_members_mandate()
        own = self._member_mandate_row(30.0, "1992-03-03")
        batch = self._unsaved_batch([own])
        batch.insert()
        self._track("Direct Debit Batch", batch.name)
        entry_id = batch.invoices[0].name
        own_reference = own["mandate_reference"]

        result = dd_batch_api.apply_conflict_resolutions(
            batch.name,
            [
                {
                    "action": "update_mandate",
                    "entry_id": entry_id,
                    "new_mandate_reference": row["mandate_reference"],
                }
            ],
        )

        self.assertTrue(result["resolution_results"][0]["success"], result)
        self.assertEqual(
            frappe.db.get_value("Direct Debit Batch Invoice", entry_id, "mandate_reference"),
            own_reference,
        )

    # --- round 2: row.member is itself writable, so it must agree with the invoice ---

    def _own_row_and_mandate(self, birth_date):
        member = self._member_with_membership(birth_date)
        mandate = self._sepa.create_test_sepa_mandate(member=member.name, status="Active")
        invoice, row = self._invoice_row(member, mandate, 25.0)
        return member, mandate, invoice, row

    def _schedule_of(self, member_name):
        return frappe.db.get_value(
            "Membership Dues Schedule", {"member": member_name, "is_template": 0, "status": "Active"}, "name"
        )

    def _probe_set_invoice_links(self, invoice, member=None, schedule=None):
        """Probe shortcut: direct writes of the invoice's two member-resolving links.
        Setting both explicitly is the point; the control reads the unset state."""
        frappe.db.set_value(
            "Sales Invoice",
            invoice.name,
            {"member": member, "membership_dues_schedule_display": schedule},
            update_modified=False,
        )

    def _row_naming_other_member_as_its_own(self, other_member, other_mandate, row):
        """A's invoice, but row.member = B and B's own Active mandate: B passes the
        mandate-owner leg, so only the invoice-member leg can refuse it."""
        forged = dict(row)
        forged["member"] = other_member.name
        forged["member_name"] = other_member.full_name
        forged["mandate_reference"] = other_mandate.mandate_id
        forged["iban"] = other_mandate.iban
        return forged

    def test_row_member_swapped_to_the_mandate_owner_is_refused_via_dues_schedule(self):
        member_a, _m, invoice, row = self._own_row_and_mandate("1990-01-01")
        other = self._member_with_membership("1991-02-02")
        other_mandate = self._sepa.create_test_sepa_mandate(member=other.name, status="Active")
        self._probe_set_invoice_links(invoice, member=None, schedule=self._schedule_of(member_a.name))
        forged = self._row_naming_other_member_as_its_own(other, other_mandate, row)

        with self.assertRaises(frappe.ValidationError) as ctx:
            self._unsaved_batch([forged]).insert()

        self.assertIn("does not belong", str(ctx.exception))
        self.assertNotIn(other.name, str(ctx.exception))

    def test_row_member_swapped_to_the_mandate_owner_is_refused_via_invoice_member(self):
        member_a, _m, invoice, row = self._own_row_and_mandate("1990-01-01")
        other = self._member_with_membership("1991-02-02")
        other_mandate = self._sepa.create_test_sepa_mandate(member=other.name, status="Active")
        self._probe_set_invoice_links(invoice, member=member_a.name, schedule=None)
        forged = self._row_naming_other_member_as_its_own(other, other_mandate, row)

        with self.assertRaises(frappe.ValidationError) as ctx:
            self._unsaved_batch([forged]).insert()

        self.assertIn("does not belong", str(ctx.exception))

    def test_dues_schedule_member_wins_over_a_differing_invoice_member(self):
        """Shared customer: Sales Invoice.member (fetched from the customer) names B
        while the invoice's dues schedule is A's. The schedule is authoritative, so A's
        own row saves and a row naming B (with B's mandate) is refused."""
        member_a, _m, invoice, row = self._own_row_and_mandate("1990-01-01")
        other = self._member_with_membership("1991-02-02")
        other_mandate = self._sepa.create_test_sepa_mandate(member=other.name, status="Active")
        self._probe_set_invoice_links(
            invoice, member=other.name, schedule=self._schedule_of(member_a.name)
        )

        own = self._unsaved_batch([row])
        own.insert()
        self._track("Direct Debit Batch", own.name)

        forged = self._row_naming_other_member_as_its_own(other, other_mandate, row)
        with self.assertRaises(frappe.ValidationError):
            self._unsaved_batch([forged]).insert()

    def test_control_invoice_with_no_resolvable_member_still_saves(self):
        """veg11 has invoices with member NULL and no schedule; refusing them would
        block real batches. Unknown means skip, not refuse."""
        _member, _m, invoice, row = self._own_row_and_mandate("1990-01-01")
        self._probe_set_invoice_links(invoice, member=None, schedule=None)
        self.assertIsNone(frappe.db.get_value("Sales Invoice", invoice.name, "member"))

        batch = self._unsaved_batch([row])
        batch.insert()
        self._track("Direct Debit Batch", batch.name)

        self.assertEqual(len(batch.invoices), 1)

    # --- controls: rows that must keep saving ------------------------------------

    def test_control_members_own_active_mandate_saves(self):
        batch = self._unsaved_batch([self._member_mandate_row(25.0, "1990-01-01")])

        batch.insert()
        self._track("Direct Debit Batch", batch.name)
        batch.reload()
        batch.save()

        self.assertEqual(len(batch.invoices), 1)

    def test_control_generation_flow_output_is_saveable(self):
        """The processor's own row writer (`add_invoice_to_batch_with_sequence`) is what
        generation uses; its rows must still insert."""
        member = self._member_with_membership("1993-04-04")
        mandate = self._sepa.create_test_sepa_mandate(member=member.name, status="Active")
        invoice = self.create_test_sales_invoice(
            customer=member.name, company=self.eur_company, grand_total=22.0
        )
        member.reload()
        batch = self._unsaved_batch([], automated=True)
        self.processor.add_invoice_to_batch_with_sequence(
            batch,
            {
                "name": invoice.name,
                "membership": frappe.db.get_value("Membership", {"member": member.name}, "name"),
                "member": member.name,
                "member_name": member.full_name,
                "amount": 22.0,
                "currency": "EUR",
                "iban": mandate.iban,
                "mandate_reference": mandate.mandate_id,
                "mandate_sign_date": mandate.sign_date,
                "mandate_name": mandate.name,
            },
            "FRST",
        )

        batch.insert()
        self._track("Direct Debit Batch", batch.name)

        self.assertEqual(len(batch.invoices), 1)

    # --- round 3: the row's IBAN must be its mandate's IBAN ------------------------

    OTHER_IBAN = "NL39RABO0300065264"

    def _own_row_with_edited_iban(self):
        row = self._member_mandate_row(25.0, "1990-01-01")
        mandate_iban = frappe.db.get_value("SEPA Mandate", {"mandate_id": row["mandate_reference"]}, "iban")
        self.assertNotEqual(self.OTHER_IBAN, mandate_iban.replace(" ", "").upper())
        row["iban"] = self.OTHER_IBAN
        return row, mandate_iban

    def _assert_iban_refusal(self, ctx, row, mandate_iban):
        message = str(ctx.exception)
        self.assertIn("IBAN", message)
        self.assertIn("Row 1", message)
        self.assertIn(row["invoice"], message)
        for leaked in (mandate_iban, self.OTHER_IBAN, row["mandate_reference"]):
            self.assertNotIn(leaked, message)

    def test_row_iban_edited_under_its_own_mandate_is_refused_on_insert(self):
        row, mandate_iban = self._own_row_with_edited_iban()

        with self.assertRaises(frappe.ValidationError) as ctx:
            self._unsaved_batch([row]).insert()

        self._assert_iban_refusal(ctx, row, mandate_iban)

    def test_row_iban_edited_is_refused_in_automated_processing_too(self):
        row, mandate_iban = self._own_row_with_edited_iban()

        with self.assertRaises(frappe.ValidationError) as ctx:
            self._unsaved_batch([row], automated=True).insert()

        self._assert_iban_refusal(ctx, row, mandate_iban)

    def test_resaving_a_draft_after_editing_the_row_iban_is_refused(self):
        row = self._member_mandate_row(25.0, "1990-01-01")
        batch = self._unsaved_batch([row])
        batch.insert()
        self._track("Direct Debit Batch", batch.name)

        batch.invoices[0].iban = self.OTHER_IBAN
        with self.assertRaises(frappe.ValidationError) as ctx:
            batch.save()

        self.assertIn("IBAN", str(ctx.exception))

    def test_control_row_iban_differing_only_in_spaces_and_case_saves(self):
        """Normalization: a comparison of raw strings would refuse this legitimate row."""
        row = self._member_mandate_row(25.0, "1990-01-01")
        compact = row["iban"].replace(" ", "").upper()
        row["iban"] = " ".join(compact[i : i + 4] for i in range(0, len(compact), 4)).lower()
        self.assertNotEqual(row["iban"], frappe.db.get_value(
            "SEPA Mandate", {"mandate_id": row["mandate_reference"]}, "iban"))

        batch = self._unsaved_batch([row])
        batch.insert()
        self._track("Direct Debit Batch", batch.name)

        self.assertEqual(len(batch.invoices), 1)

    def test_row_without_an_active_mandate_is_refused_by_the_no_mandate_check_not_the_iban_check(self):
        """A row whose mandate id matches no Active mandate has nothing for the ownership /
        IBAN checks to compare with, so they must not claim it. Since #3476 it is refused
        by its own check, under `flags.automated_processing` too (it used to save)."""
        row = self._member_mandate_row(25.0, "1990-01-01")
        row["mandate_reference"] = "NO-SUCH-MANDATE-3048"
        row["iban"] = self.OTHER_IBAN

        batch = self._unsaved_batch([row], automated=True)
        with self.assertRaises(frappe.ValidationError) as ctx:
            batch.insert()
        self.assertIn("no active SEPA mandate", str(ctx.exception))
        self.assertNotIn("does not match the IBAN", str(ctx.exception))
        self.assertNotIn("does not belong", str(ctx.exception))

    # --- round 3: apply_conflict_resolutions refills, never writes the caller's data ---

    def _saved_batch_with_row(self, amount=30.0):
        row = self._member_mandate_row(amount, "1992-03-03")
        batch = self._unsaved_batch([row])
        batch.insert()
        self._track("Direct Debit Batch", batch.name)
        return batch, row

    def _mandate_name(self, row):
        return frappe.db.get_value("SEPA Mandate", {"mandate_id": row["mandate_reference"]}, "name")

    def _resolve(self, batch, resolution):
        result = dd_batch_api.apply_conflict_resolutions(batch.name, [resolution])
        return result, result["resolution_results"][0]

    def _row_values(self, entry_id):
        return frappe.db.get_value(
            "Direct Debit Batch Invoice", entry_id, ["iban", "bic", "mandate_reference"], as_dict=True
        )

    def test_update_iban_does_not_write_the_callers_iban_and_refills_from_the_mandate(self):
        """Probe shortcut: the stale row IBAN is planted with db.set_value (a row that was
        edited, or a mandate that changed since)."""
        batch, row = self._saved_batch_with_row()
        entry_id = batch.invoices[0].name
        mandate = frappe.get_doc("SEPA Mandate", self._mandate_name(row))
        frappe.db.set_value("Direct Debit Batch Invoice", entry_id, "iban", "NL91ABNA0417164300")

        result, outcome = self._resolve(
            batch, {"action": "update_iban", "entry_id": entry_id, "new_iban": self.OTHER_IBAN}
        )

        self.assertTrue(outcome["success"], outcome)
        values = self._row_values(entry_id)
        self.assertEqual(values.iban, mandate.iban.replace(" ", "").upper())
        self.assertNotEqual(values.iban, self.OTHER_IBAN)
        self.assertEqual(values.mandate_reference, mandate.mandate_id)
        self.assertEqual(values.bic or "", mandate.bic or "")

    def test_update_iban_follows_the_mandate_after_its_iban_was_corrected_there(self):
        """The ruled remedy: fix the IBAN on the mandate, then refill the row. The batch
        saves, i.e. validate's IBAN check agrees with the refilled row. Probe shortcut:
        the mandate's iban is changed with db.set_value."""
        batch, row = self._saved_batch_with_row()
        entry_id = batch.invoices[0].name
        frappe.db.set_value("SEPA Mandate", self._mandate_name(row), "iban", self.OTHER_IBAN)

        result, outcome = self._resolve(batch, {"action": "update_iban", "entry_id": entry_id})

        self.assertTrue(outcome["success"], outcome)
        self.assertTrue(result["applied"])
        self.assertEqual(self._row_values(entry_id).iban, self.OTHER_IBAN)

    def test_update_iban_is_refused_per_row_when_the_member_has_no_active_mandate(self):
        batch, row = self._saved_batch_with_row()
        entry_id = batch.invoices[0].name
        before = self._row_values(entry_id)
        frappe.db.set_value("SEPA Mandate", self._mandate_name(row), "status", "Cancelled")

        result, outcome = self._resolve(
            batch, {"action": "update_iban", "entry_id": entry_id, "new_iban": self.OTHER_IBAN}
        )

        self.assertTrue(result["success"], "request-level success is unchanged: refusal is per row")
        self.assertFalse(outcome["success"])
        self.assertIn("no single active SEPA mandate", outcome["message"])
        self.assertFalse(result["applied"])
        self.assertEqual(self._row_values(entry_id), before)

    def test_update_mandate_is_refused_when_the_member_has_two_active_mandates(self):
        """Never guess which account to debit. Probe shortcut: the app refuses to
        activate a second membership mandate, so the second is forced Active with db.set_value."""
        batch, row = self._saved_batch_with_row()
        entry_id = batch.invoices[0].name
        before = self._row_values(entry_id)
        member = frappe.db.get_value("SEPA Mandate", self._mandate_name(row), "member")
        second = self._sepa.create_test_sepa_mandate(member=member, status="Cancelled")
        frappe.db.set_value(
            "SEPA Mandate", second.name, {"status": "Active", "used_for_memberships": 1}
        )
        self.assertEqual(frappe.db.count("SEPA Mandate", {"member": member, "status": "Active"}), 2)
        self.assertTrue(second.name)

        _result, outcome = self._resolve(batch, {"action": "update_mandate", "entry_id": entry_id})

        self.assertFalse(outcome["success"])
        self.assertEqual(self._row_values(entry_id), before)

    def test_update_mandate_moves_the_row_to_a_new_mandate_issued_after_the_old_one_ended(self):
        """The ruled remedy is "issue a new mandate, then refill": the old mandate is
        Cancelled, a new Active one (new id, new IBAN) exists, and the row must take BOTH
        from it. A refill that kept the old `mandate_reference` would leave the row on a
        Cancelled mandate. Probe shortcut: the old mandate is cancelled with db.set_value."""
        batch, row = self._saved_batch_with_row()
        entry_id = batch.invoices[0].name
        old_name = self._mandate_name(row)
        member = frappe.db.get_value("SEPA Mandate", old_name, "member")
        frappe.db.set_value("SEPA Mandate", old_name, "status", "Cancelled")
        new = self._sepa.create_test_sepa_mandate(member=member, status="Active")
        self.assertNotEqual(new.mandate_id, row["mandate_reference"])
        self.assertNotEqual(new.iban.replace(" ", "").upper(), row["iban"].replace(" ", "").upper())

        result, outcome = self._resolve(batch, {"action": "update_mandate", "entry_id": entry_id})

        self.assertTrue(outcome["success"], outcome)
        self.assertTrue(result["applied"])
        values = self._row_values(entry_id)
        self.assertEqual(values.mandate_reference, new.mandate_id)
        self.assertEqual(values.iban, new.iban.replace(" ", "").upper())

    def test_a_donation_mandate_alongside_the_membership_mandate_is_not_ambiguous(self):
        """A member may hold one Active mandate per purpose. The refill resolves the
        MEMBERSHIP mandate, so an Active donation mandate beside it must neither refuse
        the refill nor be the one written onto the row."""
        batch, row = self._saved_batch_with_row()
        entry_id = batch.invoices[0].name
        membership_mandate = frappe.get_doc("SEPA Mandate", self._mandate_name(row))
        donation = self._sepa.create_test_sepa_mandate(
            member=membership_mandate.member,
            status="Active",
            used_for_memberships=0,
            used_for_donations=1,
        )
        self.assertEqual(
            frappe.db.count("SEPA Mandate", {"member": membership_mandate.member, "status": "Active"}), 2
        )
        self.assertNotEqual(donation.iban, membership_mandate.iban)
        frappe.db.set_value("Direct Debit Batch Invoice", entry_id, "iban", "NL91ABNA0417164300")

        _result, outcome = self._resolve(batch, {"action": "update_mandate", "entry_id": entry_id})

        self.assertTrue(outcome["success"], outcome)
        values = self._row_values(entry_id)
        self.assertEqual(values.mandate_reference, membership_mandate.mandate_id)
        self.assertEqual(values.iban, membership_mandate.iban.replace(" ", "").upper())

    def test_update_iban_is_refused_when_the_active_mandate_has_expired(self):
        """`sepa_batch_ui` refuses an expired mandate; the refill must too. Probe shortcut:
        the expiry is planted with db.set_value."""
        batch, row = self._saved_batch_with_row()
        entry_id = batch.invoices[0].name
        before = self._row_values(entry_id)
        frappe.db.set_value("SEPA Mandate", self._mandate_name(row), "expiry_date", add_days(today(), -1))

        _result, outcome = self._resolve(batch, {"action": "update_iban", "entry_id": entry_id})

        self.assertFalse(outcome["success"])
        self.assertIn("expired", outcome["message"])
        self.assertEqual(self._row_values(entry_id), before)

    def test_control_update_iban_with_a_not_yet_expired_mandate_refills(self):
        batch, row = self._saved_batch_with_row()
        entry_id = batch.invoices[0].name
        frappe.db.set_value("SEPA Mandate", self._mandate_name(row), "expiry_date", add_days(today(), 30))

        _result, outcome = self._resolve(batch, {"action": "update_iban", "entry_id": entry_id})

        self.assertTrue(outcome["success"], outcome)

    def _plant_foreign_mandate(self, batch, mandate_reference):
        """Probe shortcut (see module docstring): a direct write, no validate."""
        frappe.db.set_value(
            "Direct Debit Batch Invoice",
            batch.invoices[0].name,
            "mandate_reference",
            mandate_reference,
            update_modified=False,
        )
