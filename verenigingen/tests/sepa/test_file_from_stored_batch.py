"""The SEPA file is made from the batch as it is stored, and each row is checked against its invoice.

The files are made by the real generator. Amounts: every invoice is 25.00.
"""

import json
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return
from frappe.utils import add_days, getdate, today
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.sepa.test_batch_with_a_file_4918 import (
    BATCH,
    ROW,
    BatchWithAFileBase4918,
    TwoSessionsBase4918,
)
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.verenigingen_payments.api.dd_batch_workflow_controller import trigger_sepa_generation
from verenigingen.verenigingen_payments.api.sepa_batch_ui import get_open_batch_invoice_names
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    process_batch,
    sepa_file_was_not_sent,
)
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id


class StoredBatchBase(BatchWithAFileBase4918):
    def _submitted(self, *names):
        """(chains, a submitted batch that has no file yet)"""
        chains, batch = self._draft_4918(*names)
        with patch(XML_GENERATION_4741):
            self._submit_4918(batch)
        return chains, frappe.get_doc(BATCH, batch.name)

    def _press_the_button(self, values=None, **call):
        """What the browser sends: the form's values, or with ``dt`` and ``dn`` only a name."""
        if values:
            call["docs"] = json.dumps(values)
        request = Request(EnvironBuilder(method="POST", path="/api/method/run_doc_method").get_environ())
        # Mock justified: Infrastructure - run_doc_method reads the request and appends to the response.
        with (
            patch.object(frappe.local, "request", request, create=True),
            patch.object(frappe.local, "response", frappe._dict(docs=[])),
        ):
            frappe.handler.run_doc_method(method="generate_sepa_xml", **call)
            return frappe.response.docs[0]

    def _form(self, batch):
        return json.loads(frappe.get_doc(BATCH, batch.name).as_json())

    def _asked(self, batch):
        url = frappe.db.get_value(BATCH, batch.name, "sepa_file")
        content = frappe.get_doc("File", {"file_url": url}).get_content()
        self._xml = content.decode() if isinstance(content, bytes) else content
        return self._amounts_in_4741(self._xml)[1]

    def _expected(self, *chains, amount="25.00"):
        return {build_end_to_end_id(chain["invoice"].name): amount for chain in chains}

    def _plant(self, batch, index, **values):
        """Shortcut: a row from before the checks on save."""
        frappe.db.set_value(ROW, batch.invoices[index].name, values, update_modified=False)


