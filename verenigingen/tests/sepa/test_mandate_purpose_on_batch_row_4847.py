"""A batch row needs a mandate for the kind of invoice on it (#4847).

The files are made by the real generator. A member can have one mandate for memberships and another one,
often of another account, for donations.
"""

import ast
import re
from pathlib import Path
from unittest.mock import patch

import frappe
from frappe.utils import today
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.verenigingen_payments.api.dd_batch_api import apply_conflict_resolutions
from verenigingen.verenigingen_payments.api.sepa_batch_ui import create_sepa_batch_validated
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    process_batch,
)
from verenigingen.verenigingen_payments.utils import mandate_candidates
from verenigingen.verenigingen_payments.utils.payment_retry import execute_payment_retry
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id


DUES_WORD_4847 = re.compile("member|contribut|lidmaat|dues|bijdrage", re.IGNORECASE)


def _leading_text(node):
    """The fixed text that a string, an f-string or ``"...".upper()`` starts with, else an empty string."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return _leading_text(node.func.value)
    if isinstance(node, ast.JoinedStr) and node.values:
        return _leading_text(node.values[0])
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _item_codes_for_dues_in_the_app():
    """Where the app writes the code of an item for dues: ``{code: file}``.

    That is a variable or key ``item_code``, a variable ``item_name`` (the generators use the name as the
    code), and in the e-Boekhouden files that make items also a table from a word for dues to an item.
    """
    found = {}
    app = Path(frappe.get_app_path("verenigingen"))
    for path in app.rglob("*.py"):
        if "tests" in path.parts or path.name.startswith("test_"):
            continue
        source = path.read_text()
        importer = "e_boekhouden" in path.parts and 'new_doc("Item")' in source
        for node in ast.walk(ast.parse(source)):
            codes = []
            if isinstance(node, ast.Dict):
                for key, value in zip(map(_leading_text, node.keys), node.values, strict=True):
                    for_dues = importer and DUES_WORD_4847.search(key)
                    if for_dues or (key == "item_code" and DUES_WORD_4847.search(_leading_text(value))):
                        codes.append(_leading_text(value))
            elif isinstance(node, ast.Assign) and DUES_WORD_4847.search(_leading_text(node.value)):
                variables = {target.id for target in node.targets if isinstance(target, ast.Name)}
                fields = {target.attr for target in node.targets if isinstance(target, ast.Attribute)}
                if variables & {"item_code", "item_name"} or "item_code" in fields:
                    codes.append(_leading_text(node.value))
            found.update({code: str(path.relative_to(app)) for code in codes if code})
    return found


class MandatePurposeBase4847(SecondDebitBase4741):
    def setUp(self):
        super().setUp()
        self.expectErrorLog("SEPA Direct Debit Batch Error")

    def _with_donation_mandate_4847(self, chain, **marks):
        """The same chain, with the member's second mandate on the row: for donations only."""
        marks = {"used_for_memberships": 0, "used_for_donations": 1, **marks}
        return {**chain, "mandate": self.factory.create_test_sepa_mandate(member=chain["member"].name, **marks)}

    def _mark_mandate_4847(self, chain, memberships, donations=0, other=0):
        """Shortcut: written past the form, as an import or an old version could leave it."""
        frappe.db.set_value(
            "SEPA Mandate",
            chain["mandate"].name,
            {
                "used_for_memberships": memberships,
                "used_for_donations": donations,
                "used_for_other": other,
            },
        )

    def _draft_4847(self, chain):
        return self._another_batch_4741(chain, 25, submit=False)

    def _refused_4847(self, action, chain, *facts):
        """``action`` is refused. Staff read which invoice and mandate, what the mandate is for, what to do."""
        frappe.db.savepoint("refused_4847")
        with self.assertRaises(frappe.ValidationError) as refused:
            action()
        frappe.db.rollback(save_point="refused_4847")
        message = str(refused.exception)
        for fact in (chain["invoice"].name, chain["mandate"].mandate_id, *facts):
            self.assertIn(fact, message)
        return message

    def _donation_invoice_4847(self, chain):
        """The app makes no invoice for a donation; staff can, with the field Source Donation."""
        invoice = self._second_invoice_4741(chain, 25)
        self._link_donation_4847(invoice)
        return {**chain, "invoice": invoice}

    def _link_donation_4847(self, invoice):
        """Shortcut: the field is filled in before the submit."""
        donation = self.create_test_donation(donor_name=f"Donor {frappe.generate_hash(length=6)}")
        frappe.db.set_value("Sales Invoice", invoice.name, "custom_source_donation", donation.name)

    def _second_mandate_4847(self, chain, **marks):
        return self.factory.create_test_sepa_mandate(member=chain["member"].name, **marks)

    def _use_mandate_4847(self, row, mandate):
        row.update({"mandate_reference": mandate.mandate_id, "iban": mandate.iban})

    def _invoice_4847(self, chain, item_code=None, item_name=None, **fields):
        """An invoice without a dues schedule. Shortcut: its fields are filled in before the submit."""
        invoice = self._second_invoice_4741(chain, 25)
        if fields:
            frappe.db.set_value("Sales Invoice", invoice.name, fields)
        for field, value in (("item_code", item_code), ("item_name", item_name)):
            if value:
                frappe.db.set_value("Sales Invoice Item", {"parent": invoice.name}, field, value)
        return {**chain, "invoice": invoice}

    def _add_row_4847(self, batch_name, chain):
        doc = frappe.get_doc("Direct Debit Batch", batch_name)
        row = frappe.copy_doc(doc.invoices[0])
        row.update(
            {
                "invoice": chain["invoice"].name,
                "member": chain["member"].name,
                "membership": chain["membership"].name,
            }
        )
        self._use_mandate_4847(row, chain["mandate"])
        doc.append("invoices", row)
        doc.save()

    def _asked_4847(self, batch):
        """The invoices in the file that this batch made on submit."""
        batch.reload()
        content = frappe.get_doc("File", {"file_url": batch.sepa_file}).get_content()
        return content.decode() if isinstance(content, bytes) else content

    def _assert_collected_4847(self, chain):
        batch = self._draft_4847(chain)
        batch.submit()
        xml = self._asked_4847(batch)
        self.assertIn(chain["mandate"].mandate_id, xml)
        self.assertIn(build_end_to_end_id(chain["invoice"].name), xml)


