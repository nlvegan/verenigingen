# Copyright (c) 2025, Your Name and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from verenigingen.verenigingen_payments.utils import mandate_candidates, sepa_batch_file


class DirectDebitBatchInvoice(Document):
    def validate(self):  # child-validate-ok: runs only for a row written directly (REST on this doctype)
        """Refuse what the parent's validate would have refused, for a row written DIRECTLY.

        A row saved through its Direct Debit Batch never reaches this method (Frappe does not
        run a child's validate for a parent save), so the parent's checks cover that route.
        `POST /api/resource/Direct Debit Batch Invoice` is `new_doc(...).insert()` on the
        child itself: it skipped both the within-batch duplicate rule and the cross-batch rule
        and put one invoice in two open batches (#1222).

        Decision: refuse a direct INSERT and a direct change of `invoice` outright, rather than
        re-run the batch checks here. No production code inserts a child row directly (every
        writer appends to the batch and saves it), so there is no caller to keep working; and
        a second copy of the locking check on the child would be a second place to get the lock
        order wrong. A direct save that leaves `invoice` alone stays allowed: dd_batch_api's
        update_mandate path loads a row and saves it standalone. Moving a row to another batch
        is refused for the same reason. The mandate of a row that is saved on its own is checked
        here, because a row of an existing file is not checked again later (#4847).
        """
        if self.parent_doc is not None:
            return
        if self.is_new() or self.has_value_changed("invoice") or self.has_value_changed("parent"):
            frappe.throw(
                _(
                    "A batch row cannot be created or re-pointed on its own. Add the invoice "
                    "through the Direct Debit Batch {0}, so every batch check runs."
                ).format(self.parent or "")
            )
        sepa_batch_file.refuse_if_draft_has_file(self.parent)
        sepa_batch_file.refuse_a_changed_row_history(self.get_doc_before_save(), self)
        if mandate_candidates.row_needs_purpose_check(self.get_doc_before_save(), self):
            mandate_candidates.refuse_row_for_another_purpose(self.idx, self)

    def on_trash(self):
        """Only for a row that is deleted on its own. A save of the batch does not come here."""
        if not self.flags.force_delete:
            sepa_batch_file.refuse_if_batch_has_file(self.parent)