class TestFileFromStoredBatch(StoredBatchBase):
    def test_values_that_are_not_saved_are_not_used(self):
        _chains, batch = self._submitted("UnsavedA", "UnsavedB")
        added = self._chain_4741("UnsavedNew")
        new_row = {"doctype": ROW, "idx": 3, "parentfield": "invoices", **self._row_for_4918(added)}
        cases = {
            "Amount": lambda form: form["invoices"][0].update(amount=5),
            "Member Name": lambda form: form["invoices"][0].update(member_name="Somebody Else"),
            "IBAN": lambda form: form["invoices"][0].update(iban="NL00BANK0000000000"),
            "Batch Date": lambda form: form.update(batch_date=add_days(today(), 9)),
            "Scheme": lambda form: form.update(batch_type="B2B"),
            "row 1 was removed": lambda form: form["invoices"].pop(0),
            "row 3 is new": lambda form: form["invoices"].append(new_row),
        }
        for changed, apply in cases.items():
            with self.subTest(changed=changed):
                form = self._form(batch)
                apply(form)
                self._refused_4918(batch, lambda: self._press_the_button(form), changed, "Save the batch first")

    def test_a_batch_that_was_never_saved(self):
        chain = self._chain_4741("NeverSaved")
        form = {"doctype": BATCH, "name": "new-batch-1", "__islocal": 1, "batch_date": add_days(today(), 6)}
        form["invoices"] = [{"doctype": ROW, **self._row_for_4918(chain)}]
        self._refused_any_4918(lambda: self._press_the_button(form), "Save the batch first")

    def test_the_form_without_changes(self):
        chains, batch = self._submitted("SavedA", "SavedB")
        form = self._form(batch)
        form["invoices"][0]["amount"] = "25.00"  # a form can send text
        answer = self._press_the_button(form)
        self.assertEqual(self._asked(batch), self._expected(*chains))
        self.assertEqual(answer.sepa_file, frappe.db.get_value(BATCH, batch.name, "sepa_file"))
        self.assertEqual(answer.status, "Generated")

    def test_other_values_of_the_form_do_not_count(self):
        """Not in the file, so no reason to refuse. The stored values decide."""
        chains, batch = self._submitted("OtherValues")
        form = self._form(batch)
        form.update(sepa_message_id="FORM-ID", sepa_generation_date="2001-01-01 00:00:00", status="Processed")
        self._press_the_button(form)
        self.assertEqual(self._asked(batch), self._expected(*chains))
        for value in ("FORM-ID", "2001-01-01"):
            self.assertNotIn(value, self._xml)
        self.assertEqual(frappe.db.get_value(BATCH, batch.name, "status"), "Generated")

    def test_only_a_name(self):
        chains, batch = self._submitted("OnlyName")
        self._press_the_button(dt=BATCH, dn=batch.name)
        self.assertEqual(self._asked(batch), self._expected(*chains))

    def test_a_row_that_changed_after_the_batch_was_read(self):
        chains, batch = self._submitted("ReadEarlier")
        self._plant(batch, 0, amount=10)
        self._refused_4918(batch, batch.generate_sepa_xml, "Amount")
        frappe.get_doc(BATCH, batch.name).generate_sepa_xml()
        self.assertEqual(self._asked(batch), self._expected(*chains, amount="10.00"))

    def test_the_other_ways_to_make_the_file(self):
        chains, batch = self._draft_4918("OnSubmit")
        self._submit_4918(batch)
        self.assertEqual(self._asked(batch), self._expected(*chains))

        chains, batch = self._submitted("Approved")
        batch.db_set("approval_status", "Approved")
        trigger_sepa_generation(batch_name=batch.name)
        self.assertEqual(self._asked(batch), self._expected(*chains))

    def test_the_right_to_change_the_stored_batch(self):
        """Asked before the batch is read, also when only a name is given."""
        _chains, batch = self._submitted("Rights")
        asked = []

        def no_right(doctype, ptype="read", doc=None, *args, **kwargs):
            asked.append((doctype, ptype, doc))
            raise frappe.PermissionError

        get_doc = frappe.get_doc

        def not_the_batch(*args, **kwargs):
            self.assertNotEqual(args[0], BATCH, "the batch was read")
            return get_doc(*args, **kwargs)

        calls = (batch.generate_sepa_xml, lambda: trigger_sepa_generation(batch_name=batch.name))
        for call in calls:
            asked.clear()
            # Mock justified: every role that passes the gate of this action may also write a batch.
            with (
                patch("frappe.has_permission", no_right),
                # Mock justified: a spy that calls the real one, to see that the batch is not read.
                patch("frappe.get_doc", not_the_batch),
                self.assertRaises(frappe.PermissionError),
            ):
                call()
            self.assertEqual(asked, [(BATCH, "write", batch.name)])