class TestRowIsRefused4847(MandatePurposeBase4847):
    def test_a_donation_mandate_on_a_membership_invoice(self):
        chain = self._with_donation_mandate_4847(self._chain_4741("DonOnly"))
        message = self._refused_4847(lambda: self._draft_4847(chain), chain, "Row 1", "for donations")
        self.assertIn("this invoice is for memberships", message)
        self.assertIn("mark it as 'Used for Memberships'. Otherwise use the member's own active", message)
        self.assertIn("or remove the row", message)

    def test_a_mandate_for_memberships_or_for_both_is_collected(self):
        chain = self._chain_4741("MemOnly")
        self._assert_collected_4847(chain)
        chain = self._chain_4741("Both")
        self._mark_mandate_4847(chain, memberships=1, donations=1)
        self._assert_collected_4847(chain)

    def test_a_mandate_for_something_else_or_without_a_purpose(self):
        chain = self._chain_4741("OtherPurpose")
        self._mark_mandate_4847(chain, memberships=0, other=1)
        self._refused_4847(lambda: self._draft_4847(chain), chain, "for other collections")
        self._mark_mandate_4847(chain, memberships=0)
        self._refused_4847(lambda: self._draft_4847(chain), chain, "not marked for any purpose")

    def test_a_donation_invoice_needs_a_mandate_for_donations(self):
        chain = self._donation_invoice_4847(self._chain_4741("DonInvoice"))
        message = self._refused_4847(lambda: self._draft_4847(chain), chain, "for memberships")
        self.assertIn("this invoice is for donations", message)
        self.assertIn("'Used for Donations'", message)
        self._assert_collected_4847(self._with_donation_mandate_4847(chain))

    def test_dues_with_a_donation_on_one_invoice_are_dues(self):
        chain = self._chain_4741("DuesAndGift")
        self._link_donation_4847(chain["invoice"])
        gift = self._with_donation_mandate_4847(chain)
        self._refused_4847(lambda: self._draft_4847(gift), gift, "this invoice is for memberships")
        self._assert_collected_4847(chain)

    def test_dues_without_a_dues_schedule(self):
        """By the mark on the invoice, or by an item that the app itself makes for dues."""
        chain = self._with_donation_mandate_4847(self._chain_4741("NoSchedule"))
        for fields in (
            {"is_membership_invoice": 1},
            {"item_code": "Membership Dues - Monthly"},
            {"item_code": "DUES-REGULAR-MONTHLY"},
            {"item_code": "MEMBERSHIP-FEE"},
            {"item_code": "MEMBERSHIP"},
            {"item_code": "Membership Dues"},
            {"item_code": "Membership Contribution"},
        ):
            with self.subTest(**fields):
                dues = self._invoice_4847(chain, **fields)
                self._refused_4847(lambda c=dues: self._draft_4847(c), dues, "invoice is for memberships")

    def test_every_item_code_for_dues_in_the_app_is_known(self):
        """Red here: the app got another item for dues. Add its code to DUES_ITEM_CODES or DUES_ITEM_PREFIXES."""
        found = _item_codes_for_dues_in_the_app()
        self.assertLessEqual(
            {"MEMBERSHIP", "MEMBERSHIP-FEE", "Membership Contribution", "Membership Dues - ", "DUES-"},
            set(found),
            "the search no longer finds the codes that are there",
        )
        unknown = {code: path for code, path in found.items() if not mandate_candidates.is_dues_item_code(code)}
        self.assertEqual(unknown, {})

    def test_the_item_of_a_membership_type(self):
        chain = self._with_donation_mandate_4847(self._chain_4741("TypeItem"))
        membership_type = frappe.get_doc("Membership Type", chain["membership"].membership_type)
        item = membership_type.get_or_create_membership_item()
        self.assertTrue(item.startswith("MEM-"))
        dues = self._invoice_4847(chain, item_code=item)
        self._refused_4847(lambda: self._draft_4847(dues), dues, "invoice is for memberships")
        # Made by staff: only the start of the code is the same.
        mug = frappe.get_doc(
            {
                "doctype": "Item",
                "item_code": "MEM-MUG-4847",
                "item_group": frappe.db.get_value("Item Group", {"is_group": 0, "name": ["!=", "Memberships"]}),
                "stock_uom": "Nos",
                "is_stock_item": 0,
            }
        ).insert()
        self._assert_collected_4847(self._invoice_4847(chain, item_code=mug.name))

    def test_a_word_alone_does_not_refuse_a_row(self):
        """Staff cannot change these texts after the submit. They read a warning instead."""
        frappe.db.set_single_value("Verenigingen Payments Settings", "dues_keywords", "contributie, bijdrage")
        chain = self._with_donation_mandate_4847(self._chain_4741("Word"))
        for warned, fields in (
            (True, {"remarks": "bijdrage/contributie"}),
            (True, {"remarks": "Donatie, geen contributie"}),
            (True, {"item_name": "Donatie naast contributie"}),
            (True, {"item_name": "Vrijwillige bijdrage"}),
            (False, {"item_name": "Lidmaatschap 2026"}),
            (False, {"item_name": "Membership Dues - Monthly"}),  # the name is free text, the code is not
            (False, {"item_name": "Cursus"}),
        ):
            with self.subTest(**fields):
                case = self._invoice_4847(chain, **fields)
                frappe.clear_messages()
                self._assert_collected_4847(case)
                warnings = [m for m in frappe.get_message_log() if "may be for memberships" in m["message"]]
                self.assertEqual(bool(warnings), warned)
                for fact in (case["invoice"].name, case["mandate"].mandate_id) if warned else ():
                    self.assertIn(fact, warnings[0]["message"])

        # A mandate for memberships needs no warning.
        frappe.clear_messages()
        dues = self._chain_4741("WordMembership")
        self._assert_collected_4847(self._invoice_4847(dues, remarks="Contributie 2026"))
        self.assertNotIn("may be for memberships", str(frappe.get_message_log()))

    def test_the_word_does_not_overrule_a_source_donation(self):
        chain = self._chain_4741("WordAndGift")
        chain = self._invoice_4847(chain, remarks="Donatie, geen contributie")
        self._link_donation_4847(chain["invoice"])
        self._refused_4847(lambda: self._draft_4847(chain), chain, "this invoice is for donations")
        frappe.clear_messages()
        self._assert_collected_4847(self._with_donation_mandate_4847(chain))
        self.assertNotIn("may be for memberships", str(frappe.get_message_log()))

    def test_a_mandate_that_is_not_active_is_not_to_be_marked(self):
        chain = self._with_donation_mandate_4847(self._chain_4741("Cancelled"))
        frappe.db.set_value("SEPA Mandate", chain["mandate"].name, "status", "Cancelled")
        message = self._refused_4847(lambda: self._draft_4847(chain), chain, "Cancelled", "own active mandate")
        self.assertNotIn("mark it", message)
        self.assertIn("cannot be used. Use the member's own active mandate", message)

    def test_an_invoice_of_an_unknown_kind_is_not_refused(self):
        for mandate in ("memberships", "donations"):
            with self.subTest(mandate=mandate):
                chain = self._chain_4741("UnknownKind")
                if mandate == "donations":
                    chain = self._with_donation_mandate_4847(chain)
                chain["invoice"] = self._second_invoice_4741(chain, 25)
                self._assert_collected_4847(chain)

    def test_a_row_that_a_save_adds_or_changes(self):
        good = self._chain_4741("Changed")
        gift = self._with_donation_mandate_4847(good)
        batch = self._draft_4847(good)

        def swap_the_mandate():
            doc = frappe.get_doc("Direct Debit Batch", batch.name)
            doc.invoices[0].update(
                {"mandate_reference": gift["mandate"].mandate_id, "iban": gift["mandate"].iban}
            )
            doc.save()

        self._refused_4847(swap_the_mandate, gift, "for donations")

        # A row that is added cannot be in the file that the draft already has.
        added = self._with_donation_mandate_4847(self._chain_4741("Added"))

        def add_a_row():
            self._add_row_4847(batch.name, added)

        self._refused_4847(add_a_row, added, "Row 2")
        batch.generate_sepa_xml()
        self._refused_4847(add_a_row, added, "Row 2")

    def test_a_new_batch_cannot_say_that_it_has_a_file(self):
        chain = self._with_donation_mandate_4847(self._chain_4741("ClaimsFile"))
        good = self._draft_4847(self._chain_4741("ClaimsFileSource"))
        copy = frappe.copy_doc(good)
        copy.docstatus = 0
        copy.sepa_file_generated = 1
        copy.invoices[0].update(
            {
                "invoice": chain["invoice"].name,
                "member": chain["member"].name,
                "membership": chain["membership"].name,
                "mandate_reference": chain["mandate"].mandate_id,
                "iban": chain["mandate"].iban,
            }
        )
        self._refused_4847(copy.insert, chain, "for donations")

    def test_the_screen_that_makes_a_batch_gives_the_reason(self):
        """It takes the mandate for memberships, also for a donation invoice."""
        chain = self._donation_invoice_4847(self._chain_4741("Screen"))
        self.expectErrorLog("SEPA Batch Creation")
        result = create_sepa_batch_validated(**self._create_payload_4741(chain, 25))
        self.assertIs(result["success"], False)
        self.assertIn("this invoice is for donations", str(result["errors"]))
        self.assertIn(chain["invoice"].name, str(result["errors"]))