class TestCollectionDate(StoredBatchBase):
    def _date_in_file(self, batch):
        self._asked(batch)
        return self._xml.split("<ReqdColltnDt>")[1].split("<")[0]

    def test_another_date(self):
        _chains, batch = self._submitted("NewDate")
        date = add_days(today(), 12)
        self._press_the_button(self._form(batch), args=json.dumps({"collection_date": date}))
        self.assertEqual(self._date_in_file(batch), date)
        self.assertEqual(frappe.db.get_value(BATCH, batch.name, "batch_date"), getdate(date))

    def test_today_and_no_date(self):
        _chains, batch = self._submitted("Today")
        batch.generate_sepa_xml(today())
        self.assertEqual(self._date_in_file(batch), today())
        _chains, batch = self._submitted("NoDate")
        batch.generate_sepa_xml()
        self.assertEqual(self._date_in_file(batch), str(getdate(batch.batch_date)))

    def test_a_date_that_cannot_be_used(self):
        _chains, batch = self._submitted("BadDate")
        for date, text in ((add_days(today(), -1), "in the past"), ("soon", "is not a date")):
            with self.subTest(date=date):
                before = self._in_database_4918(batch)
                self._refused_any_4918(lambda: batch.generate_sepa_xml(date), text)
                self.assertEqual(self._in_database_4918(batch), before)

    def test_the_date_of_an_existing_file(self):
        _chains, batch, asked = self._draft_and_file_4918("FileDate")
        date = str(getdate(batch.batch_date))
        self._refused_4918(batch, lambda: batch.generate_sepa_xml(add_days(date, 1)), "Batch Date", "submit it")
        frappe.db.delete("SEPA Batch Upload Log", {"batch_name": batch.name})  # else: the same file again
        frappe.get_doc(BATCH, batch.name).generate_sepa_xml(date)
        self.assertEqual((self._asked(batch), self._date_in_file(batch)), (asked[1], date))

        # The day itself can be over when the file is made again.
        frappe.db.set_value(BATCH, batch.name, "batch_date", add_days(today(), -1))
        frappe.get_doc(BATCH, batch.name).generate_sepa_xml(add_days(today(), -1))