class TestExistingBatch4847(MandatePurposeBase4847):
    """Rows from before this check. Shortcut: the mandate loses its mark after the batch was made."""

    def _old_draft_4847(self, first_name):
        chain = self._chain_4741(first_name)
        batch = self._draft_4847(chain)
        self._mark_mandate_4847(chain, memberships=0, donations=1)
        return chain, frappe.get_doc("Direct Debit Batch", batch.name)

    def _old_sent_4847(self, first_name):
        """Submitted with its real file, and then sent."""
        chain = self._chain_4741(first_name)
        batch = self._draft_4847(chain)
        batch.submit()
        self._mark_mandate_4847(chain, memberships=0, donations=1)
        return chain, batch.name

    def test_a_draft_can_be_saved_and_is_refused_at_submit(self):
        chain, batch = self._old_draft_4847("OldDraft")
        batch.batch_description = "changed"
        batch.save()
        batch._automated_processing = True  # as in _another_batch_4741
        # "Row 1": by the check at submit, which refuses for one row; the file would leave that row out.
        self._refused_4847(batch.submit, chain, "Row 1", "for donations")

        # What the message says: the member's mandate for memberships.
        chain["mandate"] = self.factory.create_test_sepa_mandate(
            member=chain["member"].name, used_for_memberships=1
        )
        batch = frappe.get_doc("Direct Debit Batch", batch.name)
        batch.invoices[0].update(
            {"mandate_reference": chain["mandate"].mandate_id, "iban": chain["mandate"].iban}
        )
        batch._automated_processing = True
        batch.submit()
        self.assertIn(chain["mandate"].mandate_id, self._asked_4847(batch))

    def test_a_draft_that_already_has_a_file(self):
        """The bank may have that file: the batch can be saved, submitted and marked as paid."""
        chain = self._chain_4741("OldDraftFile")
        batch = self._draft_4847(chain)
        batch.generate_sepa_xml()
        self._mark_mandate_4847(chain, memberships=0, donations=1)
        batch = frappe.get_doc("Direct Debit Batch", batch.name)
        batch.batch_description = "changed"
        batch.save()
        batch._automated_processing = True
        batch.submit()
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)

    def test_a_draft_whose_file_leaves_the_row_out(self):
        """The bank may have the file with the other row, so the submit goes on."""
        bad, control = self._chain_4741("DraftLeftOut"), self._chain_4741("DraftInFile")
        (name,) = self._optimizer_batches_4741()
        self._mark_mandate_4847(bad, memberships=0, donations=1)
        self.assertEqual(self._generate_4741(name)[0], "25.00")
        self.assertEqual(self._row_4741(name, bad).status, "Failed")
        frappe.get_doc("Direct Debit Batch", name).submit()
        self.assertEqual(mark_invoices_as_paid(name), 1)
        self.assertEqual(self._invoice_state_4741(control), ("Paid", 0.0))
        self.assertEqual(self._invoice_state_4741(bad)[1], 25.0)

    def test_the_first_file_leaves_the_row_out(self):
        """Submitted by someone who may not make the file (#1224); it is made later."""
        bad, control = self._chain_4741("NotInFile"), self._chain_4741("InFile")
        (name,) = self._optimizer_batches_4741()
        with patch(XML_GENERATION_4741):
            frappe.get_doc("Direct Debit Batch", name).submit()
        self._mark_mandate_4847(bad, memberships=0, donations=1)

        total, asked = self._generate_4741(name)
        self.assertEqual((total, set(asked)), ("25.00", {build_end_to_end_id(control["invoice"].name)}))
        row = self._row_4741(name, bad)
        self.assertEqual(row.status, "Failed")
        for fact in (bad["mandate"].mandate_id, "for donations", "'Used for Memberships'"):
            self.assertIn(fact, row.result_message)
        self.assertNotIn("remove the row", row.result_message)  # nobody can: the batch is submitted
        code = frappe.db.get_value("Direct Debit Batch Invoice", row.name, "result_code")
        self.assertEqual(code, ROW_NOT_IN_FILE_CODE)
        self.assertIn(bad["invoice"].name, frappe.db.get_value("Direct Debit Batch", name, "batch_log"))
        self.assertEqual(mark_invoices_as_paid(name), 1)

        # Marked for memberships after all, the row is in the next file.
        self._mark_mandate_4847(bad, memberships=1, donations=1)
        self.assertEqual(self._rebuilt_4741(name)[0], "50.00")

    def test_a_first_file_without_any_row_is_refused(self):
        chain, batch = self._old_draft_4847("NothingLeft")
        # Shortcut: submitted before this check, without a file.
        with patch.object(type(batch), "validate"), patch(XML_GENERATION_4741):
            batch.submit()
        doc = frappe.get_doc("Direct Debit Batch", batch.name)
        # The whole reason, up to its last words.
        self._refused_4847(doc.generate_sepa_xml, chain, "'Used for Memberships'.", f"Cancel batch {batch.name}")

    def test_marking_as_paid_and_a_return(self):
        chain, name = self._old_sent_4847("OldPaid")
        process_batch(name)
        self.assertEqual(mark_invoices_as_paid(name), 1)
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
        self.assertEqual(self._return_4741(chain, 25.0)["status"], "processed")
        self.assertEqual(self._invoice_state_4741(chain)[1], 25.0)

    def test_rolling_back(self):
        _chain, name = self._old_sent_4847("OldRollback")
        self.assertIs(self._rollback_4741(name)["success"], True)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, "status"), "Rolled Back")

    def test_cancelling(self):
        _chain, name = self._old_sent_4847("OldCancel")
        frappe.get_doc("Direct Debit Batch", name).cancel()
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, ["docstatus", "status"]), (2, "Cancelled"))

    def test_an_edit_after_the_submit(self):
        _chain, name = self._old_sent_4847("OldEdit")
        batch = frappe.get_doc("Direct Debit Batch", name)
        batch.status = "Submitted"
        batch.save()
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, "status"), "Submitted")

    def test_a_file_that_is_made_again_repeats_the_row(self):
        chain, name = self._old_sent_4847("OldRebuild")
        self.assertEqual(self._rebuilt_4741(name)[1].keys(), {build_end_to_end_id(chain["invoice"].name)})


class TestBatchWithAFile4847(MandatePurposeBase4847):
    """Rows of an existing file are repeated without this check, so a change after the file is checked."""

    def _draft_with_a_file_4847(self, chain):
        batch = self._draft_4847(chain)
        batch.generate_sepa_xml()
        return batch

    def _stored_mandate_4847(self, batch_name):
        return frappe.db.get_value("Direct Debit Batch Invoice", {"parent": batch_name}, "mandate_reference")

    def test_a_row_that_is_saved_on_its_own(self):
        good = self._chain_4741("OwnSave")
        gift = self._with_donation_mandate_4847(good)
        batch = self._draft_with_a_file_4847(good)

        def save_the_row(mandate):
            row = frappe.get_doc("Direct Debit Batch Invoice", batch.invoices[0].name)
            self._use_mandate_4847(row, mandate)
            row.save()

        self._refused_4847(lambda: save_the_row(gift["mandate"]), gift, "Row 1", "for donations")
        self.assertEqual(self._stored_mandate_4847(batch.name), good["mandate"].mandate_id)

        # The other changes of a row, and a mandate for both, are still accepted.
        frappe.db.set_value("SEPA Mandate", gift["mandate"].name, "used_for_memberships", 1)
        save_the_row(gift["mandate"])
        self.assertEqual(self._stored_mandate_4847(batch.name), gift["mandate"].mandate_id)

    def test_a_field_of_a_row_that_is_set_through_the_api(self):
        good = self._chain_4741("SetValue")
        gift = self._with_donation_mandate_4847(good)
        batch = self._draft_with_a_file_4847(good)
        self._refused_4847(
            lambda: frappe.client.set_value(
                "Direct Debit Batch Invoice",
                batch.invoices[0].name,
                {"mandate_reference": gift["mandate"].mandate_id, "iban": gift["mandate"].iban},
            ),
            gift,
            "for donations",
        )

    def _refill_4847(self, batch_name, row_name):
        response = apply_conflict_resolutions(batch_name, [{"action": "update_mandate", "entry_id": row_name}])
        return (response.get("data") or response)["resolution_results"][0]

    def test_a_refill_from_the_active_mandate(self):
        """The refill takes the mandate for memberships, which a donation invoice does not need."""
        chain = self._chain_4741("Refill")
        gift = self._with_donation_mandate_4847(self._donation_invoice_4847(chain))
        batch = self._draft_with_a_file_4847(gift)
        result = self._refill_4847(batch.name, batch.invoices[0].name)
        self.assertIs(result["success"], False)
        self.assertIn("this invoice is for donations", result["message"])
        self.assertEqual(self._stored_mandate_4847(batch.name), gift["mandate"].mandate_id)

        dues = self._draft_with_a_file_4847(chain)
        self.assertIs(self._refill_4847(dues.name, dues.invoices[0].name)["success"], True)

    def _draft_whose_file_left_a_row_out_4847(self):
        """(the row's chain, batch): a donation invoice whose mandate is no longer for donations."""
        bad = self._donation_invoice_4847(self._chain_4741("StaysOut"))
        self._mark_mandate_4847(bad, memberships=1, donations=1)
        batch = self._draft_4847(bad)
        self._add_row_4847(batch.name, self._chain_4741("StaysIn"))
        self._mark_mandate_4847(bad, memberships=1)
        self.assertEqual(self._generate_4741(batch.name)[0], "25.00")
        self.assertEqual(self._row_4741(batch.name, bad).status, "Failed")
        return bad, frappe.get_doc("Direct Debit Batch", batch.name)

    def test_a_row_that_was_left_out_stays_out(self):
        bad, batch = self._draft_whose_file_left_a_row_out_4847()
        self.assertEqual(self._rebuilt_4741(batch.name)[0], "25.00")

        # The refill finds the same mandate again: that does not put the row in the file.
        result = self._refill_4847(batch.name, batch.invoices[0].name)
        self.assertIn("this invoice is for donations", result["message"])

        def make_pending():
            doc = frappe.get_doc("Direct Debit Batch", batch.name)
            doc.invoices[0].status = "Pending"
            doc.save()

        self._refused_4847(make_pending, bad, "Row 1")
        self.assertEqual(self._rebuilt_4741(batch.name)[0], "25.00")

    def test_a_row_from_another_batch(self):
        chain = self._chain_4741("Moved")
        moved = self._draft_4847(chain)
        self._mark_mandate_4847(chain, memberships=0, donations=1)
        target = self._draft_with_a_file_4847(self._chain_4741("Target"))
        row = frappe.get_doc("Direct Debit Batch Invoice", moved.invoices[0].name)
        row.parent = target.name
        with self.assertRaisesRegex(frappe.ValidationError, "cannot be created or re-pointed"):
            row.save()

    def test_a_change_in_the_form_that_is_not_saved(self):
        """The button sends the form's own copy of the batch, and the file is made from that copy."""
        good = self._chain_4741("Unsaved")
        gift = self._with_donation_mandate_4847(good)
        batch = self._draft_with_a_file_4847(good)
        copy = frappe.get_doc("Direct Debit Batch", batch.name)
        self._use_mandate_4847(copy.invoices[0], gift["mandate"])
        self._refused_4847(copy.generate_sepa_xml, gift, "for donations")

        # Nor does that copy decide whether there is a file.
        claims = self._chain_4741("ClaimsAFile")
        without = self._draft_4847(claims)
        self._mark_mandate_4847(claims, memberships=0, donations=1)
        copy = frappe.get_doc("Direct Debit Batch", without.name)
        copy.sepa_file_generated = 1
        self._refused_4847(copy.generate_sepa_xml, claims, "for donations")