class TestRowAgainstItsInvoice(StoredBatchBase):
    def test_refused_on_save(self):
        cases = {
            "above zero": {"amount": 0},
            "must be above zero": {"amount": -5},
            "only EUR": {"currency": "USD"},
            "only 25.00 is still owed": {"amount": 25.01},
        }
        chains, batch = self._draft_4918("SaveA", "SaveB")
        for text, values in cases.items():
            with self.subTest(values=values):
                doc = self._stored_doc_4918(batch)
                doc.invoices[0].update(values)
                message = self._message_of(doc.save)
                self.assertIn(text, message)
                self.assertIn(chains[0]["invoice"].name, message)

    def _message_of(self, action):
        frappe.db.savepoint("message_of")
        with self.assertRaises(frappe.ValidationError) as refused:
            action()
        frappe.db.rollback(save_point="message_of")
        return str(refused.exception)

    def _unlink(self, chain):
        """An invoice that only has a customer."""
        frappe.db.set_value(
            "Sales Invoice", chain["invoice"].name, {"membership_dues_schedule_display": None, "member": None}
        )

    def test_the_invoice_of_another_member(self):
        (first, second), batch = self._draft_4918("OwnerA", "OwnerB")
        for by_customer in (False, True):
            if by_customer:
                self._unlink(first)
                self._unlink(second)
                self._stored_doc_4918(batch).save()  # their own invoices are fine
            with self.subTest(by_customer=by_customer):
                doc = self._stored_doc_4918(batch)
                doc.remove(doc.invoices[1])
                doc.invoices[0].update({**self._row_for_4918(second), "invoice": first["invoice"].name})
                self.assertIn("invoice does not belong to the row's member", self._message_of(doc.save))

    def test_an_invoice_whose_member_is_not_known(self):
        """The customer of a donor need not be linked to a member. That is no reason to refuse."""
        (chain,), batch = self._draft_4918("Unknown")
        self._unlink(chain)
        frappe.db.set_value("Member", chain["member"].name, "customer", None)
        self._stored_doc_4918(batch).save()
        self.assertEqual(self._generate_4741(batch.name)[1], self._expected(chain))

    def test_an_invoice_paid_for_another_member(self):
        (payer, other), batch = self._draft_4918("Payer", "PaidFor")
        self._unlink(payer)
        invoice = {"customer": other["invoice"].customer, "custom_paying_for_member": payer["member"].name}
        frappe.db.set_value("Sales Invoice", payer["invoice"].name, invoice)
        self._stored_doc_4918(batch).save()
        self.assertEqual(self._generate_4741(batch.name)[1], self._expected(payer, other))

    def test_left_out_when_the_file_is_made(self):
        (wrong, good), batch = self._submitted("FileA", "FileB")
        other = self._chain_4741("FileOther")
        cases = {
            "above zero": {"amount": 0},
            "must be above zero": {"amount": -5},
            "row is in USD": {"currency": "USD"},
            "only 25.00 is still owed": {"amount": 25.01},
            "does not belong to the row's member": {"invoice": other["invoice"].name},
        }
        for text, values in cases.items():
            with self.subTest(values=values):
                self._assert_left_out(batch, good, text, lambda values=values: self._plant(batch, 0, **values))
        for text, values in {"invoice is in USD": {"currency": "USD"}, "not submitted": {"docstatus": 2}}.items():
            with self.subTest(invoice=values):
                name = wrong["invoice"].name
                self._assert_left_out(
                    batch, good, text, lambda values=values: frappe.db.set_value("Sales Invoice", name, values)
                )

    def test_a_row_that_was_saved_on_its_own(self):
        """Checked when the file is made, like every row."""
        (_first, good), batch = self._draft_4918("AloneA", "AloneB")
        other = self._chain_4741("AloneOther")
        cases = {
            "must be above zero": {"amount": -5},
            "mandate does not belong": {
                "mandate_reference": other["mandate"].mandate_id,
                "iban": other["mandate"].iban,
            },
            "invoice does not belong": {
                "member": other["member"].name,
                "mandate_reference": other["mandate"].mandate_id,
                "iban": other["mandate"].iban,
            },
        }
        for text, values in cases.items():
            with self.subTest(text=text):
                row = frappe.get_doc(ROW, batch.invoices[0].name)
                self._assert_left_out(batch, good, text, row.update(values).save)

    def test_an_invoice_that_was_cancelled(self):
        (cancelled, good), batch = self._draft_4918("CancelledA", "CancelledB")
        frappe.get_doc("Sales Invoice", cancelled["invoice"].name).cancel()
        self._assert_left_out(batch, good, "the invoice is not submitted", lambda: None)

    def _assert_left_out(self, batch, good, text, change):
        frappe.db.savepoint("left_out")
        change()
        self.assertEqual(self._generate_4741(batch.name)[1], self._expected(good))
        self.assertIn(text, frappe.db.get_value(ROW, batch.invoices[0].name, "result_message"))
        frappe.db.rollback(save_point="left_out")

    def _credit(self, invoice, amount):
        note = make_sales_return(invoice)
        note.update_outstanding_for_self = 0
        note.items[0].rate = amount
        note.insert()
        note.submit()
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount"), 25 - amount)

    def test_an_invoice_that_does_not_exist(self):
        """Frappe does not delete an invoice in a batch, so only a planted row gets here."""
        for case, reference in (("planted", "NO-SUCH-INVOICE"), ("empty", None)):
            with self.subTest(case=case):
                (_gone, good), batch = self._submitted(f"NoInvoice{case}A", f"NoInvoice{case}B")
                self._plant(batch, 0, invoice=reference)
                self.assertEqual(self._generate_4741(batch.name)[1], self._expected(good))
                row = frappe.get_doc(ROW, batch.invoices[0].name)
                self.assertEqual((row.status, row.result_code), ("Failed", ROW_NOT_IN_FILE_CODE))
                self.assertIn("does not exist", row.result_message)

    def test_part_of_an_invoice(self):
        paid = self._chain_4741("PartPaid", paid=10)
        less, credited = self._chain_4741("Less"), self._chain_4741("Credited")
        self._credit(credited["invoice"].name, 5)
        batch = self._another_batch_4741(paid, 15, submit=False)
        batch.append("invoices", {**self._row_for_4918(less), "amount": 10})
        batch.append("invoices", {**self._row_for_4918(credited), "amount": 20})
        batch.save()
        self.assertEqual(
            self._generate_4741(batch.name)[1],
            {
                **self._expected(paid, amount="15.00"),
                **self._expected(less, amount="10.00"),
                **self._expected(credited, amount="20.00"),
            },
        )

    def test_two_rows_for_one_invoice(self):
        """A save refuses this. An older batch can have it: together never more than the invoice."""
        (first, second), batch = self._submitted("TwiceA", "TwiceB")
        for amounts, total in (((10, 15), "25.00"), ((25, 25), "25.00"), ((20, 15), "20.00")):
            with self.subTest(amounts=amounts):
                frappe.db.savepoint("twice")
                self._plant(batch, 0, amount=amounts[0])
                self._plant(
                    batch,
                    1,
                    amount=amounts[1],
                    invoice=first["invoice"].name,
                    member=first["member"].name,
                    mandate_reference=first["mandate"].mandate_id,
                    iban=first["mandate"].iban,
                )
                self.assertEqual(self._generate_4741(batch.name)[0], total)
                frappe.db.rollback(save_point="twice")

    def test_a_batch_with_a_file_is_not_judged_again(self):
        (first, second), batch, asked = self._draft_and_file_4918("KeptA", "KeptB")
        self._pay_4741(first["invoice"].name, 10)
        self._unlink(first)
        frappe.db.set_value("Member", first["member"].name, "customer", None)
        frappe.db.set_value("Member", second["member"].name, "customer", first["invoice"].customer)
        frappe.db.set_value("Sales Invoice", second["invoice"].name, "currency", "USD")
        frappe.db.delete("SEPA Batch Upload Log", {"batch_name": batch.name})  # else: the same file again
        self.assertEqual(self._generate_4741(batch.name), asked)
        frappe.db.set_value("Sales Invoice", second["invoice"].name, "currency", "EUR")
        self._stored_doc_4918(batch).save()
        self._submit_4918(batch)