class TestAutomatedBatches4847(MandatePurposeBase4847):
    """The jobs only pick invoices with a dues schedule, and only mandates for memberships."""

    def _members_4847(self):
        """(two mandates and a gift on the invoice, only a donation mandate, an ordinary member)"""
        two = self._chain_4741("TwoMandates", overdue=True)
        self._with_donation_mandate_4847(two)
        self._link_donation_4847(two["invoice"])
        gift_only = self._chain_4741("GiftOnly", overdue=True)
        self._mark_mandate_4847(gift_only, memberships=0, donations=1)
        return two, gift_only, self._chain_4741("Ordinary", overdue=True)

    def _assert_rows_4847(self, names, members):
        two, _gift_only, ordinary = members
        rows = frappe.get_all(
            "Direct Debit Batch Invoice",
            filters={"parent": ["in", names]},
            fields=["invoice", "mandate_reference"],
        )
        self.assertEqual(
            {r.invoice: r.mandate_reference for r in rows},
            {c["invoice"].name: c["mandate"].mandate_id for c in (two, ordinary)},
        )

    def test_the_monthly_job(self):
        members = self._members_4847()
        self._assert_rows_4847([self._monthly_batch_4741().name], members)

    def test_the_optimizer(self):
        members = self._members_4847()
        self._assert_rows_4847(self._optimizer_batches_4741(), members)

    def test_a_retry(self):
        chain = self._chain_4741("Retry", overdue=True)
        self._with_donation_mandate_4847(chain)
        self._link_donation_4847(chain["invoice"])
        retry = frappe.get_doc(
            {
                "doctype": "SEPA Payment Retry",
                "invoice": chain["invoice"].name,
                "member": chain["member"].name,
                "membership": chain["membership"].name,
                "original_amount": 25,
                "status": "Scheduled",
                "retry_count": 1,
                "next_retry_date": today(),
            }
        ).insert()
        result = execute_payment_retry(retry_record=retry.name)
        self.assertIs(result["success"], True, result)
        batch = frappe.get_doc("Direct Debit Batch", result["data"]["batch"])
        self.assertIn(chain["mandate"].mandate_id, self._asked_4847(batch))