class TestAMemberOrMandateThatStopped(StoredBatchBase):
    """Batches skip a member who left (#4648), also when the file is made later. One row never stops the rest."""

    def _strict(self, value):
        settings = ("Verenigingen Settings", "sepa_strict_mandate_validation")
        # Not cached, and the rollback after the test takes it back.
        frappe.db.set_single_value(*settings, value)

    def _mandate(self, chain, **values):
        frappe.db.set_value("SEPA Mandate", chain["mandate"].name, values)

    def _batches(self, tag):
        """Every way to a batch whose file is made now: (name, (first, second), batch)."""
        yield "draft", *self._draft_4918(f"{tag}DraftA", f"{tag}DraftB")
        yield "submitted", *self._submitted(f"{tag}SubmittedA", f"{tag}SubmittedB")
        for submit in (False, True):
            tag_again = f"{tag}Again{int(submit)}"
            chains, batch, _asked = self._draft_and_file_4918(tag_again + "A", tag_again + "B")
            if submit:
                self._submit_4918(batch)
            sepa_file_was_not_sent(batch.name, confirmed=1)
            yield f"not sent, submitted={submit}", chains, batch

    def _assert_only(self, batch, good, left_out, reason):
        """The file asks for ``good`` only, and the other row says why and is free."""
        self.assertEqual(self._generate_4741(batch.name)[1], self._expected(good))
        row = self._row_4741(batch.name, left_out)
        code = frappe.db.get_value(ROW, row.name, "result_code")
        self.assertEqual((row.status, code), ("Failed", ROW_NOT_IN_FILE_CODE))
        self.assertIn(reason, row.result_message)
        name = left_out["invoice"].name
        stored = frappe.db.get_value(BATCH, batch.name, ["batch_log", "entry_count", "total_amount"], as_dict=True)
        self.assertIn(name, stored.batch_log)
        self.assertEqual((stored.entry_count, stored.total_amount), (1, 25))
        self.assertFalse(get_open_batch_invoice_names(invoice=name))
        self.assertTrue(get_open_batch_invoice_names(invoice=good["invoice"].name))

    def _assert_booked_without(self, batch, left_out):
        """Submit when needed, to the bank, and paid: only the row that the file asked for."""
        if frappe.db.get_value(BATCH, batch.name, "docstatus") == 0:
            self._submit_4918(batch)
        process_batch(batch.name)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertEqual(self._row_4741(batch.name, left_out).status, "Failed")
        self.assertEqual(frappe.db.get_value("Sales Invoice", left_out["invoice"].name, "outstanding_amount"), 25)

    def test_a_member_who_left(self):
        for case, (left, stays), batch in self._batches("Left"):
            with self.subTest(case=case):
                self._member_status_4918(left, "Quit")
                self._assert_only(batch, stays, left, "is terminated (Quit)")
                self._assert_booked_without(batch, left)

    def test_which_members(self):
        (first, stays), batch = self._draft_4918("StatusA", "StatusB")
        for status in ("Quit", "Banned", "Deceased"):
            with self.subTest(status=status):
                frappe.db.savepoint("status")
                self._member_status_4918(first, status)
                self._assert_only(batch, stays, first, f"is terminated ({status})")
                frappe.db.rollback(save_point="status")
        self._member_status_4918(first, "Suspended")
        self.assertEqual(self._generate_4741(batch.name)[1], self._expected(first, stays))

    def test_whose_invoice_it_is(self):
        """By the dues schedule, then by the invoice. A row without a member does not hide who it is."""
        (left, stays), batch = self._submitted("OwnerLeftA", "OwnerLeftB")
        self._member_status_4918(left, "Quit")
        self._plant(batch, 0, member=None)
        for by in ("schedule", "invoice"):
            with self.subTest(by=by):
                frappe.db.savepoint("whose")
                if by == "invoice":
                    values = {"membership_dues_schedule_display": None, "member": left["member"].name}
                    frappe.db.set_value("Sales Invoice", left["invoice"].name, values)
                self._assert_only(batch, stays, left, "is terminated (Quit)")
                frappe.db.rollback(save_point="whose")

    def test_a_member_who_came_back(self):
        (left, stays), batch = self._draft_4918("BackA", "BackB")
        self._member_status_4918(left, "Quit")
        self._assert_only(batch, stays, left, "is terminated (Quit)")
        sepa_file_was_not_sent(batch.name, confirmed=1)
        self._member_status_4918(left, "Active")
        self.assertEqual(self._generate_4741(batch.name)[1], self._expected(left, stays))
        self.assertEqual(self._row_4741(batch.name, left).status, "Pending")

    def test_a_mandate_that_cannot_be_used(self):
        self._strict(1)
        cases = {
            "is Cancelled": {"status": "Cancelled"},
            "is Suspended": {"status": "Suspended"},
            "has no sign date": {"sign_date": None},
        }
        for number, (reason, values) in enumerate(cases.items()):
            for case, (stopped, good), batch in self._batches(f"Mandate{number}"):
                with self.subTest(case=case, values=values):
                    self._mandate(stopped, **values)
                    self._assert_only(batch, good, stopped, reason)
                    self._assert_booked_without(batch, stopped)

    def test_a_mandate_that_does_not_exist(self):
        (gone, good), batch = self._submitted("GoneA", "GoneB")
        for reference, reason in (("NO-SUCH-MANDATE", "does not exist"), (None, "has no SEPA mandate")):
            with self.subTest(reference=reference):
                frappe.db.savepoint("gone")
                self._plant(batch, 0, mandate_reference=reference)
                self._assert_only(batch, good, gone, reason)
                frappe.db.rollback(save_point="gone")

    def test_without_the_strict_check(self):
        """That setting is only about the sign date. A mandate that stopped is never used."""
        self._strict(0)
        (first, good), batch = self._submitted("LooseA", "LooseB")
        frappe.db.savepoint("loose")
        self._mandate(first, status="Cancelled")
        self._assert_only(batch, good, first, "is Cancelled")
        frappe.db.rollback(save_point="loose")
        self._mandate(first, sign_date=None)
        self.assertEqual(self._generate_4741(batch.name)[1], self._expected(first, good))

    def test_no_row_is_left(self):
        self._strict(1)
        for case, (left, stopped), batch in self._batches("None"):
            with self.subTest(case=case):
                self._member_status_4918(left, "Deceased")
                self._mandate(stopped, status="Cancelled")
                before = self._in_database_4918(batch)
                message = self._refused_any_4918(
                    frappe.get_doc(BATCH, batch.name).generate_sepa_xml, "No valid transactions"
                )
                for fact in (left["invoice"].name, "is terminated (Deceased)", stopped["invoice"].name, "is Cancelled"):
                    self.assertIn(fact, message)
                self.assertEqual(self._in_database_4918(batch), before)

    def test_a_file_that_the_bank_may_have(self):
        """Not touched: made again, it asks the same."""
        (left, stays), batch, asked = self._draft_and_file_4918("AtBankA", "AtBankB")
        self._submit_4918(batch)
        self._member_status_4918(left, "Quit")
        frappe.db.delete("SEPA Batch Upload Log", {"batch_name": batch.name})  # else: the same file again
        self.assertEqual(self._generate_4741(batch.name), asked)
        self.assertEqual(self._row_4741(batch.name, left).status, "Pending")
        self._strict(1)
        self._mandate(stays, sign_date=None)
        frappe.db.delete("SEPA Batch Upload Log", {"batch_name": batch.name})
        self._refused_any_4918(frappe.get_doc(BATCH, batch.name).generate_sepa_xml, "missing sign dates")


class TestAnotherSession(TwoSessionsBase4918):
    def test_a_row_that_another_session_changed(self):
        _chains, batch = self._draft_4918("OtherRow")
        doc = frappe.get_doc(BATCH, batch.name)
        self._meanwhile_4918(batch, {"amount": 10}, ROW, batch.invoices[0].name)
        with self.assertRaisesRegex(frappe.ValidationError, "Amount"):
            doc.generate_sepa_xml()

    def test_the_log_keeps_what_another_session_wrote(self):
        (left_out, _good), batch = self._draft_4918("OtherLogA", "OtherLogB")
        self._pay_4741(left_out["invoice"].name, 10)
        doc = frappe.get_doc(BATCH, batch.name)
        self._meanwhile_4918(batch, {"batch_log": "written by the other\n"})
        doc.generate_sepa_xml()
        log = frappe.db.get_value(BATCH, batch.name, "batch_log")
        self.assertIn("written by the other", log)
        self.assertIn(left_out["invoice"].name, log)
        self.assertFalse(doc.flags.for_update)

    def test_an_invoice_that_was_paid_in_part(self):
        (paid, good), batch = self._draft_4918("OtherPaid", "OtherGood")
        self._meanwhile_4918(batch, {"outstanding_amount": 15}, "Sales Invoice", paid["invoice"].name)
        asked = self._generate_4741(batch.name)[1]
        self.assertEqual(asked, {build_end_to_end_id(good["invoice"].name): "25.00"})

    def test_a_member_who_left_meanwhile(self):
        (left, stays), batch = self._draft_4918("OtherLeft", "OtherStays")
        self._meanwhile_4918(batch, {"status": "Quit"}, "Member", left["member"].name)
        asked = self._generate_4741(batch.name)[1]
        self.assertEqual(asked, {build_end_to_end_id(stays["invoice"].name): "25.00"})