class TestLockErrors4847(MandatePurposeBase4847):
    """A lock error or a time limit says nothing about the row: it is not refused or left out for it."""

    CHECK = "mandate_purpose_problem"

    def _deferred_4847(self):
        chain, other = self._chain_4741("LockFile"), self._chain_4741("LockOther")
        (name,) = self._optimizer_batches_4741()
        with patch(XML_GENERATION_4741):
            frappe.get_doc("Direct Debit Batch", name).submit()
        frappe.db.savepoint("lock_4847")
        return chain, other, name

    def test_lock_errors(self):
        chain, _other, name = self._deferred_4847()
        fresh = self._chain_4741("LockSave")
        for code, error in (
            (1213, frappe.QueryDeadlockError),
            (1205, frappe.QueryTimeoutError),
            (1020, frappe.QueryDeadlockError),
        ):
            for action in (
                lambda: frappe.get_doc("Direct Debit Batch", name).generate_sepa_xml(),
                lambda: self._draft_4847(fresh),
            ):
                with self.subTest(code=code):
                    with driver_fault(code, frames={self.CHECK}) as fired:
                        with self.assertRaises(error):
                            action()
                    self.assertTrue(fired, "the fault never fired")
                    self.assertEqual(self._row_4741(name, chain).status, "Pending")

    def test_a_time_limit(self):
        chain, _other, name = self._deferred_4847()

        def stop(*args, **kwargs):
            raise JobTimeoutException("time limit 4847")

        # Mock justified: the queue raises this at any line of the job.
        with patch.object(mandate_candidates, self.CHECK, side_effect=stop) as fired:
            with self.assertRaisesRegex(frappe.ValidationError, "time limit 4847"):
                frappe.get_doc("Direct Debit Batch", name).generate_sepa_xml()
            with self.assertRaises(JobTimeoutException):
                self._draft_4847(self._chain_4741("TimeSave"))
        self.assertEqual(fired.call_count, 2)
        self.assertEqual(self._row_4741(name, chain).status, "Pending")
