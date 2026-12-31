import hashlib
import re
from decimal import Decimal
from difflib import SequenceMatcher

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from verenigingen.utils.db_advisory_lock import get_lock, release_lock
from verenigingen.utils.security.api_security_framework import OperationType, standard_api
from verenigingen.utils.security.authorization import (
    SEPAOperation,
    SEPAPermissionLevel,
    require_sepa_permission,
)
from verenigingen.utils.sql_like import escape_sql_like_wildcards
from verenigingen.utils.transaction_errors import (
    DATABASE_ERROR,
    NON_RESUMABLE_DB_ERRORS,
    insert_and_submit_atomically,
)
from verenigingen.verenigingen_payments.clients.settlements_client import SettlementsClient
from verenigingen.verenigingen_payments.core.resilience.job_timeout import (
    job_deadline,
    raise_if_past,
    reraise_if_run_must_stop,
)
from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config
from verenigingen.verenigingen_payments.utils import bank_transaction_reference_key, bank_transaction_status
from verenigingen.verenigingen_payments.utils.invoice_candidates import (
    log_ambiguous_refusal,
    unambiguous_invoice,
)
from verenigingen.verenigingen_payments.utils.mollie_idempotency_key import (
    is_mollie_style_reference,
    refuse_staff_cancelled_forward_payment,
)
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    COLLECTABLE_INVOICE_STATUSES,
    PAIN002_STATUS_MEANINGS,
    batch_submitted_sql_condition,
)
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import invoice_name_from_end_to_end_id
from verenigingen.verenigingen_payments.utils.sepa_file_rows import (
    DOUBTFUL,
    NOT_CHECKED,
    NOT_IN_FILE,
    check_rows_against_file,
    not_checked_message,
    why_not_booked,
)
from verenigingen.verenigingen_payments.utils.shared.money import safe_decimal

#: Confidence for a Mollie settlement the bank description does NOT name (#547).
#:
#: Deliberately below ``PaymentReconciliationManager.match_threshold`` (0.85), which
#: is what ``match_transaction`` compares against before calling
#: ``create_reconciliation``. Raising this above the threshold reinstates #547.
#:
#: What this buys: the transaction is left ``Pending`` and unallocated, so it
#: stays in the operator's bank-reconciliation queue instead of being booked against
#: a guess, and (#560) ``match_transaction`` records the refused candidate and its
#: ``match_reason`` as a Comment on the Bank Transaction.
SETTLEMENT_UNCONFIRMED_CONFIDENCE = 0.60

#: Minimum length for a settlement `reference` to be trusted as an identifier.
#:
#: The reference is an external string and it IS the security property here: a
#: one- or two-character value would be contained in almost any description, making
#: the gate vacuous exactly when the upstream data is degenerate. Mollie's documented
#: shape is `<merchantId>.<yyMM>.<seq>` (16 chars on this account). A length floor
#: rather than a shape regex on purpose -- a strict pattern that Mollie later widens
#: would close the gate outright, which is the failure mode `is_company_account: 1`
#: had in #544.
MIN_SETTLEMENT_REFERENCE_LENGTH = 8


def _squash_whitespace(value):
    """Drop ALL whitespace, so a reference broken across a wrap still compares.

    Measured on veg11: the bank breaks the remittance text at a fixed column, and
    in one real settlement payout the break landed INSIDE the reference --

        ... 509081651a68d4db7864.22175631 REF T13606591.231 0.01 Mollie betalingen

    which is `13606591.2310.01` with a space in it. Plain containment returns False
    there and the payout silently stops auto-reconciling. The same wrap lands in
    "Mo llie betalingen" in other months, so the column is fixed and the token it
    splits depends on the length of the variable-length payment id before it: it
    can hit the reference again.
    """
    return re.sub(r"\s+", "", value or "")


def _log_error_with_traceback(title, reason):
    """Write an Error Log row that keeps BOTH the reason and the stack frame.

    ``frappe.utils.error.log_error`` takes ``title`` FIRST and, as soon as a second
    argument is supplied, uses it AS the traceback -- ``frappe.get_traceback()`` is
    never called. So ``log_error(f"... {e}", "Some Title")`` stores the literal title
    string where the stack trace belongs, and silently swaps the two arguments the
    moment the exception text happens to contain a newline. Passing a constant,
    guaranteed single-line title plus an explicit traceback in the message is
    deterministic and preserves the frame that says WHERE the failure came from.
    """
    frappe.log_error(title=title, message=f"{reason}\n\n{frappe.get_traceback(with_context=True)}")


def allocate_submitted_payment_entries(bank_trans, payment_entries):
    """Link each SUBMITTED Payment Entry into ``bank_trans.payment_entries`` (#521).

    Additive: ``custom_bank_transaction`` on the Payment Entry stays as it was. The row
    carries the bank-side amount the entry actually received (``received_amount``), not
    the deposit, so a batch's rows add up to the deposit only when it was fully covered.
    A draft entry (submit permission missing) is on no ledger and is skipped. ERPNext
    removes the row itself when the entry is cancelled.
    """
    for payment_entry in payment_entries:
        if payment_entry is None or payment_entry.docstatus != 1:
            continue
        ensure_deposit_allocated(
            bank_trans,
            payment_entry.name,
            flt(payment_entry.received_amount),
            payment_document="Payment Entry",
        )


def ensure_deposit_allocated(bank_trans, journal_entry_name, amount, payment_document="Journal Entry"):
    """Allocate the deposit to its payout leg, idempotently.

    Without an allocation the deposit is marked Reconciled with
    ``allocated_amount = 0``, which is what ERPNext's own bank reconciliation view --
    and ``reconcile_bank_transactions``' own fetch filter,
    ``allocated_amount in (0, None)`` -- read as UNRECONCILED.

    The row is appended to the caller's in-memory document and persisted by the caller's
    ``bank_trans.save()``; ERPNext recomputes ``allocated_amount`` from this child table in
    ``before_validate``, so nothing sets that field directly. Callers that never save
    (the direct-call tests) get the row in memory and drop it, which is why this is
    idempotent rather than assuming it runs once.
    """
    already = [
        row
        for row in (bank_trans.payment_entries or [])
        if row.payment_document == payment_document and row.payment_entry == journal_entry_name
    ]
    if already:
        return

    bank_trans.append(
        "payment_entries",
        {
            "payment_document": payment_document,
            "payment_entry": journal_entry_name,
            "allocated_amount": amount,
        },
    )


class PaymentReconciliationManager:
    """
    Manages automatic reconciliation of all payment types (SEPA, Mollie) with bank transactions.

    Handles two distinct reconciliation workflows:

    1. SEPA Direct Debit: Matches bank transactions to SEPA batches and invoices
       - Used for member dues and recurring payments via SEPA

    2. Mollie Settlement Reconciliation: Matches bulk settlement payouts to individual payments
       - NOTE: This is NOT about matching individual Mollie transactions to invoices
       - Mollie batches multiple payments and sends periodic settlement payouts
       - This code reconciles those bulk settlement deposits in the bank account
       - It breaks down each settlement into individual payment entries linked to invoices
       - Individual Mollie payments are already processed via webhooks (see payment_webhook.py)
    """

    # How many times a settlement that failed BEFORE posting any accounting may be
    # left in the "Pending" retry pool. Retrying a transient Mollie outage is right,
    # but `reconcile_bank_transactions` runs daily with no date bound, so without a
    # cap a permanently broken settlement re-runs -- and re-comments -- forever.
    MAX_SETTLEMENT_RETRIES = 3

    # Marker text every retryable-failure comment carries, so the attempts can be
    # counted on the next run. Comments are the only per-transaction attempt record;
    # Bank Transaction has no retry-count field.
    RETRY_COMMENT_MARKER = "Reconciliation failed (will retry)"
    # Follows the settlement id in the comment of a partly allocated deposit (#4776).
    PARTLY_ALLOCATED_MARKER = "only partly allocated"

    # Prefix of the Comment `_record_near_miss` writes for a sub-threshold best match (#560).
    NEAR_MISS_COMMENT_MARKER = "Near-miss reconciliation candidate"
    # #2520: the Comment left when a description names a draft/cancelled invoice.
    NON_SUBMITTED_INVOICE_COMMENT_MARKER = "names a Sales Invoice that is not submitted"
    # What a payer types before the invoice number: English plus the Dutch wordings (#4004).
    # Matched against the UPPERCASED description; FACTUURNUMMER must precede FACTUUR, and the
    # separator is a colon or whitespace so "INVOICES" does not read as a reference. The tokens
    # AFTER the keyword are candidates (see `_named_invoice`): "Contributie januari 2026 <name>"
    # has words between the keyword and the name.
    DESCRIPTION_INVOICE_KEYWORD = r"(?:INVOICE|FACTUURNUMMER|FACTUUR|CONTRIBUTIE)(?:\s*:\s*|\s+)"
    DESCRIPTION_INVOICE_MAX_CANDIDATES = 8
    # #4004: the Comment left when the matched batch still has rows the bank has not collected.
    BATCH_PENDING_HOLD_COMMENT_MARKER = "batch rows are not collected yet"
    # #4004: the Comment left when a description names several submitted invoices and the amount
    # does not pick one.
    AMBIGUOUS_INVOICE_COMMENT_MARKER = "names several Sales Invoices"
    # #2086: the Comment left when a description names a partly paid invoice (held for staff).
    PARTLY_PAID_HOLD_COMMENT_MARKER = "names a partly paid Sales Invoice"

    # Every DocType a Mollie settlement books. The settlement is refused unless the
    # acting user can SUBMIT all of them -- see `_require_submit_permission`.
    SETTLEMENT_SUBMIT_DOCTYPES = ("Payment Entry", "Journal Entry")

    # `custom_mollie_settlement_id` + `voucher_type` are a COUPLED key: both settlement
    # Journal Entries carry the same settlement id and are told apart only by voucher
    # type. Named here because Journal Entry's `voucher_type` DEFAULTS to "Journal Entry"
    # (measured: `frappe.new_doc("Journal Entry").voucher_type == "Journal Entry"`), so a
    # future settlement voucher that simply omits it becomes indistinguishable from the
    # fee entry -- and therefore becomes the settlement-level idempotency key, silently
    # short-circuiting every later run. Read by the two writers and the two guards.
    SETTLEMENT_FEE_VOUCHER_TYPE = "Journal Entry"
    SETTLEMENT_PAYOUT_VOUCHER_TYPE = "Bank Entry"

    def __init__(self, commit_each_deposit=False):
        """``commit_each_deposit`` is for the job, which owns the database transaction: every deposit
        is then booked in a transaction of its own, under locks (see ``_book_match``, #4816). A caller
        inside a transaction of its own gets no commit, and no protection against a second run."""
        self.commit_each_deposit = commit_each_deposit
        self._deadline = job_deadline()
        self.settings = frappe.get_single("Verenigingen Settings")
        self.config = get_mollie_config()  # Use cached configuration service
        self.match_threshold = 0.85  # 85% similarity required for auto-match
        self._validate_bank_transaction_fields()
        self._validate_mollie_accounts()
        self._processed_mollie_payments = set()  # Track processed payment IDs
        # (window) -> settlements, for the length of this run. See _settlements_in_window.
        self._settlement_window_cache = {}
        # Settlements whose latest attempt stopped at the payment list, so before booking (#4776).
        self._unread_payment_lists = set()
        # settlement id -> Mollie payment ids it was processed with (#4552 staff notice).
        self._settlement_payment_ids = {}

    def _validate_mollie_accounts(self):
        """
        Validate that Mollie accounts are properly configured.

        Uses centralized validation from MollieConfigurationService to ensure
        all GL accounts exist, have correct types, and are properly configured.
        """
        # Use centralized validation from configuration service
        validation_result = self.config.validate_all_mollie_accounts(raise_on_error=False)

        if not validation_result["valid"]:
            # Log detailed validation errors
            for error in validation_result["errors"]:
                _log_error_with_traceback(
                    "Mollie Account Configuration", f"Mollie GL Account validation failed: {error}"
                )

            # Log overall failure
            _log_error_with_traceback(
                "Mollie Account Configuration",
                f"Mollie accounts not properly configured. Errors: {', '.join(validation_result['errors'])}",
            )

        # Log warnings (e.g., optional fees account not configured)
        for warning in validation_result.get("warnings", []):
            frappe.logger().info(f"Mollie configuration warning: {warning}")

    def _validate_bank_transaction_fields(self):
        """Validate that required Bank Transaction fields exist"""
        try:
            meta = frappe.get_meta("Bank Transaction")
            existing_fields = {f.fieldname: f.fieldtype for f in meta.fields}

            required_fields = {
                "deposit": "Currency",
                "withdrawal": "Currency",
                "reference_number": "Data",
                "description": "Text Editor",
                "date": "Date",
                "bank_account": "Link",
                "status": "Select",
            }

            missing_fields = []
            for field_name, expected_type in required_fields.items():
                if field_name not in existing_fields:
                    missing_fields.append(field_name)

            if missing_fields:
                _log_error_with_traceback(
                    "SEPA Reconciliation Field Validation",
                    f"Missing Bank Transaction fields: {missing_fields}",
                )
                frappe.throw(
                    _(
                        "Required Bank Transaction fields not found: {0}. Please check ERPNext version compatibility."
                    ).format(", ".join(missing_fields))
                )

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_run_must_stop(e)
            frappe.log_error(f"Error validating Bank Transaction fields: {str(e)}")
            frappe.throw(_("Unable to validate Bank Transaction fields. Please check system configuration."))

    @frappe.whitelist()
    @standard_api(operation_type=OperationType.FINANCIAL)
    @require_sepa_permission(SEPAPermissionLevel.READ, SEPAOperation.BATCH_VALIDATE)
    def reconcile_bank_transactions(self, bank_account=None, from_date=None, to_date=None):
        """Reconcile imported bank transactions with SEPA batches"""

        # Drafts and submitted rows (what the importers produce, #4003) with nothing allocated
        # and no terminal outcome from an earlier run. Keyed on the app-owned marker, not on
        # status, which ERPNext owns (#2082).
        filters = bank_transaction_status.pool_filters()

        if bank_account:
            filters["bank_account"] = bank_account

        # A single "date" filter key can't hold both bounds — assigning both would
        # silently drop the from_date lower bound (same defect previously fixed in
        # get_reconciliation_summary). Use "between" when both are supplied.
        if from_date and to_date:
            filters["date"] = ["between", [from_date, to_date]]
        elif from_date:
            filters["date"] = [">=", from_date]
        elif to_date:
            filters["date"] = ["<=", to_date]

        transactions = frappe.get_all(
            "Bank Transaction",
            filters=filters,
            or_filters=bank_transaction_status.pool_or_filters(),
            fields=[
                "name",
                "date",
                "deposit",  # Standard ERPNext field for credit amounts
                "withdrawal",  # Standard ERPNext field for debit amounts
                "description",
                "bank_account",
                "reference_number",
            ],
        )

        matched_count = 0
        for transaction in transactions:
            if self.match_transaction(transaction):
                matched_count += 1
            self._finish_deposit()

        return {
            "total_transactions": len(transactions),
            "matched": matched_count,
            "unmatched": len(transactions) - matched_count,
        }

    def match_transaction(self, transaction):
        """Try to match a bank transaction with SEPA payments"""

        # #2520: a description naming a draft/cancelled invoice contradicts any other
        # candidate, so no strategy may book this line (see _refuse_non_submitted_invoice).
        if self._refuse_non_submitted_invoice(transaction):
            return False

        # #2086: a description naming an invoice that already has a payment is held for staff.
        if self._hold_partly_paid_invoice(transaction):
            return False

        # Try different matching strategies
        matches = []

        # Strategy 1: Match by SEPA batch reference
        if transaction.get("reference_number"):
            batch_match = self.match_by_batch_reference(transaction)
            if batch_match:
                matches.append(batch_match)

        # Strategy 2: Match by amount and reference
        amount_match = self.match_by_amount_and_reference(transaction)
        if amount_match:
            matches.append(amount_match)

        # Strategy 2.5: Match Mollie settlements
        mollie_match = self.match_mollie_settlement(transaction)
        if mollie_match:
            matches.append(mollie_match)

        # Strategy 3: Match by description patterns
        desc_match = self.match_by_description(transaction)
        if desc_match:
            matches.append(desc_match)

        # Select best match
        if matches:
            best_match = max(matches, key=lambda x: x["confidence"])
            if best_match["confidence"] >= self.match_threshold:
                return self._book_match(transaction, best_match)
            self._record_near_miss(transaction, best_match)

        return False

    def _finish_deposit(self):
        """Commit what this deposit wrote, unless the job's time limit has passed.

        The check is for a timeout that code below this class caught and dropped (an e-mail helper, a
        framework callback): it is raised only once, so without the check the run would go on (#4816).
        """
        raise_if_past(self._deadline)
        if self.commit_each_deposit:
            frappe.db.commit()

    def _book_match(self, transaction, match):
        """``create_reconciliation``, by one run at a time (#4816).

        The guards against booking twice read what is on the ledger, so a second run must not decide
        before the first has committed. The locks are on the deposit and on what it is matched to (two
        deposits can name one settlement), and are held from before the decision until after the
        commit. The lock around the whole job does not do that: it is released before the scheduler
        commits.

        A lock that is taken means another run is busy with the same money. This run then leaves the
        deposit as it is, without counting a try: it is still in the pool for the next run. Not waiting
        also means these locks cannot deadlock with the row locks taken while booking.
        """
        if not self.commit_each_deposit:
            return self.create_reconciliation(transaction, match)

        held = []
        try:
            for lock_name in self._booking_lock_names(transaction, match):
                if not get_lock(lock_name, timeout=0):
                    frappe.logger().info(
                        f"Bank Transaction {transaction['name']} left for the next run: another run is "
                        f"booking it or {match['type']} {match.get('reference')}"
                    )
                    return False
                held.append(lock_name)

            # A plain read answers from the snapshot this transaction already has, which can be older
            # than the other run's commit. Ending the transaction makes every read below a new one.
            self._finish_deposit()
            if not frappe.db.exists(
                "Bank Transaction", {"name": transaction["name"], **bank_transaction_status.pool_filters()}
            ):
                return False
            booked = self.create_reconciliation(transaction, match)
            self._finish_deposit()
            return booked
        except Exception:
            # Before the locks go: the next run must not find rows that are about to disappear.
            frappe.db.rollback()
            raise
        finally:
            for lock_name in reversed(held):
                release_lock(lock_name)

    @staticmethod
    def _booking_lock_names(transaction, match):
        booked = [("Bank Transaction", transaction["name"])]
        if match.get("reference"):
            booked.append((match["type"], match["reference"]))
        return [f"btr_book:{kind}:{name}" for kind, name in booked]

    def _named_invoices(self, description):
        """[(name, docstatus)] of the DISTINCT Sales Invoices the description names after an
        invoice keyword, in order of appearance.

        Every token after the keyword is tried, not just the first: a word such as "INVOICE"
        or "2026" there must not hide the real name (#4004 review).
        """
        text = (description or "").upper()
        keyword = re.search(self.DESCRIPTION_INVOICE_KEYWORD, text)
        if not keyword:
            return []
        tokens = re.findall(r"[A-Z0-9-]+", text[keyword.end() :])
        named = {}
        for token in tokens[: self.DESCRIPTION_INVOICE_MAX_CANDIDATES]:
            found = frappe.db.get_value("Sales Invoice", token, "docstatus")
            if found is not None:
                named.setdefault(token, found)
        return list(named.items())

    def _named_invoice(self, transaction):
        """The ONE submitted Sales Invoice the description names, else None.

        Two or more distinct submitted invoices named ("factuur <old> betaald voor <new>")
        are a CHOICE, not a match: resolved by the shared `unambiguous_invoice` rule (#544,
        #559: exactly one whose outstanding equals the deposit), otherwise refused so the line
        stays Pending for staff, with a Comment.
        """
        names = [n for n, docstatus in self._named_invoices(transaction.get("description")) if docstatus == 1]
        if len(names) < 2:
            return names[0] if names else None
        choice = unambiguous_invoice(
            filters={"name": ["in", names], "docstatus": 1},
            amount=transaction.get("deposit"),
            fields=["name", "outstanding_amount"],
        )
        if choice.invoice:
            return choice.invoice["name"]
        if transaction.get("name"):
            self._comment_hold_once(
                transaction["name"],
                f"Not auto-reconciled: the description {self.AMBIGUOUS_INVOICE_COMMENT_MARKER}: "
                f"{', '.join(names)}. Reconcile this transaction manually.",
            )
        return None

    def _refuse_non_submitted_invoice(self, transaction):
        """True (after leaving a Comment) when the description names an existing Sales
        Invoice that is a draft or cancelled, so the line is NOT auto-reconciled (#2520).

        Not only "do not suggest that invoice": `match_transaction` takes the highest
        confidence, so dropping the 0.9 description match alone lets the 0.95
        amount+reference strategy book a DIFFERENT same-amount invoice (measured: it
        did, with the cancelled invoice named in the description). The payer cited an
        invoice that cannot be paid; which live invoice they meant is a choice for
        staff. The line stays Pending (retryable), unlike a failed Payment Entry build,
        which marked it terminally 'Reconciliation Failed'.
        """
        # ANY named invoice that is not submitted refuses the line, not only the first one.
        refused = [(n, d) for n, d in self._named_invoices(transaction.get("description")) if d != 1]
        if not refused:
            return False
        invoice, docstatus = refused[0]
        self._comment_non_submitted_invoice(transaction, invoice, docstatus)
        return True

    def _hold_partly_paid_invoice(self, transaction):
        """True (after leaving a Comment) when the description names a submitted Sales Invoice
        that already has a PARTIAL payment (0 < outstanding < grand total), so the line is NOT
        auto-reconciled (#2086, maintainer ruling 2026-12-02: hold for review).

        From the data alone, a deposit against a partly paid invoice is indistinguishable
        from money already booked elsewhere and never linked to this line (the #2083
        mirror), so the pool must not guess. Like #2520 the whole line is held rather than
        just the 0.9 description match, and it stays Pending (retryable). A fully unpaid
        invoice still auto-books. Mollie payment lines are exempt (see `_is_flagged_mollie_line`). Compared at the field's own precision, and against
        grand_total (not paid_amount, which a credit note or write-off would not move).
        """
        invoice = self._named_invoice(transaction)
        if not invoice:
            return False
        row = frappe.db.get_value(
            "Sales Invoice",
            {"name": invoice, "docstatus": 1},
            ["grand_total", "outstanding_amount"],
            as_dict=True,
        )
        if not row:
            return False
        if self._is_flagged_mollie_line(transaction):
            return False
        precision = frappe.get_precision("Sales Invoice", "outstanding_amount") or 2
        outstanding = flt(row.outstanding_amount, precision)
        # A fully paid invoice (outstanding 0) is left to the existing `deposit > outstanding`
        # refusal in create_payment_entry_from_transaction, which marks the line terminally.
        if outstanding <= 0 or outstanding >= flt(row.grand_total, precision):
            return False
        self._comment_partly_paid_invoice(transaction, invoice, row)
        return True

    def _is_flagged_mollie_line(self, transaction):
        """The ruling (#2086) covers NON-Mollie deposits only. A Mollie payment draft is
        exempt because its distinct payment id gives a distinct idempotency key, so a second
        instalment books and a mirror is refused by the key. Uses `_is_mollie_payment_line`
        (writer's system-issued flag AND Mollie id shape), never a bare `tr_` prefix: a payer
        can type one (#1349)."""
        name = transaction.get("name")
        if not name:
            return False
        row = frappe.db.get_value(
            "Bank Transaction",
            name,
            ["reference_number", bank_transaction_reference_key.SYSTEM_ISSUED_FIELDNAME],
            as_dict=True,
        )
        return bool(row) and self._is_mollie_payment_line(row)

    def _comment_partly_paid_invoice(self, transaction, invoice, row):
        """Comment once per distinct content: the daily pool revisits every Pending line."""
        name = transaction.get("name")
        if not name:
            return
        content = (
            f"Not auto-reconciled: the description {self.PARTLY_PAID_HOLD_COMMENT_MARKER}: "
            f"{invoice} (outstanding {row.outstanding_amount} of {row.grand_total}). It may be a "
            f"second instalment or money already booked elsewhere; reconcile this transaction manually."
        )
        self._comment_hold_once(name, content)

    def _hold_batch_with_pending_rows(self, transaction, batch_name):
        """True (after leaving a Comment) when the matched batch still has rows nobody has
        collected, so the line is held for staff (#4004, maintainer ruling 2026-12-09).

        A normal Submitted batch has Pending rows until staff process it, and
        `create_payment_entries_from_batch` books only collected rows, so booking now would
        end in a terminal 'Reconciliation Failed' with no Payment Entry. Like #2520/#2086
        the line stays Pending (retryable); the next run books it once the rows are
        Successful/Processed. A rolled-back batch is refused first, as before.
        """
        from verenigingen.verenigingen_payments.services.batch_processing_service import (
            batch_processing_service,
        )

        batch_processing_service.refuse_if_rolled_back(batch_name, _("reconciled"))
        rows = frappe.get_all(
            "Direct Debit Batch Invoice",
            filters={"parent": batch_name, "parenttype": "Direct Debit Batch"},
            fields=["status"],
        )
        pending = [r for r in rows if (r.status or "Pending") == "Pending"]
        if not pending:
            return False
        name = transaction.get("name")
        if name:
            content = (
                f"Not auto-reconciled: the matched batch {batch_name}: {self.BATCH_PENDING_HOLD_COMMENT_MARKER} "
                f"({len(pending)} of {len(rows)} Pending). It is booked on a later run once staff "
                f"have processed the batch."
            )
            self._comment_hold_once(name, content)
        return True

    def _comment_hold_once(self, name, content):
        """Comment once per distinct content: the daily pool revisits every Pending line."""
        try:
            if self._near_miss_already_recorded(name, content):
                return
            bank_trans = frappe.get_doc("Bank Transaction", name)
        except Exception as e:
            reraise_if_run_must_stop(e)
            _log_error_with_traceback(
                "Bank Transaction Comment",
                f"Could not read comment history for {name}: {str(e)}. Content was: {content}",
            )
            return
        self._add_comment_without_failing(bank_trans, content)

    def _comment_non_submitted_invoice(self, transaction, invoice, docstatus):
        """Comment once per distinct content: the daily pool revisits every Pending line."""
        name = transaction.get("name")
        if not name:
            return
        state = "cancelled" if docstatus == 2 else "a draft"
        content = (
            f"Not auto-reconciled: the description {self.NON_SUBMITTED_INVOICE_COMMENT_MARKER}: "
            f"{invoice} is {state}. Reconcile this transaction manually."
        )
        self._comment_hold_once(name, content)

    def _record_near_miss(self, transaction, best_match):
        """Leave a Comment saying which candidate nearly matched and why it was refused.

        #560: the best sub-threshold candidate's ``match_reason`` used to be dropped, so
        staff looking at a Pending transaction could not tell what the matcher knew. A
        Comment (no schema, visible on the form) rather than an Error Log row: near-misses
        are a normal outcome. ``reconcile_bank_transactions`` runs daily over every
        still-Pending draft, so an identical Comment is written once, not once per run.
        """
        name = transaction.get("name")
        if not name:
            return
        content = (
            f"{self.NEAR_MISS_COMMENT_MARKER}: {best_match.get('type')} "
            f"{best_match.get('reference') or '(several)'}, confidence "
            f"{best_match['confidence']:.2f} is below the auto-match threshold "
            f"{self.match_threshold:.2f}. Reason: {best_match.get('match_reason')}"
        )
        try:
            if self._near_miss_already_recorded(name, content):
                return
            bank_trans = frappe.get_doc("Bank Transaction", name)
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_run_must_stop(e)
            _log_error_with_traceback(
                "Bank Transaction Comment",
                f"Could not read near-miss history for {name}: {str(e)}. Content was: {content}",
            )
            return
        self._add_comment_without_failing(bank_trans, content)

    def _near_miss_already_recorded(self, bank_transaction_name, content):
        """True when ANY earlier near-miss Comment on this transaction has this content.

        Any, not just the newest: a candidate that alternates A, B, A would otherwise be
        rewritten every run. Compared in the form Comment.validate stores (it sanitises
        content, so '&' is stored as '&amp;').
        """
        stored_form = frappe.utils.sanitize_html(
            content, always_sanitize=True, disallowed_tags=["form", "input", "button"]
        )
        return bool(
            frappe.db.exists(
                "Comment",
                {
                    "reference_doctype": "Bank Transaction",
                    "reference_name": bank_transaction_name,
                    "comment_type": "Comment",
                    "content": stored_form,
                },
            )
        )

    def _batch_by_emitted_message_id(self, description):
        """The generated batch whose stored pain.008 MsgId the description quotes, else None."""
        from verenigingen.verenigingen_payments.services.sepa_xml_generation_service import (
            MESSAGE_ID_PREFIX,
        )

        for token in re.findall(rf"{re.escape(MESSAGE_ID_PREFIX)}[A-Za-z0-9-]+", description, re.IGNORECASE):
            batch = frappe.db.exists(
                "Direct Debit Batch", {"sepa_message_id": token, "sepa_file_generated": 1}
            )
            if batch:
                return batch
        return None

    def _batch_by_name_fragment(self, description):
        """The generated batch whose name contains the BATCH-<fragment> the description quotes."""
        from verenigingen.verenigingen_payments.services.sepa_xml_generation_service import (
            MESSAGE_ID_SUFFIX_LENGTH,
        )

        match = re.search(r"BATCH-([A-Z0-9-]+)", description, re.IGNORECASE)
        if not match:
            return None
        # An emitted MsgId carries a -<rand8> tail the batch name does not have, and a bank
        # may cut the text mid-id: drop the tail and any dangling hyphen (#4004).
        batch_ref = re.sub(rf"-[A-Za-z0-9]{{{MESSAGE_ID_SUFFIX_LENGTH}}}$", "", match.group(1).rstrip("-"))
        batch_ref = batch_ref.rstrip("-")
        if not batch_ref:
            return None
        # Find matching batch. #1253: same gap #1246 fixed on the sibling
        # find_original_sepa_batch_for_return() -- a batch whose SEPA file
        # generation was deferred (Staff-submit path, PR #1231) can still be
        # docstatus=1/status="Draft"/sepa_file_generated=0, i.e. no file was
        # ever produced for it to have reached a bank. Unlike that sibling
        # (which only builds a display list), a match here feeds
        # create_reconciliation() -> create_payment_entries_from_batch(), a
        # live Payment Entry writer, at the highest confidence (1.0) of any
        # strategy in match_transaction. sepa_file_generated is a proxy, not
        # proof of transmission (see #1246's comment on the sibling filter),
        # but a batch with no generated file cannot have reached a bank, so
        # it must not be treated as an exact reference match.
        return frappe.db.exists(
            "Direct Debit Batch",
            {"name": ["like", f"%{batch_ref}%"], "sepa_file_generated": 1},
        )

    def match_by_batch_reference(self, transaction):
        """Match transaction by SEPA batch reference"""

        description = transaction.get("description") or ""

        # The MsgId the generator emits is BATCH-<batch name>-<rand8>; the batch stores it, so
        # an exact lookup on that is the real key (#4004). The name-fragment fallback below
        # reads a description that quotes only the batch name.
        batch = self._batch_by_emitted_message_id(description)
        if not batch:
            batch = self._batch_by_name_fragment(description)

        if batch:
            batch_doc = frappe.get_doc("Direct Debit Batch", batch)

            # Verify amount matches
            if flt(transaction["deposit"]) == flt(batch_doc.total_amount):
                return {
                    "type": "batch",
                    "reference": batch,
                    "confidence": 1.0,
                    "match_reason": "Exact batch reference match",
                }

        return None

    def match_by_amount_and_reference(self, transaction):
        """Match transaction by amount and reference number"""

        amount = self._safe_decimal(transaction.get("deposit", 0))
        # frappe.get_all returns the key present with value None for NULL columns,
        # so the "" default never applies -- guard with `or ""` before .strip().
        reference = (transaction.get("reference_number") or "").strip()

        if not amount or not reference:
            return None

        # Find invoices with matching amount and reference using safe SQL.
        #
        # #1258: same #1242/#1253 gap match_by_batch_reference already carries
        # (see its comment) -- a batch at docstatus=1/Submitted can still have
        # sepa_file_generated=0 (PR #1231's Staff-submit path defers file
        # generation), meaning it cannot have reached a bank yet. This match
        # feeds create_reconciliation() -> a live Payment Entry writer, at
        # confidence 0.95, so the same filter applies here.
        try:
            matching_invoices = frappe.db.sql(
                f"""
                SELECT
                    ddi.parent as batch,
                    ddi.invoice,
                    ddi.amount,
                    ddi.member_name,
                    si.customer
                FROM `tabDirect Debit Batch Invoice` ddi
                JOIN `tabDirect Debit Batch` ddb ON ddi.parent = ddb.name
                LEFT JOIN `tabSales Invoice` si ON si.name = ddi.invoice
                WHERE
                    ddi.amount = %(amount)s
                    AND (ddi.invoice = %(reference)s OR ddb.name LIKE %(batch_ref)s)
                    AND {batch_submitted_sql_condition("ddb")}
                    AND ddb.sepa_file_generated = 1
                    AND ddb.batch_date BETWEEN DATE_SUB(%(date)s, INTERVAL 7 DAY) AND DATE_ADD(%(date)s, INTERVAL 7 DAY)
                ORDER BY ddb.batch_date DESC
                LIMIT 10
            """,
                {
                    "amount": amount,
                    "reference": reference,
                    # #1258: reference is bank-supplied (transaction["reference_number"]),
                    # unlike match_by_batch_reference's batch_ref (bounded by a
                    # [A-Z0-9-]+ regex). Escape LIKE metacharacters before wrapping in
                    # '%...%' so a stray '%'/'_' in the reference cannot widen the match
                    # to a batch this value was never a literal substring of (#1153 class).
                    "batch_ref": f"%{escape_sql_like_wildcards(reference)}%",
                    "date": transaction["date"],
                },
                as_dict=True,
            )
        except DATABASE_ERROR as e:
            frappe.log_error(f"Database error in amount/reference matching: {str(e)}")
            return None

        if matching_invoices:
            # If single match, high confidence
            if len(matching_invoices) == 1:
                return {
                    "type": "invoice",
                    "reference": matching_invoices[0]["invoice"],
                    "batch": matching_invoices[0]["batch"],
                    "confidence": 0.95,
                    "match_reason": f'Amount and reference match for {matching_invoices[0]["member_name"]}',
                }
            else:
                # Multiple matches, need more context
                return {
                    "type": "multiple",
                    "matches": matching_invoices,
                    "confidence": 0.7,
                    "match_reason": f"Multiple invoices match amount {amount} and reference {reference}",
                }

        return None

    def match_by_description(self, transaction):
        """Match transaction by description patterns"""

        description = (transaction.get("description") or "").upper()

        # docstatus 1 only (#2520, class of #856/#209/#939): a draft or cancelled invoice is
        # not payable.
        invoice = self._named_invoice(transaction)
        if invoice:
            return {
                "type": "invoice",
                "reference": invoice,
                "confidence": 0.9,
                "match_reason": "Invoice number found in description",
            }

        # Common patterns in SEPA descriptions
        patterns = [
            (r"MEMBERSHIP\s+([A-Z0-9-]+)", "membership"),
            (r"MEMBER\s+ID\s*:?\s*([A-Z0-9-]+)", "member"),
            (r"MANDATE\s*:?\s*([A-Z0-9-]+)", "mandate"),
        ]

        for pattern, match_type in patterns:
            match = re.search(pattern, description)
            if match:
                reference = match.group(1)

                if match_type == "membership":
                    if frappe.db.exists("Membership", reference):
                        # Sales Invoice has no `membership` column; resolve the
                        # related invoice via the membership's member (Sales Invoice
                        # carries the `member` custom field).
                        membership_member = frappe.db.get_value("Membership", reference, "member")
                        invoice = self._unambiguous_member_invoice(
                            membership_member, transaction.get("deposit")
                        )
                        if invoice:
                            return {
                                "type": "invoice",
                                "reference": invoice,
                                "confidence": 0.85,
                                "match_reason": f"Membership {reference} found in description",
                            }

                elif match_type == "member":
                    # Find unpaid invoices for member
                    member_invoices = self.get_member_unpaid_invoices(reference, transaction["deposit"])
                    if member_invoices:
                        return {
                            "type": "member",
                            "reference": member_invoices[0],
                            "confidence": 0.8,
                            "match_reason": f"Member ID {reference} found in description",
                        }

        # Fuzzy matching on member names
        return self.fuzzy_match_member_name(description, transaction["deposit"])

    def _unambiguous_member_invoice(self, member, deposit):
        """The member's ONE unpaid invoice this deposit can be for, or None (#559).

        This branch used to resolve the invoice with a bare
        `frappe.db.get_value("Sales Invoice", {"member": ..., "status": ...})`,
        which returns a single row ordered `creation` DESC -- so a member with more
        than one unpaid invoice got whichever was created LAST, with no amount
        comparison anywhere. That match is returned at 0.85, `match_transaction`
        compares `>= self.match_threshold` (0.85), and `create_reconciliation` then
        allocates the deposit to it. An arbitrary member of the candidate set was
        being auto-posted against: the same "resolve to ONE" ambiguity as #544, and
        as the settlement amount-twin fixed in #558.

        The rule, in order:

        1. One candidate -> that one, whatever the amount. A deposit smaller than
           the outstanding is a legitimate partial payment, and
           `create_payment_entry_from_transaction` bounds only the opposite case --
           its own comment says so. Refusing here would remove that.
        2. Several candidates, exactly one whose outstanding equals the deposit ->
           that one. The discriminator was available all along and ignored.
        3. Anything else -- no candidates, or several with nothing to separate them
           -- is a CHOICE, not a match. Return None and let the branch fall through,
           as it already did when no invoice was found.

           That fall-through is newly REACHABLE for a case that previously always
           returned a match, so it is worth saying where it lands: the remaining
           `MEMBER ID` / `MANDATE` patterns cannot match a `MEMBERSHIP <id>` string,
           so control reaches `fuzzy_match_member_name`, which cannot fire here.
           Measured against 748 real member names on veg11, the best similarity to a
           `MEMBERSHIP <id>` description is 0.333 and NO name exceeds 0.6 -- the
           literal "MEMBERSHIP " prefix, guaranteed present because it is what the
           regex matched, caps the ratio against any personal name, and it needs
           0.9445 to clear the auto-match threshold. So the deposit ends as no match
           at all, leaving its Bank Transaction `Pending` and therefore still in the
           retry pool. Both of the outcomes this replaces were worse: allocate to an
           arbitrary invoice, or (on the `deposit > outstanding` arm) get marked
           permanently Unreconciled.

        `docstatus: 1` is now explicit, matching `get_member_unpaid_invoices` and
        `fuzzy_match_member_name`, both of which filter it while this one did not.
        That is not the no-op it sounds like: veg11 carries **35** Sales Invoices with
        status Unpaid/Overdue and `docstatus = 0`, **28** of them with a member.
        ERPNext cannot produce that state -- `SalesInvoice.set_status` assigns
        "Draft" whenever `docstatus != 1` -- so something writes `status` directly.
        Under the old query those 28 members got a 0.85 match on a DRAFT invoice, the
        Payment Entry build against it throws, and `create_reconciliation` then marks
        the transaction permanently Unreconciled (nothing moves a transaction back
        out of that state). Excluding them converts a guaranteed dead end into a
        retryable no-match.

        Compared at the field's own precision, as
        `create_payment_entry_from_transaction` does, so a deposit differing by a
        fraction of a cent that ERPNext itself rounds away is still recognised as
        the amount match.
        """
        if not member:
            return None

        # The rule itself lives in `invoice_candidates` because #567 found four more
        # places doing this, and keeping a second copy here is how a fix gets applied
        # to one instance and missed on its siblings -- the failure mode CLAUDE.md
        # names as its most productive rule. This method stays as the member-keyed
        # spelling of it, and its own tests hold the behaviour unchanged.
        choice = unambiguous_invoice(
            filters={
                "member": member,
                "status": ["in", COLLECTABLE_INVOICE_STATUSES],
                "docstatus": 1,
            },
            amount=deposit,
            fields=["name", "outstanding_amount"],
        )
        if choice.invoice:
            return choice.invoice["name"]
        if choice.is_ambiguous:
            # This was the one `unambiguous_invoice` caller that refused SILENTLY, while
            # the rule's own docstring says "refuse, and let the caller say so". A
            # refusal nobody can see is indistinguishable from "this member has no open
            # invoice", and the operator has to act on the difference.
            log_ambiguous_refusal(
                title="Bank Reconciliation Invoice Ambiguous",
                refused=choice,
                detail=(
                    f"A deposit of {deposit} for member {member} matches "
                    f"{choice.candidates} open invoices and none of them by amount; "
                    f"refusing to choose one. Reconcile this transaction manually."
                ),
            )
        return None

    def match_mollie_settlement(self, transaction):
        """
        Match bank transaction with Mollie bulk settlement payouts.

        IMPORTANT: This handles settlement reconciliation, not individual payment matching.

        Context:
        - Mollie processes individual payments throughout the day (via webhooks)
        - Periodically (e.g., daily), Mollie batches these and sends a single settlement payout
        - This method matches that bulk settlement deposit in your bank account
        - It then reconciles which individual payments were included in the settlement

        This is NOT the same as matching a Mollie payment to an invoice - that happens
        in real-time via webhook (see integrations/mollie/api/payment_webhook.py).
        """

        # Only check transactions on the configured Mollie bank account.
        #
        # The configured value is a GL **Account** name; `transaction["bank_account"]` is
        # what `reconcile_bank_transactions` selected from `Bank Transaction.bank_account`,
        # a Link to **Bank Account**. Those are different namespaces -- `Bank Account`
        # autonames `account_name + " - " + bank` and `Account` autonames
        # `account_name + " - " + abbr` -- so comparing them directly could only be equal
        # by naming coincidence, and this gate rejected EVERY transaction (#523). Measured
        # on veg11: 409 Bank Accounts, none with `name == account`, and zero settlement
        # vouchers across 7,664 Bank Transactions.
        #
        # Resolved GL -> Bank Account, the same direction
        # `bank_transaction_creator.get_mollie_bank_account_config` and
        # `settlement_bank_transaction_processor._validate_configuration` already use.
        try:
            mollie_bank_account = self.config.get_bank_account_gl()
        except frappe.ValidationError:
            return None

        # Membership of the set, not a resolved docname (#544). Resolving one row is
        # ambiguous: ERPNext enforces one Bank Account per GL account in
        # `validate_account()`, reachable only from `validate_is_company_account()` and so
        # gated on `if self.is_company_account:`, and `account` carries no `unique` flag and
        # no index. Measured -- inserting flag=1 then flag=0 against one GL account both
        # succeed, while a second flag=1 is rejected (the control) -- and `Bank Account`
        # sorts `creation DESC`, so `get_value` returns whichever was created LAST. Six
        # places in this app create Bank Accounts, some for parties; any one of them writing
        # this GL account would silently reinstate #523.
        #
        # Filtering on `is_company_account: 1` is NOT the fix -- on test_site_4 the only Bank
        # Account on the company's default GL account has that flag clear, so the filtered
        # lookup returns None and closes the gate outright.
        #
        # Membership needs neither choice: the money lands in the configured GL account
        # whichever Bank Account names it, and the amount/keyword/settlement checks below do
        # the discriminating work.
        mollie_bank_account_docs = frappe.get_all(
            "Bank Account", filters={"account": mollie_bank_account}, pluck="name"
        )
        if not mollie_bank_account_docs:
            # Configured GL account with no Bank Account record: settlements cannot be
            # matched at all until one exists, and silence is how this went unnoticed for
            # as long as it did.
            _log_error_with_traceback(
                "Mollie Settlement Matching",
                f"No Bank Account record is linked to the configured Mollie bank account "
                f"{mollie_bank_account!r}; settlement deposits cannot be matched until one "
                f"exists.",
            )
            return None

        # NOT redundant with the guard above, contrary to #538's commit message.
        # `Bank Transaction.bank_account` is not mandatory: with an empty set and a bare
        # `!=`, `None != None` is False and an accountless transaction falls through to be
        # matched at 0.98 confidence. `not in` holds in that case. Pinned by
        # `test_unlinked_gl_account_does_not_match_an_accountless_transaction`.
        if transaction.get("bank_account") not in mollie_bank_account_docs:
            return None

        amount = self._safe_decimal(transaction.get("deposit", 0))
        if not amount:
            return None

        description = (transaction.get("description") or "").lower()

        # Look for Mollie indicators in description
        mollie_keywords = ["mollie", "settlement", "payout"]
        if not any(keyword in description for keyword in mollie_keywords):
            return None

        try:
            # Get settlements around the transaction date
            from frappe.utils import add_days

            date_from = add_days(transaction["date"], -3)
            date_to = add_days(transaction["date"], 3)

            settlements = self._settlements_in_window(date_from, date_to)

            # The amount is the primary filter; Mollie's own bank reference decides
            # whether an amount-matching candidate may reconcile UNATTENDED (#547).
            #
            # Amount + a +/-3 day window + one of `mollie|settlement|payout` in the
            # description used to return 0.98 (or 0.92 within the 0.1% tolerance),
            # both above `match_threshold` of 0.85, and `create_reconciliation` books
            # Payment Entries and a fee Journal Entry against whatever settlement it
            # is handed. Nothing identified the counterparty or the settlement, so a
            # coincidence posted accounting -- and on an account with ordinary
            # traffic "payout" is not a rare word and 0.1% of a four-figure amount is
            # several euros wide.
            #
            # The discriminator was already inside the string the keyword check reads.
            # Measured over veg11's Bank Transactions, 102 rows with a real Mollie
            # counterparty: the settlement's own bank reference is in the description --
            #
            #   NL70CITI2032329018 CITINL2X Stichting Mollie Payments
            #   T13606591.2510.01 REF T13606591.2510.01 Mollie betalingen
            #
            # where `13606591.2510.01` is `Settlement.reference` (`<merchantId>.<yyMM>.<seq>`,
            # core/models/settlement.py). The raw dicts this loop iterates do carry the
            # key: `bulk_transaction_importer` already reads `settlement.get("reference")`
            # off the same `get_settlements_by_date_range` output, so this is not the
            # gate-closes-on-everything failure of #544.
            #
            # NOT "verbatim in every payout", which an earlier version of this comment
            # claimed on the strength of 25 rows: exactly one real payout has the
            # reference broken across a line wrap, which is why both sides are
            # whitespace-squashed. See `_squash_whitespace`.
            #
            # Demoting below the threshold hands the transaction to the other
            # strategies, which at 0.98 could never outrank this one. Measured over the
            # same 102 rows, none of them can post either: `match_by_batch_reference`
            # and all four `match_by_description` regexes score 0 hits (no INVOICE /
            # MEMBERSHIP / MEMBER ID / MANDATE / BATCH- token appears), the
            # `reference_number` is always an `EB-####` eBoekhouden id that matches no
            # Direct Debit Batch or Sales Invoice, and `fuzzy_match_member_name` peaks
            # at 0.2556 similarity against 743 member names where it needs 0.9444 to
            # clear 0.85.
            amount_only_candidate = None
            named_but_amount_differs = None
            amount_decimal = self._safe_decimal(amount)
            squashed_description = _squash_whitespace(description)

            for settlement in settlements:
                settlement_amount = self._safe_decimal(settlement.get("amount", {}).get("value", 0))

                is_valid, match_type, difference = self._validate_transaction_amount(
                    amount_decimal, settlement_amount, tolerance_percent=0.1  # 0.1% tolerance
                )
                named = self._description_names_settlement(squashed_description, settlement)

                if is_valid and named:
                    return self._settlement_match(
                        settlement,
                        confidence=0.98 if match_type == "exact_match" else 0.92,
                        reason=(
                            f"Mollie settlement {settlement.get('id')} {match_type} "
                            f"(diff: EUR {difference}), bank reference {settlement.get('reference')!r} "
                            f"found in the description"
                        ),
                    )

                # The bank named this settlement but the amounts disagree. Not a
                # match, and NOT nothing either: it is the most actionable signal
                # this matcher can produce, so it is reported below the threshold
                # rather than dropped. Measured on veg11: six settlement references
                # each appear on TWO bank lines (a payout plus a separate donation
                # credit), so at most one of the pair can equal the settlement
                # amount and the other lands here -- every month, on real data.
                if named and not is_valid:
                    if named_but_amount_differs is None:
                        named_but_amount_differs = (settlement, difference, settlement_amount)
                    continue

                # Keep the FIRST amount match only as a fallback. A settlement whose
                # reference the bank actually named must win over it -- returning on
                # the first amount hit picked an arbitrary member of the amount-equal
                # set, the same ambiguity as #544 one layer in.
                if is_valid and amount_only_candidate is None:
                    amount_only_candidate = (settlement, match_type, difference)

            if named_but_amount_differs:
                settlement, difference, settlement_amount = named_but_amount_differs
                return self._settlement_match(
                    settlement,
                    confidence=SETTLEMENT_UNCONFIRMED_CONFIDENCE,
                    reason=(
                        f"Mollie settlement {settlement.get('id')} is NAMED in the description "
                        f"(bank reference {settlement.get('reference')!r}) but the amounts differ: "
                        f"deposit EUR {amount_decimal} vs settlement EUR {settlement_amount} "
                        f"(diff: EUR {difference}). Needs manual review -- this is a discrepancy, "
                        f"not a failed match"
                    ),
                )

            if amount_only_candidate:
                settlement, match_type, difference = amount_only_candidate
                return self._settlement_match(
                    settlement,
                    confidence=SETTLEMENT_UNCONFIRMED_CONFIDENCE,
                    reason=(
                        f"Mollie settlement {settlement.get('id')} {match_type} "
                        f"(diff: EUR {difference}) on amount and date ALONE -- the settlement's "
                        f"bank reference is not in the description, so this needs manual "
                        f"confirmation before it is booked"
                    ),
                )

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_run_must_stop(e)
            _log_error_with_traceback(
                "Mollie Settlement Matching", f"Error matching Mollie settlement: {str(e)}"
            )

        return None

    def _description_names_settlement(self, squashed_description, settlement):
        """Whether the bank description names this settlement's own reference.

        Both sides are whitespace-squashed: see `_squash_whitespace` for the real
        veg11 payout whose reference the bank broke across a wrap. Squashing can
        only ADD matches, and a 16-character run of digits and dots does not appear
        in an unrelated description by accident.

        Short references are refused outright -- see
        `MIN_SETTLEMENT_REFERENCE_LENGTH`.
        """
        reference = _squash_whitespace((settlement.get("reference") or "").strip().lower())
        if len(reference) < MIN_SETTLEMENT_REFERENCE_LENGTH:
            return False
        return reference in squashed_description

    def _settlement_match(self, settlement, confidence, reason):
        """A ``mollie_settlement`` match, as ``match_transaction`` consumes them."""
        return {
            "type": "mollie_settlement",
            "reference": settlement.get("id"),
            "confidence": confidence,
            "match_reason": reason,
            "settlement_data": settlement,
        }

    def _settlements_in_window(self, date_from, date_to):
        """Settlements in a date window, fetched once per window per run (#546).

        ``get_settlements_by_date_range`` pages Mollie's ENTIRE settlement history
        and filters it in memory -- the API takes no date parameters, which
        ``clients/settlements_client.py`` documents at the call site -- and it is
        the one settlement path that does NOT go through ``get_cached``, unlike its
        siblings ``get_settlement`` (180s TTL) and ``list_settlements`` (300s).

        It used to be called from inside ``match_mollie_settlement``, i.e. once per
        candidate transaction, so a run downloaded that whole history N times.
        Measured on three transactions sharing a date: three fetches of the
        identical ``('2026-08-21', '2026-08-27')`` window. The manager is built
        fresh per run (see the module-level ``reconcile_bank_transactions``), so
        this dict lives exactly as long as the run does -- the same lifetime as
        ``_processed_mollie_payments``.

        A failed fetch is cached too, as no settlements: nothing is matched to Mollie,
        the transactions stay in the pool for the next run, and the client has already
        logged the error (#4776). The API is up or down for the length of a run; retrying
        it once per transaction only multiplied the log entries.

        This does NOT collapse a run to a single fetch: transactions on D distinct
        dates still ask for D windows. Doing better needs either a union window
        plus a per-transaction date filter here, or routing the client method
        through ``get_cached`` like its siblings -- both larger changes than #546's
        report, and the second alters the bulk importer that shares the method.

        Deliberately NOT ``services/settlement_cache.SettlementCache``, which also
        caches settlements and carries a ``_reference_index``. Three reasons: it
        indexes reference -> settlement, and this matcher has a description rather
        than a reference, so it must test candidate references against the text and
        compare amounts across the whole window; it hands back ``Settlement`` model
        objects where this path (and ``bulk_transaction_importer``) reads the raw
        dicts; and its 30-minute TTL spans runs, where a per-run dict is
        deterministic within the run that owns it.
        """
        key = (str(date_from), str(date_to))
        if key not in self._settlement_window_cache:
            client = SettlementsClient()
            try:
                settlements = client.get_settlements_by_date_range(date_from, date_to)
            except NON_RESUMABLE_DB_ERRORS:
                raise
            except Exception as e:  # swallow-ok: logged by the client, see the docstring
                reraise_if_run_must_stop(e)
                settlements = []
            self._settlement_window_cache[key] = settlements
        return self._settlement_window_cache[key]

    def fuzzy_match_member_name(self, description, amount):
        """Try to match based on member name in description"""

        # Get members with unpaid invoices of matching amount using safe SQL
        try:
            members_with_invoices = frappe.db.sql(
                """
                SELECT DISTINCT
                    m.name as member_id,
                    m.full_name,
                    si.name as invoice,
                    si.customer
                FROM `tabMember` m
                JOIN `tabSales Invoice` si ON si.member = m.name
                WHERE
                    si.outstanding_amount = %(amount)s
                    AND si.status IN ('Unpaid', 'Overdue', 'Partly Paid')
                    AND si.docstatus = 1
                ORDER BY si.due_date DESC
                LIMIT 50
            """,
                {"amount": amount},
                as_dict=True,
            )
        except DATABASE_ERROR as e:
            frappe.log_error(f"Database error in fuzzy matching: {str(e)}")
            return None

        best_match = None
        best_score = 0

        for member in members_with_invoices:
            # Calculate similarity between member name and description
            score = SequenceMatcher(None, member["full_name"].upper(), description).ratio()

            if score > best_score and score > 0.6:  # At least 60% match
                best_score = score
                best_match = member

        if best_match:
            return {
                "type": "invoice",
                "reference": best_match["invoice"],
                "confidence": best_score * 0.9,  # Reduce confidence for fuzzy matches
                "match_reason": f'Name match: {best_match["full_name"]} (score: {best_score:.2f})',
            }

        return None

    def get_member_unpaid_invoices(self, member_id, amount):
        """Get unpaid invoices for a member with matching amount"""

        try:
            return frappe.db.sql_list(
                """
                SELECT si.name
                FROM `tabSales Invoice` si
                WHERE
                    si.member = %(member_id)s
                    AND si.outstanding_amount = %(amount)s
                    AND si.status IN ('Unpaid', 'Overdue', 'Partly Paid')
                    AND si.docstatus = 1
                ORDER BY si.due_date DESC
                LIMIT 5
            """,
                {"member_id": member_id, "amount": amount},
            )
        except DATABASE_ERROR as e:
            frappe.log_error(f"Database error getting unpaid invoices: {str(e)}")
            return []

    @staticmethod
    def _is_mollie_payment_line(bank_trans):
        """True only for a row whose WRITER says its reference is a Mollie payment id.

        The refusal helper keys on reference_no alone. A bank-supplied reference (MT940
        NONREF, a payer's end-to-end reference) can repeat across unrelated payments, and a
        cancelled Payment Entry under one must not block the next. Both conditions: the
        writer's system-issued flag (#1349: a prefix alone is a guess about who wrote the
        string) AND the Mollie id shape the idempotency key uses, since the flag is also set
        for settlement ids and e-Boekhouden `EB-` references, which are not forward payments.
        """
        return bool(
            bank_trans.get(bank_transaction_reference_key.SYSTEM_ISSUED_FIELDNAME)
        ) and is_mollie_style_reference(bank_trans.reference_number)

    def create_reconciliation(self, transaction, match):
        """Create reconciliation entry for matched transaction"""

        try:
            # Validate permissions before proceeding
            if not frappe.has_permission("Bank Transaction", "write"):
                frappe.throw(_("Insufficient permissions to update bank transactions"))

            if not frappe.has_permission("Payment Entry", "create"):
                frappe.throw(_("Insufficient permissions to create payment entries"))

            bank_trans = frappe.get_doc("Bank Transaction", transaction["name"])

            # The Payment Entry written for an invoice match carries reference_no = the Bank
            # Transaction's reference, which for a Mollie row is the payment id. Staff cancelled
            # that payment's entry: refuse like the Mollie writers do (#2470, ruling of #2406).
            # The line stays in the pool; the helper alerts staff once per payment.
            if match["type"] == "invoice" and self._is_mollie_payment_line(bank_trans):
                if refuse_staff_cancelled_forward_payment(
                    bank_trans.reference_number,
                    bank_trans.deposit,
                    "the bank transaction reconciliation pool",
                ):
                    return False

            # "batch" is deliberately not guarded above. A batch match keys on a BATCH-<name>
            # in the Bank Transaction's DESCRIPTION (not its reference) with matching totals,
            # so a Mollie row reaches it only if its app-generated description contains a
            # BATCH- name and the totals agree. Improbable for a Mollie row; not measured.
            if match["type"] == "batch":
                # A batch match's `reference` is a Direct Debit Batch name, NOT a
                # Sales Invoice name. Reconcile each invoice in the batch rather
                # than passing the batch name to the invoice-only payment service
                # (which would fail the Sales-Invoice existence check).
                try:
                    if self._hold_batch_with_pending_rows(transaction, match["reference"]):
                        return False
                    created_entries = self.create_payment_entries_from_batch(bank_trans, match["reference"])

                    # S2: only mark Reconciled if the allocated Payment Entries fully
                    # cover the deposit. If failed/uncollected rows mean the booked
                    # total falls short of the deposit, leave the transaction
                    # Unreconciled so an operator can see and resolve the discrepancy.
                    # Summed from allocated_amount, NOT paid_amount. The two are equal
                    # on this path today - it does not pass cash_received, so nothing
                    # lands in unallocated_amount - but the gate asks "was the whole
                    # deposit ALLOCATED to invoices?", and paid_amount answers "was it
                    # received?". Should this path ever record cash above an invoice's
                    # outstanding, paid_amount would satisfy the check precisely
                    # because of the excess, defeating the shortfall detection it
                    # exists to perform.
                    #
                    # #3727: only SUBMITTED entries count. A user without Payment Entry
                    # submit permission gets DRAFTS back (allow_draft_on_permission_failure);
                    # a draft is on no ledger, so summing it reported a fully reconciled
                    # deposit with nothing booked. Drafts fall to the shortfall path below
                    # (terminal "Reconciliation Failed", visible to staff, and out of the
                    # pool so a retry cannot stack a second draft per row).
                    draft_entries = [pe for pe in created_entries if pe.docstatus != 1]
                    allocated_total = sum(
                        Decimal(str(ref.allocated_amount))
                        for pe in created_entries
                        if pe.docstatus == 1
                        for ref in pe.references
                    )
                    deposit_total = Decimal(str(bank_trans.deposit or 0))

                    # #521: the booked entries are on the ledger whether or not the deposit
                    # is fully covered, so link them now; the shortfall path below reloads
                    # the document, hence the save before it. NOT when they total MORE than
                    # the deposit: unallocated would go negative, and ERPNext reads anything
                    # not > 0 as Reconciled once staff submit the draft.
                    if allocated_total <= deposit_total:
                        self._allocate_submitted_payment_entries(bank_trans, created_entries)

                    if created_entries and allocated_total == deposit_total:
                        bank_trans.add_comment(
                            "Comment",
                            f'Auto-reconciled: {match["match_reason"]} '
                            f'(Confidence: {match["confidence"]:.0%})',
                        )
                        bank_trans.save()
                        bank_transaction_status.record_pool_outcome(
                            bank_trans, bank_transaction_status.RECONCILED
                        )
                        return True

                    if bank_trans.payment_entries:
                        bank_trans.save()
                    self._mark_transaction_unreconciled(
                        transaction,
                        f"Batch reconciliation incomplete: booked {allocated_total} of "
                        f"deposit {deposit_total} from {len(created_entries) - len(draft_entries)} "
                        f"collected invoice(s)"
                        + (
                            f"; {len(draft_entries)} Payment Entr{'y' if len(draft_entries) == 1 else 'ies'} "
                            f"left as DRAFT (submit permission missing): "
                            f"{', '.join(pe.name for pe in draft_entries)}"
                            if draft_entries
                            else ""
                        )
                        + "; left Unreconciled for operator review",
                    )
                    return False

                except frappe.ValidationError as ve:
                    reraise_if_run_must_stop(ve)
                    _log_error_with_traceback(
                        "SEPA Batch Reconciliation",
                        f"SEPA batch reconciliation validation error: {str(ve)}",
                    )
                    self._mark_transaction_unreconciled(
                        transaction, f"Batch reconciliation validation failed: {str(ve)}"
                    )
                    return False
                except NON_RESUMABLE_DB_ERRORS:
                    raise
                except Exception as pe:
                    reraise_if_run_must_stop(pe)
                    _log_error_with_traceback(
                        "SEPA Batch Reconciliation", f"SEPA batch reconciliation error: {str(pe)}"
                    )
                    self._mark_transaction_unreconciled(
                        transaction, f"Batch reconciliation failed: {str(pe)}"
                    )
                    return False

            elif match["type"] == "invoice":
                # Create payment entry with proper validation
                try:
                    payment_entry = self.create_payment_entry_from_transaction(
                        bank_trans, match["reference"], match.get("batch")
                    )

                    # The service degrades to an unsubmitted DRAFT when the acting user
                    # lacks submit permission (allow_draft_on_permission_failure). A draft
                    # posts no GL entries and leaves the invoice outstanding, so marking
                    # the transaction Reconciled on the strength of it reports work that
                    # did not happen - and the service's own "manual review required" note
                    # goes only to the log. Return value was previously discarded.
                    if payment_entry is not None and payment_entry.docstatus != 1:
                        bank_trans.add_comment(
                            "Comment",
                            f"Payment Entry {payment_entry.name} was created as a DRAFT "
                            "(submit permission missing) - transaction left unreconciled "
                            "for manual review.",
                        )
                        self._fail_invoice_match_draft(transaction, bank_trans, payment_entry)
                        return False

                    # Update bank transaction. #521: ERPNext derives allocated_amount from
                    # this child table in before_validate, so append before the save.
                    self._allocate_submitted_payment_entries(bank_trans, [payment_entry])
                    bank_trans.add_comment(
                        "Comment",
                        f'Auto-reconciled: {match["match_reason"]} (Confidence: {match["confidence"]:.0%})',
                    )
                    bank_trans.save()
                    bank_transaction_status.record_pool_outcome(
                        bank_trans, bank_transaction_status.RECONCILED
                    )

                    return True

                except frappe.ValidationError as ve:
                    reraise_if_run_must_stop(ve)
                    _log_error_with_traceback(
                        "Payment Entry Validation", f"Payment entry validation error: {str(ve)}"
                    )
                    self._mark_transaction_unreconciled(
                        transaction, f"Payment entry validation failed: {str(ve)}"
                    )
                    return False
                except NON_RESUMABLE_DB_ERRORS:
                    raise
                except Exception as pe:
                    reraise_if_run_must_stop(pe)
                    _log_error_with_traceback(
                        "Payment Entry Error", f"Payment entry processing error: {str(pe)}"
                    )
                    self._mark_transaction_unreconciled(
                        transaction, f"Payment entry processing failed: {str(pe)}"
                    )
                    return False

            elif match["type"] == "mollie_settlement":
                # Process Mollie settlement
                try:
                    settlement_result = self.process_mollie_settlement(
                        bank_trans, match["reference"], match["settlement_data"]
                    )

                    # The summary is true the moment process_mollie_settlement returns:
                    # those Payment Entries really were inserted and submitted, and they
                    # are not rolled back by anything below. Write it here so it also
                    # survives on the failure path -- an operator staring at an
                    # Unreconciled deposit needs to know what DID get booked. Only the
                    # "Auto-reconciled" claim waits for the save, because that one is
                    # false unless the save succeeds.
                    if settlement_result.get("already_processed"):
                        summary = (
                            f"already processed; fee Journal Entry "
                            f"{settlement_result['fee_journal_entry']} is on the ledger. "
                            "Nothing re-posted."
                        )
                    else:
                        summary = (
                            f"Processed {settlement_result['processed_count']}"
                            f"/{settlement_result['total_payments']} payments. "
                            f"Fees: €{settlement_result['mollie_fees']}"
                        )
                        if not settlement_result.get("fee_stated", True):
                            # Silence here would read as "no fees", which is a different
                            # statement from "Mollie did not say".
                            summary += " (settlement states no costs; no fee entry booked)"
                    self._add_comment_without_failing(bank_trans, f"Mollie settlement processed: {summary}")

                    # A settlement whose payments are only PARTLY allocated to invoices
                    # must not be reported as reconciled -- the batch branch above gates
                    # exactly this (`allocated_total == deposit_total`) and this one did
                    # not. Left in the retry pool rather than marked Unreconciled: an
                    # invoice that did not exist on this run may exist on the next, the
                    # per-payment dedup makes the retry safe, and MAX_SETTLEMENT_RETRIES
                    # bounds it so a settlement that never completes still reaches an
                    # operator.
                    if not settlement_result.get("already_processed") and not settlement_result.get(
                        "fully_reconciled", True
                    ):
                        unresolved = ", ".join(
                            sorted(
                                {
                                    d["status"]
                                    for d in settlement_result["details"]
                                    if d["status"] not in ("success", "duplicate")
                                }
                            )
                        )
                        # The Select already carries this state, and
                        # api/sepa_reconciliation.py uses it for the same semantic. Set it
                        # so an operator can filter for these rather than reading Comments.
                        self._set_processing_status(bank_trans, bank_transaction_status.PARTIAL)
                        self._comment_transaction_failure(
                            transaction,
                            f"Mollie settlement {settlement_result['settlement_id']} "
                            f"{self.PARTLY_ALLOCATED_MARKER}: {settlement_result['processed_count']} of "
                            f"{settlement_result['total_payments']} payments booked, "
                            f"{settlement_result['unaccounted_count']} unresolved "
                            f"({unresolved}). No fee entry booked and the deposit is not "
                            "closed out until every payment is accounted for.",
                        )
                        return False

                    # Update bank transaction with settlement processing details
                    # "Mollie Settlement Processed" is a terminal pool outcome (#2082).
                    bank_trans.custom_processing_status = "Mollie Settlement Processed"
                    bank_trans.save()

                    self._add_comment_without_failing(
                        bank_trans,
                        f'Auto-reconciled: {match["match_reason"]} (Confidence: {match["confidence"]:.0%})',
                    )

                    return True

                except frappe.ValidationError as ve:
                    reraise_if_run_must_stop(ve)
                    self._record_settlement_failure(
                        transaction,
                        match,
                        f"Mollie settlement reconciliation validation failed: {str(ve)}",
                    )
                    return False
                except NON_RESUMABLE_DB_ERRORS:
                    raise
                except Exception as pe:
                    reraise_if_run_must_stop(pe)
                    self._record_settlement_failure(
                        transaction, match, f"Mollie settlement reconciliation failed: {str(pe)}"
                    )
                    return False

            elif match["type"] == "multiple":
                # Flag for manual review but don't mark as failed: no outcome is recorded,
                # so the draft stays in the pool.
                bank_trans.add_comment(
                    "Comment",
                    f'Multiple matches found: {len(match["matches"])} invoices with amount {transaction["deposit"]} - Manual review required',
                )
                bank_trans.save()
                return False

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_run_must_stop(e)
            _log_error_with_traceback("Payment Reconciliation", f"Reconciliation error: {str(e)}")
            self._mark_transaction_unreconciled(transaction, f"Reconciliation failed: {str(e)}")
            return False

    def _record_settlement_failure(self, transaction, match, reason):
        """Record a failed Mollie settlement, preserving retryability when it is safe.

        ``reconcile_bank_transactions`` skips a draft carrying a terminal outcome marker
        and nothing anywhere clears one, so marking it failed (``_mark_transaction_unreconciled``)
        permanently removes the deposit from auto-reconciliation (#2082). That is right once the settlement has posted its
        accounting and wrong for a failure that posted nothing, e.g. a Mollie API
        outage, which would simply have succeeded on the next run.

        Note on what a re-run would do without the settlement-level idempotency guard
        (``_existing_settlement_fee_entry``): it cannot re-post the Payment Entries,
        because ``_is_mollie_payment_processed`` skips them -- but that is exactly why
        the fee entry it re-books is NOT for the fees. Every payment lands in the
        ``duplicate`` branch, which ``continue``s without touching ``total_reconciled``,
        so ``mollie_fees = 0 - settlement_amount`` and the Journal Entry is for the
        ENTIRE settlement amount, expensed as Mollie charges. That arithmetic has since
        been replaced -- the fee is now the settlement's gross minus its payout, booked
        only once every payment is accounted for -- but the guard is still what stops a
        completed settlement being re-entered at all.

        This applies to a settlement that RAISED. A settlement that returns normally
        having allocated only part of its payments does not come through here at all: it
        goes straight to ``_comment_transaction_failure``, deliberately staying retryable
        even though it has posted Payment Entries, because the per-payment dedup makes the
        retry safe and the missing invoices may yet appear.

        The discriminator is the posted accounting itself, not where the exception was
        raised: ``process_mollie_settlement`` submits its Payment Entries before it
        books the fee Journal Entry, so it can also fail *after* posting and never
        return a result at all. Both artifacts count -- a run that got as far as the
        fee Journal Entry and no further has still written to the ledger.
        """
        _log_error_with_traceback("Mollie Settlement Reconciliation", reason)

        settlement_id = (match.get("settlement_data") or {}).get("id") or match.get("reference")

        booked_earlier = self._booked_before_an_unread_payment_list(transaction, settlement_id)
        if booked_earlier:
            account = (
                f"{reason}. The payments of Mollie settlement {settlement_id} could not be read and this "
                f"run booked nothing. An earlier run booked {', '.join(booked_earlier)} and left at least "
                "one payment of the settlement open"
            )
            self._comment_transaction_failure(transaction, account)
            self._tell_staff_partly_booked_settlement_given_up(transaction, account)
        elif self._settlement_has_posted_accounting(settlement_id):
            self._mark_transaction_unreconciled(transaction, reason)
            self._tell_staff_posted_vouchers_unlinked(transaction, settlement_id, reason)
        else:
            self._comment_transaction_failure(transaction, reason)

    def _tell_staff_partly_booked_settlement_given_up(self, transaction, account):
        """Alert staff when the retries of a partly booked deposit have ended (#4776). Once: only a
        row that is now terminal, and a terminal row is out of the pool."""
        if frappe.db.get_value("Bank Transaction", transaction["name"], bank_transaction_status.FIELD) != (
            bank_transaction_status.FAILED
        ):
            return
        from verenigingen.verenigingen_payments.utils.payment_alert_service import PaymentAlertService

        PaymentAlertService().send_reconciliation_alert(
            source="Mollie settlement reconciliation",
            transaction_id=transaction["name"],
            issue_type="Settlement only partly booked, no more automatic retries",
            details=f"{account}. The settlement must be completed by hand.",
        )

    def _booked_before_an_unread_payment_list(self, transaction, settlement_id):
        """The Payment Entries an earlier run booked for a deposit that stays retryable because this
        run stopped at the payment list, so before it booked anything; else [] (#4776).

        They are the expected state between two runs of a partly allocated deposit, and the
        per-payment dedup skips them once Mollie answers. Any other posted voucher is one this
        Bank Transaction does not know about, which is #4552's terminal case; so is a payout or fee
        entry, because those are only booked once every payment is accounted for.
        """
        if not settlement_id or settlement_id not in self._unread_payment_lists:
            return []
        if not self._left_partly_allocated(transaction["name"], settlement_id):
            return []
        vouchers = self._posted_settlement_vouchers(settlement_id)
        if any(doctype != "Payment Entry" for doctype, _name in vouchers):
            return []
        return [name for _doctype, name in vouchers]

    def _left_partly_allocated(self, bank_transaction_name, settlement_id):
        """Whether an earlier run recorded on this Bank Transaction that it allocated part of
        *settlement_id*. The label alone does not say which settlement, and SEPA uses it too."""
        return frappe.db.get_value(
            "Bank Transaction", bank_transaction_name, bank_transaction_status.FIELD
        ) == bank_transaction_status.PARTIAL and bool(
            frappe.db.exists(
                "Comment",
                {
                    "reference_doctype": "Bank Transaction",
                    "reference_name": bank_transaction_name,
                    "content": [
                        "like",
                        f"%Mollie settlement {settlement_id} {self.PARTLY_ALLOCATED_MARKER}%",
                    ],
                },
            )
        )

    def _tell_staff_posted_vouchers_unlinked(self, transaction, settlement_id, reason):
        """Comment the posted vouchers on the Bank Transaction and alert staff once (#4552).

        Maintainer ruling 2026-12-19: no automatic retry. The row is terminal ("Reconciliation
        Failed") and a re-run would need #4567's lock and cross-Bank-Transaction check first, so
        staff link the vouchers by hand; this tells them which. Runs once per failure because the
        terminal row leaves the pool. Never lets the notice change the outcome: both writers swallow
        their own non-DB failures.
        """
        vouchers = self._posted_settlement_vouchers(settlement_id)
        listed = ", ".join(f"{doctype} {name}" for doctype, name in vouchers) or (
            "none could be listed (see Error Log)"
        )
        notice = (
            f"Mollie settlement {settlement_id}: vouchers posted but NOT linked to this Bank "
            f"Transaction ({reason}). Posted: {listed}. Staff must link them to this Bank Transaction "
            "in the bank reconciliation tool. Do NOT re-queue it: the vouchers are already on the ledger"
        )
        if settlement_id not in self._settlement_payment_ids:
            # Without the payment ids only stamped vouchers can be found (#4552).
            notice += ". " + _(
                "The settlement's payment list could not be read; Payment Entries booked earlier by the "
                "webhook may also need linking."
            )
        bank_trans = frappe.get_doc("Bank Transaction", transaction["name"])
        self._add_comment_without_failing(bank_trans, notice)
        # _mark_transaction_unreconciled swallows its own non-DB failures; only claim "terminal" if it stuck.
        if frappe.db.get_value("Bank Transaction", bank_trans.name, bank_transaction_status.FIELD) != (
            bank_transaction_status.FAILED
        ):
            notice += (
                ". WARNING: the row could NOT be marked Reconciliation Failed (see Error Log), so the "
                "next run will retry it"
            )
        from verenigingen.verenigingen_payments.utils.payment_alert_service import PaymentAlertService

        PaymentAlertService().send_reconciliation_alert(
            source="Mollie settlement reconciliation",
            transaction_id=bank_trans.name,
            issue_type="Posted vouchers not linked to the Bank Transaction",
            details=notice,
        )

    def _posted_settlement_vouchers(self, settlement_id):
        """``[(doctype, name)]`` of the settlement's submitted vouchers: stamped with *settlement_id*, or
        (Payment Entries) booked for one of its payment ids, e.g. by the webhook."""
        try:
            payment_entries = set(
                frappe.get_all(
                    "Payment Entry",
                    filters={"custom_mollie_settlement_id": settlement_id, "docstatus": 1},
                    pluck="name",
                )
            )
            for payment_id in self._settlement_payment_ids.get(settlement_id, []):
                booked = self._submitted_payment_entry_for_payment(payment_id, ["name"])
                if booked:
                    payment_entries.add(booked.name)
            vouchers = [("Payment Entry", name) for name in sorted(payment_entries)]
            for name in frappe.get_all(
                "Journal Entry",
                filters={"custom_mollie_settlement_id": settlement_id, "docstatus": 1},
                pluck="name",
                order_by="name",
            ):
                vouchers.append(("Journal Entry", name))
            return vouchers
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:  # swallow-ok: best-effort; the notice then says the list is unavailable
            reraise_if_run_must_stop(e)
            _log_error_with_traceback(
                "Mollie Settlement Reconciliation",
                f"Cannot list the vouchers of settlement {settlement_id}: {str(e)}",
            )
            return []

    def _settlement_has_posted_accounting(self, settlement_id):
        """Return True if this settlement has already written to the ledger.

        Both queries filter on ``custom_mollie_settlement_id``. That is a Custom Field,
        so on a deploy whose fixtures have not been synced -- the very failure mode this
        code path exists to survive -- the query raises "Unknown column", escapes to the
        outer handler and gets written out as the operator-visible failure reason. Treat
        an unanswerable question conservatively: assume the accounting IS posted, which
        takes the transaction out of the retry pool and puts it in front of a human,
        rather than looping on a settlement whose state we cannot read.
        """
        if not settlement_id:
            return False

        try:
            return (
                bool(
                    frappe.db.exists(
                        "Payment Entry", {"custom_mollie_settlement_id": settlement_id, "docstatus": 1}
                    )
                )
                or bool(self._existing_settlement_fee_entry(settlement_id))
                or bool(
                    # The payout leg counts as posted accounting in its own right: a run
                    # that got as far as it has written to the ledger, and the fee guard
                    # above deliberately no longer matches it.
                    self._existing_settlement_payout_entry(settlement_id)
                )
            )
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_run_must_stop(e)
            _log_error_with_traceback(
                "Mollie Settlement Reconciliation",
                f"Cannot determine whether settlement {settlement_id} posted any accounting "
                f"({str(e)}); assuming it did",
            )
            return True

    def _existing_settlement_fee_entry(self, settlement_id):
        """Return the name of the submitted fee Journal Entry for *settlement_id*, if any.

        This is the settlement-level idempotency key. The settlement id is stamped on
        the Journal Entry as a queryable field rather than only inside the free-text
        ``user_remark``, so both this guard and ``_settlement_has_posted_accounting``
        can see it.
        """
        if not settlement_id:
            return None
        return frappe.db.exists(
            "Journal Entry",
            {
                "custom_mollie_settlement_id": settlement_id,
                # The FEE entry specifically. The payout leg (#508) carries the same
                # settlement id, and without this filter it satisfies this guard: a
                # settlement that reconciled before Mollie stated its costs would then
                # short-circuit on its own payout leg and never book the fee at all.
                # The fee entry is the only "Journal Entry" voucher_type this pipeline
                # writes, so this filter is a no-op for rows booked before the payout
                # leg existed.
                "voucher_type": self.SETTLEMENT_FEE_VOUCHER_TYPE,
                "docstatus": 1,
            },
        )

    def _existing_settlement_payout_entry(self, settlement_id):
        """Return the name of the submitted payout leg for *settlement_id*, if any.

        The payout leg's own idempotency key, and it needs one of its own: the fee
        guard above no longer covers it (they are told apart by ``voucher_type``), so
        without this a re-run would credit clearing a second time and double-count the
        money arriving in the bank.
        """
        if not settlement_id:
            return None
        return frappe.db.exists(
            "Journal Entry",
            {
                "custom_mollie_settlement_id": settlement_id,
                "voucher_type": self.SETTLEMENT_PAYOUT_VOUCHER_TYPE,
                "docstatus": 1,
            },
        )

    def _require_submit_permission(self, *doctypes):
        """Refuse to post anything unless every document booked here can be SUBMITTED.

        Every duplicate/idempotency guard in this module keys on ``docstatus: 1``:
        ``_is_mollie_payment_processed`` (per payment), ``_existing_settlement_fee_entry``
        (per settlement) and ``_settlement_has_posted_accounting`` (the retryable /
        operator-review discriminator). An inserted-but-unsubmitted document is
        therefore invisible to all three, so inserting without being able to submit
        does not merely postpone the posting -- it defeats the guards. The settlement
        reads as "nothing posted", stays in the retry pool, and the next run inserts a
        full second set of drafts. Nothing hits the GL until somebody bulk-submits
        them, at which point the invoices are over-allocated.

        Broadening the guards to count drafts is the wrong fix (see
        ``_reject_leftover_draft_entries``); refusing the settlement is the right one.
        A refused settlement is visible, retryable and costs nothing, whereas a
        half-posted one has to be unpicked by hand.

        Raises ``frappe.ValidationError`` so ``create_reconciliation``'s Mollie branch
        records it through ``_record_settlement_failure`` -- an operator-visible reason
        on the Bank Transaction -- instead of escaping as an unhandled error.
        """
        missing = [dt for dt in doctypes if not frappe.has_permission(dt, "submit")]
        if missing:
            frappe.throw(
                _(
                    "Insufficient permissions to submit {0}. Mollie settlement processing "
                    "refused before posting anything: an unsubmitted entry is invisible to "
                    "every duplicate guard, so it would be silently re-created on each run."
                ).format(", ".join(missing))
            )

    def _insert_and_submit(self, doc):
        """Insert and submit as one unit: a failed submit must leave no draft behind.

        ``_require_submit_permission`` answers "may this user submit this DOCTYPE?",
        which is the only question a precondition can answer before the document
        exists. It cannot see the document-level reasons a submit throws -- a frozen
        account, a closed accounting period, a Company User Permission, an ERPNext
        validation that only runs on submit. Those fail between the two statements,
        and ``insert()`` has already written the row.

        That row is a draft, so it is invisible to ``_is_mollie_payment_processed``,
        ``_existing_settlement_fee_entry`` and ``_settlement_has_posted_accounting``
        alike, and the per-payment handler in ``process_mollie_settlement`` swallows
        the error and carries on. The settlement can then report success and be marked
        Reconciled with an orphan draft on disk that no guard will ever see again --
        the same end state the submit precondition was added to prevent, reached
        through a door the precondition does not cover.

        The exception is re-raised rather than swallowed: the caller must still record
        the payment as failed. Frappe's own ``savepoint`` context manager is not usable
        here because it swallows what it catches, which would let the caller append a
        "success" row naming a Payment Entry that no longer exists.

        The implementation now lives in utils/transaction_errors so the gateway paths
        can share it rather than carry a second copy.
        """
        insert_and_submit_atomically(doc)

    def _reject_leftover_draft_entries(self, settlement_id):
        """Refuse a settlement that still carries DRAFT entries from an earlier run.

        Such drafts exist on any site that ran this code before
        ``_require_submit_permission``: the entries were inserted and never submitted.
        The submit precondition stops NEW ones, but it does not make the existing ones
        visible to the ``docstatus: 1`` guards, so the next successful run would book a
        second, complete set alongside them.

        The alternative -- teaching the three guards to accept ``docstatus IN (0, 1)``
        -- was rejected deliberately. A draft has not written to the ledger, so
        ``_settlement_has_posted_accounting`` would start reporting "posted" for a
        settlement that posted nothing and permanently remove a retryable deposit from
        the pool; and ``_is_mollie_payment_processed`` would let a single abandoned
        draft block that payment from ever being reconciled, with no signal saying why.
        Refusing names the documents and puts a human on them, which is what the
        situation actually needs.

        Runs BEFORE ``_existing_settlement_fee_entry`` -- see the call site for why the
        two states co-occur. On a deploy whose Custom Fields are unsynced this is now
        the first query to touch ``custom_mollie_settlement_id``, so it is the one that
        raises "Unknown column"; that escapes to the outer handler and is written out as
        the operator-visible reason, exactly as before.

        A falsy *settlement_id* returns early rather than querying. Frappe compiles an
        ``=`` filter on a falsy value to ``(col IS NULL OR col = '')``, so passing one
        through would match every draft Payment Entry and Journal Entry on the site and
        interpolate all of their names into the throw message. Settlement payloads
        without an id are reachable: ``match_mollie_settlement`` copies
        ``settlement.get("id")`` straight through.
        """
        if not settlement_id:
            return

        drafts = []
        for doctype in ("Payment Entry", "Journal Entry"):
            drafts.extend(
                row.name
                for row in frappe.get_all(
                    doctype,
                    filters={"custom_mollie_settlement_id": settlement_id, "docstatus": 0},
                    fields=["name"],
                )
            )

        if drafts:
            frappe.throw(
                _(
                    "Mollie settlement {0} still has unsubmitted entries from an earlier run "
                    "({1}). Submit or delete them before reprocessing: they are invisible to "
                    "the duplicate guards, so continuing would book a second set."
                ).format(settlement_id, ", ".join(drafts))
            )

    def _comment_transaction_failure(self, transaction, reason):
        """Record why reconciliation failed WITHOUT recording a terminal outcome, so the
        transaction stays in the auto-reconciliation pool for the next run.

        Bounded: after ``MAX_SETTLEMENT_RETRIES`` attempts the transaction is marked
        failed instead. ``reconcile_bank_transactions`` is scheduled daily with
        no date bound, so an unbounded retry is an unbounded stream of identical
        comments on a settlement that is never going to succeed on its own.
        """
        try:
            attempts = self._count_retry_comments(transaction["name"])
            if attempts >= self.MAX_SETTLEMENT_RETRIES:
                self._mark_transaction_unreconciled(
                    transaction,
                    f"giving up after {attempts + 1} attempts; manual review required. "
                    f"Last failure: {reason}",
                )
                return

            bank_trans = frappe.get_doc("Bank Transaction", transaction["name"])
            bank_trans.add_comment("Comment", f"{self.RETRY_COMMENT_MARKER}: {reason}")
            frappe.logger().info(f"Transaction {transaction['name']} left retryable: {reason}")
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_run_must_stop(e)
            _log_error_with_traceback(
                "Transaction Status Update",
                f"Error commenting on transaction {transaction['name']}: {str(e)}",
            )

    def _count_retry_comments(self, bank_transaction_name):
        """How many retryable-failure comments this transaction already carries."""
        return frappe.db.count(
            "Comment",
            {
                "reference_doctype": "Bank Transaction",
                "reference_name": bank_transaction_name,
                "comment_type": "Comment",
                "content": ["like", f"%{self.RETRY_COMMENT_MARKER}%"],
            },
        )

    def _set_processing_status(self, bank_trans, status):
        """Persist ``custom_processing_status`` without letting it change the outcome.

        A direct write rather than a ``save()``: this runs on the failure path, where the
        document is deliberately NOT saved, and a validation error raised from here would
        reach ``_record_settlement_failure`` and mark an otherwise-retryable deposit
        Unreconciled because a *status label* failed -- the same trap
        ``_add_comment_without_failing`` exists for.
        """
        try:
            bank_trans.db_set("custom_processing_status", status, update_modified=False)
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_run_must_stop(e)
            _log_error_with_traceback(
                "Bank Transaction Processing Status",
                f"Could not set processing status {status!r} on {bank_trans.name}: {str(e)}",
            )

    def _add_comment_without_failing(self, bank_trans, content):
        """Add a Comment, never letting its failure change the transaction's fate.

        These comments are written around the ``save()`` in the Mollie branch, inside
        its try/except. An exception from ``add_comment`` would therefore reach
        ``_record_settlement_failure``, which -- with the accounting posted -- flips an
        already-"Reconciled" transaction to "Unreconciled" because a *comment* failed.
        """
        try:
            bank_trans.add_comment("Comment", content)
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_run_must_stop(e)
            _log_error_with_traceback(
                "Bank Transaction Comment",
                f"Could not comment on {bank_trans.name}: {str(e)}. Content was: {content}",
            )

    def _fail_invoice_match_draft(self, transaction, bank_trans, payment_entry):
        """Terminal "Reconciliation Failed" plus a staff alert for an invoice match left as DRAFT (#4341).

        Maintainer ruling 2026-12-17: the reconciling user cannot submit Payment Entries, so a
        retry would only stack another draft per daily run. The row leaves the pool. Staff must
        NOT re-queue it: once the draft is submitted the invoice is paid, so a re-run would refuse
        (deposit exceeds outstanding) and never link the entry. They reconcile by hand instead.
        """
        reason = (
            f"Payment Entry {payment_entry.name} left as DRAFT (the reconciling user cannot submit "
            "Payment Entries); submit the draft Payment Entry, then reconcile this Bank Transaction to "
            "it manually in the bank reconciliation tool. Do NOT re-queue it: the invoice is already "
            "paid by then"
        )
        self._mark_transaction_unreconciled(transaction, reason)
        # _mark_transaction_unreconciled swallows its own non-DB failures; only claim "terminal" if it stuck.
        marked = (
            frappe.db.get_value("Bank Transaction", bank_trans.name, bank_transaction_status.FIELD)
            == bank_transaction_status.FAILED
        )
        details = (
            reason
            if marked
            else f"{reason}. WARNING: the row could NOT be marked Reconciliation Failed (see Error Log), "
            "so the next run will retry it and may stack another draft"
        )
        from verenigingen.verenigingen_payments.utils.payment_alert_service import PaymentAlertService

        PaymentAlertService().send_reconciliation_alert(
            source="Bank Transaction reconciliation",
            transaction_id=bank_trans.name,
            issue_type="Payment Entry left as draft",
            details=details,
        )

    def _mark_transaction_unreconciled(self, transaction, reason):
        """Mark transaction as unreconciled with reason for failure"""
        try:
            bank_trans = frappe.get_doc("Bank Transaction", transaction["name"])
            bank_trans.add_comment("Comment", f"Reconciliation failed: {reason}")
            bank_trans.save()
            # Terminal: takes the draft out of the pool. Status stays ERPNext's (#2082).
            bank_transaction_status.record_pool_outcome(bank_trans, bank_transaction_status.FAILED)
            frappe.logger().info(f"Transaction {transaction['name']} marked as unreconciled: {reason}")
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_run_must_stop(e)
            _log_error_with_traceback(
                "Transaction Status Update",
                f"Error marking transaction {transaction['name']} as unreconciled: {str(e)}",
            )

    def _batch_fetch_invoice_data(self, invoice_refs):
        """Batch fetch invoice data to prevent N+1 queries"""
        if not invoice_refs:
            return {}

        try:
            # Filter out None values
            valid_refs = [ref for ref in invoice_refs if ref]

            if not valid_refs:
                return {}

            # Batch fetch all invoice data
            invoices = frappe.get_all(
                "Sales Invoice",
                filters={"name": ["in", valid_refs]},
                fields=["name", "grand_total", "outstanding_amount", "customer", "status", "docstatus"],
            )

            # Return as dictionary for quick lookup
            return {inv.name: inv for inv in invoices}

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_run_must_stop(e)
            _log_error_with_traceback("Invoice Batch Fetch", f"Error batch fetching invoice data: {str(e)}")
            return {}

    def create_payment_entry_from_transaction(self, bank_trans, invoice_name, batch_name=None):
        """
        Create payment entry from bank transaction for reconciliation.

        Args:
            bank_trans: Bank Transaction document
            invoice_name: Sales Invoice name to reconcile
            batch_name: Optional batch reference

        Returns:
            PaymentEntry: Created payment entry (submitted or draft depending on permissions)

        Raises:
            frappe.ValidationError: If payment creation fails validation
            frappe.PermissionError: If user lacks create permission

        Note:
            Uses graceful degradation - creates draft entry if submit permission lacking,
            allowing manual review instead of blocking reconciliation workflow.

            The WHOLE deposit is allocated to this one invoice, uncapped. That is only
            safe while a deposit exceeding the invoice is REFUSED - see the guard below.
        """
        from decimal import Decimal

        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        # Refuse a deposit this invoice cannot absorb, explicitly and before building
        # anything.
        #
        # WHY THIS CANNOT BECOME AN OVERPAYMENT. The service can now record cash above
        # the outstanding as an unallocated credit (`cash_received`), and this caller
        # must never opt in. Its match may come from match_by_description, which returns
        # confidence 0.90 on nothing more than an invoice number appearing in the
        # transaction text - it never compares amounts. So an oversized deposit here has
        # no established relationship to this invoice beyond a string, and parking the
        # excess as a credit would attach real money to whichever customer that string
        # happened to name, then stamp the transaction Reconciled - removing it from the
        # sweep pool permanently, since reconcile_bank_transactions only selects Pending
        # rows. An operator would never see it.
        #
        # WHY AN EXPLICIT GUARD RATHER THAN LETTING ERPNext THROW. ERPNext does refuse
        # this today: validate_allocated_amount_with_latest_data re-reads the invoice
        # and rejects an allocation above outstanding. But that safety is incidental to
        # this module - it lives in another app, fires only after the document has been
        # built, and surfaces as "Row #1: Allocated Amount cannot be greater than
        # outstanding amount", which tells the operator reading the Bank Transaction
        # comment nothing about which deposit or which invoice. Naming both figures here
        # makes the refusal this module's own decision, and keeps it true if ERPNext ever
        # starts capping allocations silently.
        #
        # Note this bounds only the ABOVE case. A deposit smaller than the outstanding is
        # a legitimate partial payment and still reconciles.
        #
        # Compared at the field's own precision, matching what ERPNext does. Currency
        # columns are decimal(21,9), so an unrounded comparison would refuse a deposit
        # exceeding the outstanding by a fraction of a cent that ERPNext itself rounds
        # away and accepts - a transaction stuck Unreconciled over a residue no operator
        # can see or act on.
        #
        # A missing invoice is NOT handled here: get_value returns None for one, and
        # this guard steps aside so the service's own existence check produces the clean
        # "Sales Invoice {0} does not exist" rather than an arithmetic error from here.
        invoice_outstanding = frappe.db.get_value("Sales Invoice", invoice_name, "outstanding_amount")
        if invoice_outstanding is not None:
            precision = frappe.get_precision("Sales Invoice", "outstanding_amount") or 2
            deposit = flt(bank_trans.deposit or 0, precision)
            outstanding = flt(invoice_outstanding, precision)
            if deposit > outstanding:
                frappe.throw(
                    _(
                        "Deposit {0} on bank transaction {1} exceeds the outstanding amount {2} of "
                        "invoice {3}. The match does not establish that the surplus belongs to this "
                        "invoice, so the transaction is left for manual reconciliation."
                    ).format(deposit, bank_trans.name, outstanding, invoice_name)
                )

        # Use consolidated payment entry creation service with graceful degradation
        # This allows reconciliation to proceed even if user lacks submit permission
        payment_entry = payment_entry_service.create_payment_entry_from_invoice(
            invoice_name=invoice_name,
            amount=Decimal(str(bank_trans.deposit)),
            posting_date=bank_trans.date,
            reference_no=bank_trans.reference_number or batch_name,
            reference_date=bank_trans.date,
            mode_of_payment="SEPA Direct Debit",
            payment_type="Receive",
            bank_transaction_name=bank_trans.name,
            allow_draft_on_permission_failure=True,  # Graceful degradation for reconciliation
        )

        # Note: Membership payment status update is handled by calling code if needed
        # This keeps the service focused on payment entry creation only
        return payment_entry

    # Direct Debit Batch Invoice rows whose status means the money was actually
    # collected at the bank. A pain.002 return marks the individual row "Failed".
    # We deliberately exclude "Pending" (not yet submitted to the bank) and
    # "Failed" (bank-rejected) so we never book a Payment Entry for money that was
    # not received. "Successful" and "Processed" are the only statuses that
    # represent a settled collection.
    COLLECTED_BATCH_ROW_STATUSES = ("Successful", "Processed")

    def create_payment_entries_from_batch(self, bank_trans, batch_name):
        """
        Reconcile a Direct Debit Batch against a bank transaction.

        A batch deposit settles many invoices at once, so create one Payment Entry
        per *successfully collected* batch invoice row using that row's own amount
        (not the full deposit).

        Only rows whose status is in ``COLLECTED_BATCH_ROW_STATUSES`` are booked;
        bank-rejected ("Failed") and not-yet-collected ("Pending") rows are skipped
        so we never overstate cash or mark an unpaid invoice as paid. The function
        is also idempotent: a row that already has a submitted Payment Entry
        referencing its invoice is skipped, so re-running reconciliation for the
        same batch does not create duplicate Payment Entries.

        Args:
            bank_trans: Bank Transaction document (the settlement deposit)
            batch_name: Direct Debit Batch name

        Returns:
            list[PaymentEntry]: the newly created payment entries

        Raises:
            frappe.ValidationError: if the batch has no invoices to reconcile
        """
        from verenigingen.verenigingen_payments.services.batch_processing_service import (
            batch_processing_service,
        )
        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        # #3074: money that arrived for a rolled-back batch is reconciled by hand
        batch_processing_service.refuse_if_rolled_back(batch_name, _("reconciled"))

        batch = frappe.get_doc("Direct Debit Batch", batch_name)

        if not batch.invoices:
            frappe.throw(_("Direct Debit Batch {0} has no invoices to reconcile").format(batch_name))

        payment_entries = []
        not_checked = []
        verdicts = check_rows_against_file(batch, batch.invoices)
        for row in batch.invoices:
            # F2: only book rows that were actually collected at the bank.
            if (row.status or "Pending") not in self.COLLECTED_BATCH_ROW_STATUSES:
                continue

            # F3: idempotency guard — skip if a submitted Payment Entry already
            # references this invoice, so re-running does not duplicate the PE.
            if self._invoice_has_submitted_payment_entry(row.invoice):
                continue

            # #4900: a wrong booking that staff cancelled leaves the row Successful.
            verdict = verdicts[row.name]
            if verdict in (NOT_IN_FILE, DOUBTFUL):
                self._add_comment_without_failing(
                    bank_trans, why_not_booked(batch_name, row.invoice, verdict)
                )
                continue

            payment_entry = payment_entry_service.create_payment_entry_from_invoice(
                invoice_name=row.invoice,
                amount=Decimal(str(row.amount)),
                posting_date=bank_trans.date,
                reference_no=bank_trans.reference_number or batch_name,
                reference_date=bank_trans.date,
                mode_of_payment="SEPA Direct Debit",
                payment_type="Receive",
                bank_transaction_name=bank_trans.name,
                allow_draft_on_permission_failure=True,  # Graceful degradation
            )
            payment_entries.append(payment_entry)
            if verdict == NOT_CHECKED:
                not_checked.append(row.invoice)

        if not_checked:
            self._add_comment_without_failing(bank_trans, not_checked_message(batch_name, not_checked))
        return payment_entries

    def _invoice_has_submitted_payment_entry(self, invoice_name):
        """Return True if a submitted Payment Entry already references this invoice.

        Used as an idempotency guard so re-running batch reconciliation cannot book
        a second Payment Entry for an invoice that was already paid.
        """
        existing = frappe.get_all(
            "Payment Entry Reference",
            filters={
                "reference_doctype": "Sales Invoice",
                "reference_name": invoice_name,
                "docstatus": 1,
            },
            limit=1,
        )
        return bool(existing)

    def process_mollie_settlement(self, bank_trans, settlement_id, settlement_data):
        """
        Process a Mollie bulk settlement by breaking it down into individual payment entries.

        Workflow:
        1. Fetch all individual payments included in this settlement from Mollie API
        2. For each payment, find the matching Sales Invoice (via metadata/description)
        3. Create a Payment Entry linking that payment to its invoice
        4. Use clearing account workflow (not direct bank account)
        5. Calculate and record Mollie processing fees

        This creates the accounting entries that connect:
        - The bulk settlement deposit in your bank → Mollie Clearing Account
        - Individual payments in Clearing Account → Customer invoices
        - Processing fees as expenses
        """

        self._unread_payment_lists.discard(settlement_id)
        try:
            # Leftover drafts are checked FIRST, before the idempotency short-circuit
            # below, because the two states co-occur. The pre-fix code counted a DRAFT
            # Payment Entry as a success (it incremented total_reconciled), so
            # processed_count was non-zero and the fee Journal Entry was booked -- and
            # submitted, because the shipped fixtures grant Journal Entry submit to
            # System Manager while Payment Entry submit comes only from Accounts User.
            # A clerk in the ordinary "prepare but do not post" configuration therefore
            # left draft Payment Entries AND a submitted fee entry behind. Running this
            # after the short-circuit would return "already processed" for exactly that
            # state, leaving the drafts unnamed and dropping the deposit out of the
            # retry pool for good -- the outcome this guard exists to prevent.
            self._reject_leftover_draft_entries(settlement_id)

            # Settlement-level idempotency. A settlement is processed exactly once: if
            # its fee Journal Entry is already on the ledger, every Payment Entry that
            # was going to be booked was booked before it (they are submitted first),
            # and re-entering the loop can only re-book the fee entry. Which it would,
            # for the WRONG amount -- see the mollie_fees note below.
            existing_fee_entry = self._existing_settlement_fee_entry(settlement_id)
            if existing_fee_entry:
                return self._already_processed_result(settlement_id, existing_fee_entry)

            # Submit preconditions, deliberately checked BEFORE the first insert and
            # AFTER the idempotency short-circuit above. Before, because a settlement
            # that inserts half its Payment Entries and then throws leaves exactly the
            # invisible-draft mess these checks exist to prevent. After, because the
            # short-circuit posts nothing at all: a clerk re-running an already-complete
            # settlement would otherwise throw, and _record_settlement_failure would see
            # posted accounting and mark a perfectly healthy deposit Unreconciled --
            # which is permanent.
            self._require_submit_permission(*self.SETTLEMENT_SUBMIT_DOCTYPES)

            # Get payments for this settlement from Mollie API
            settlements_client = SettlementsClient()
            try:
                payments = settlements_client.get_payments_for_settlement(settlement_id)
            except Exception:
                self._unread_payment_lists.add(settlement_id)
                raise
            # Kept for the staff notice of a failed save (#4552): a payment booked earlier by the
            # webhook has no settlement stamp, so only its payment id finds its Payment Entry.
            self._settlement_payment_ids[settlement_id] = [p["id"] for p in payments if p.get("id")]

            processed_payments = []
            total_reconciled = Decimal("0")

            # Pre-fetch all invoice references to prevent N+1 queries
            invoice_refs = []
            for payment in payments:
                invoice_ref = self._extract_invoice_reference(payment)
                if invoice_ref:
                    invoice_refs.append(invoice_ref)

            # Batch fetch invoice data
            self._current_invoice_batch = self._batch_fetch_invoice_data(invoice_refs)

            for payment in payments:
                mollie_payment_id = payment.get("id")

                if not mollie_payment_id:
                    processed_payments.append(
                        {
                            "mollie_payment_id": "unknown",
                            "status": "error",
                            "error": "Missing Mollie payment ID",
                        }
                    )
                    continue

                # Check for duplicates
                if self._is_mollie_payment_processed(mollie_payment_id):
                    processed_payments.append(
                        {
                            "mollie_payment_id": mollie_payment_id,
                            "status": "duplicate",
                            "note": "Payment already processed",
                        }
                    )
                    continue

                # #2870 (maintainer ruling 2026-12-02, #2406 extended to settlements): staff
                # cancelled this payment's forward Payment Entry on purpose, so the settlement
                # does not book it again. The status is "unaccounted" BY DESIGN: it blocks the
                # whole settlement's payout leg and fee entry and leaves the Bank Transaction
                # Partly reconciled until staff book the payment by hand. The helper writes the
                # Error Log row and the staff alert (once per payment).
                if refuse_staff_cancelled_forward_payment(
                    mollie_payment_id,
                    self._safe_decimal(payment.get("amount", {}).get("value", 0)),
                    "the Mollie settlement",
                ):
                    processed_payments.append(
                        {
                            "mollie_payment_id": mollie_payment_id,
                            "status": "refused_staff_cancelled",
                            "error": f"Forward Payment Entry for {mollie_payment_id} was cancelled by "
                            "staff; not booked again. Book it by hand if it should be booked.",
                        }
                    )
                    continue

                try:
                    # Extract invoice reference from payment metadata or description
                    invoice_ref = self._extract_invoice_reference(payment)
                    payment_amount = self._safe_decimal(payment.get("amount", {}).get("value", 0))

                    if invoice_ref:
                        # Use batched invoice data if available, otherwise fetch individually
                        if (
                            hasattr(self, "_current_invoice_batch")
                            and invoice_ref in self._current_invoice_batch
                        ):
                            invoice_data = self._current_invoice_batch[invoice_ref]
                            invoice_amount = self._safe_decimal(invoice_data.grand_total)
                            invoice_docstatus = invoice_data.docstatus
                        elif frappe.db.exists("Sales Invoice", invoice_ref):
                            grand_total, invoice_docstatus = frappe.db.get_value(
                                "Sales Invoice", invoice_ref, ["grand_total", "docstatus"]
                            )
                            invoice_amount = self._safe_decimal(grand_total)
                        else:
                            processed_payments.append(
                                {
                                    "mollie_payment_id": mollie_payment_id,
                                    "invoice": invoice_ref,
                                    "amount": str(payment_amount),
                                    "status": "invoice_not_found",
                                    "error": f"Invoice {invoice_ref} not found",
                                }
                            )
                            continue

                        # Only a submitted invoice is payable (#2521, class of #856/#209).
                        # Checked BEFORE the amount: a draft's grand_total is not a
                        # payable amount, so an amount verdict against it names the wrong
                        # reason. Like invoice_not_found / amount_mismatch this is an
                        # expected per-payment outcome, reported in the result's details
                        # and left unaccounted (the settlement stays retryable), not an
                        # Error Log traceback.
                        if cint(invoice_docstatus) != 1:
                            processed_payments.append(
                                {
                                    "mollie_payment_id": mollie_payment_id,
                                    "invoice": invoice_ref,
                                    "amount": str(payment_amount),
                                    "status": "invoice_not_submitted",
                                    "docstatus": cint(invoice_docstatus),
                                    "error": f"Invoice {invoice_ref} is not submitted "
                                    f"(docstatus {cint(invoice_docstatus)}: "
                                    f"{'draft' if cint(invoice_docstatus) == 0 else 'cancelled'})",
                                }
                            )
                            continue

                        is_valid, match_type, difference = self._validate_transaction_amount(
                            payment_amount, invoice_amount, tolerance_percent=1.0
                        )

                        if not is_valid:
                            processed_payments.append(
                                {
                                    "mollie_payment_id": mollie_payment_id,
                                    "invoice": invoice_ref,
                                    "amount": str(payment_amount),
                                    "status": "amount_mismatch",
                                    "error": f"Payment amount €{payment_amount} doesn't match invoice €{invoice_amount} (diff: €{difference})",
                                }
                            )
                            continue

                        # Create payment entry for this specific Mollie payment
                        payment_entry = self._create_mollie_payment_entry(
                            bank_trans, invoice_ref, payment, settlement_data
                        )

                        # Mark as processed
                        self._mark_mollie_payment_processed(mollie_payment_id)

                        processed_payments.append(
                            {
                                "mollie_payment_id": mollie_payment_id,
                                "invoice": invoice_ref,
                                "amount": str(payment_amount),
                                "payment_entry": payment_entry.name,
                                "status": "success",
                                "match_type": match_type,
                            }
                        )

                        total_reconciled += payment_amount

                    else:
                        processed_payments.append(
                            {
                                "mollie_payment_id": mollie_payment_id,
                                "invoice": None,
                                "amount": str(payment_amount),
                                "status": "no_invoice_match",
                                "note": f"Could not match payment to invoice. Searched for: {invoice_ref or 'no reference found'}",
                            }
                        )

                except frappe.ValidationError as ve:
                    reraise_if_run_must_stop(ve)
                    processed_payments.append(
                        {
                            "mollie_payment_id": mollie_payment_id,
                            "status": "validation_error",
                            "error": str(ve),
                        }
                    )
                    # This Error Log row is the ONLY record of the failure: the entry
                    # appended to `processed_payments` is returned, summarised into a
                    # comment and then discarded, so without the stack frame there is
                    # nothing that says where the payment broke.
                    _log_error_with_traceback(
                        "Mollie Payment Validation",
                        f"Validation error processing Mollie payment {mollie_payment_id}: {str(ve)}",
                    )

                except NON_RESUMABLE_DB_ERRORS:
                    raise
                except Exception as e:
                    reraise_if_run_must_stop(e)
                    processed_payments.append(
                        {"mollie_payment_id": mollie_payment_id, "status": "error", "error": str(e)}
                    )
                    _log_error_with_traceback(
                        "Mollie Payment Processing",
                        f"Unexpected error processing Mollie payment {mollie_payment_id}: {str(e)}",
                    )

            # Handle Mollie fees by creating clearing account entries.
            #
            # The fee is read from the settlement, never derived from what reconciled.
            # `total_reconciled` counts only the payments THIS run matched to an invoice,
            # and deriving a fee from it is wrong in both directions: on a partial run the
            # value of every unmatched payment is indistinguishable from a Mollie charge
            # (1 of 2 matched, 30.00 reconciled against a 48.50 payout, 18.50 expensed as
            # fees), and on a run that completes a settlement an earlier run started the
            # payments the earlier run booked come back as `duplicate` and drop out of it
            # entirely. See `_settlement_stated_fee` for why the payments cannot be summed
            # instead.
            settlement_amount = self._safe_decimal(settlement_data.get("amount", {}).get("value", 0))
            stated_fee = self._settlement_stated_fee(settlement_data)
            processed_count = len([p for p in processed_payments if p["status"] == "success"])

            # Every payment must be accounted for -- booked by this run (`success`) or by
            # an earlier one (`duplicate`) -- before the settlement can be closed out.
            # Booking the fee entry any earlier is not merely an amount error: that entry
            # IS the settlement-level idempotency key (`_existing_settlement_fee_entry`),
            # so one written while payments are still unmatched short-circuits every
            # later run, and those payments can then never be booked at all.
            unaccounted = [p for p in processed_payments if p["status"] not in ("success", "duplicate")]
            fully_reconciled = bool(payments) and not unaccounted
            bookable = fully_reconciled and stated_fee is not None
            mollie_fees = stated_fee if bookable else Decimal("0")

            # The payout leg goes FIRST and the fee entry LAST, and the order is not
            # arbitrary: the FEE entry is the settlement-level idempotency key
            # (`_existing_settlement_fee_entry` -> `_already_processed_result`) and the
            # payout leg deliberately is NOT, because the two guards are now told apart by
            # `voucher_type`. So whichever is written last is the one whose failure is
            # recoverable, and the key must be written last of all.
            #
            # MEASURED, both directions, with the fee first:
            #   run 1 (payout leg fails) -> fee=1 payout=0, returns False
            #   run 2 (misconfiguration fixed) -> short-circuits on run 1's fee entry,
            #        returns TRUE, deposit marked Reconciled, allocated_amount=0.00,
            #        27.50 stranded in clearing -- verbatim the #508 symptom, permanently
            # With the payout first, a failure in EITHER leg recovers fully on the next
            # run. An earlier version of this comment argued the opposite, reasoning from
            # the pre-fix world in which the payout leg was still a short-circuit key.
            # See `test_a_failed_payout_leg_does_not_close_out_the_settlement`.
            #
            # Gated on `fully_reconciled`: closing out the payout while payments are still
            # unmatched declares the settlement finished.
            if fully_reconciled:
                self._book_settlement_payout(bank_trans, settlement_data)

            if bookable and abs(mollie_fees) > Decimal("0.01"):
                self._create_mollie_fee_entry(bank_trans, mollie_fees, settlement_data)

            if fully_reconciled:
                self._allocate_single_account_settlement(bank_trans, settlement_id, payments)

            return {
                "type": "mollie_settlement",
                "settlement_id": settlement_id,
                "total_payments": len(payments),
                "processed_count": processed_count,
                "failed_count": len([p for p in processed_payments if p["status"] == "error"]),
                "unmatched_count": len([p for p in processed_payments if p["status"] == "no_invoice_match"]),
                "unaccounted_count": len(unaccounted),
                # Whether the deposit may be closed out: see the caller, which leaves a
                # partly-allocated settlement in the retry pool instead of Reconciled.
                "fully_reconciled": fully_reconciled,
                # False when the settlement payload carries no costs, i.e. no fee entry
                # was booked because Mollie did not say what it charged.
                "fee_stated": stated_fee is not None,
                "total_reconciled": str(total_reconciled),
                "settlement_amount": str(settlement_amount),
                "mollie_fees": str(mollie_fees),
                "details": processed_payments,
            }

        except Exception as e:
            frappe.log_error(f"Error processing Mollie settlement {settlement_id}: {str(e)}")
            raise

    def _already_processed_result(self, settlement_id, fee_entry_name):
        """Result shape for a settlement the idempotency guard short-circuited.

        Same keys as the full result so the caller's summary comment still renders;
        the counts are 0 because this run posted nothing.
        """
        frappe.logger().info(
            f"Mollie settlement {settlement_id} already processed "
            f"(fee Journal Entry {fee_entry_name}); skipping re-processing"
        )
        return {
            "type": "mollie_settlement",
            "settlement_id": settlement_id,
            "total_payments": 0,
            "processed_count": 0,
            "failed_count": 0,
            "unmatched_count": 0,
            "unaccounted_count": 0,
            "total_reconciled": "0",
            "settlement_amount": "0",
            "mollie_fees": "0",
            # The fee entry whose existence got us here IS the statement.
            "fee_stated": True,
            # Complete by definition: the fee entry is only booked once every payment
            # in the settlement is accounted for.
            "fully_reconciled": True,
            "already_processed": True,
            "fee_journal_entry": fee_entry_name,
            "details": [],
        }

    def _extract_invoice_reference(self, payment):
        """Extract invoice reference from Mollie payment"""

        # Check metadata first
        metadata = payment.get("metadata", {})
        if metadata.get("invoice_id"):
            return metadata["invoice_id"]

        # Check description for invoice patterns (guard against a NULL description)
        description = payment.get("description") or ""
        import re

        # Look for invoice patterns like "SI-2024-001" or "Invoice: SI-2024-001"
        patterns = [
            r"\b(SI-\d{4}-\d{3,4})\b",
            r"\b(ACC-INV-\d{4}-\d{3,4})\b",
            r"Invoice:?\s*([A-Z0-9-]+)",
            r"\b([A-Z]{2,3}-\d{4}-\d{3,4})\b",
        ]

        for pattern in patterns:
            match = re.search(pattern, description, re.IGNORECASE)
            if match:
                return match.group(1)

        return None

    def _create_mollie_payment_entry(self, bank_trans, invoice_name, mollie_payment, settlement_data):
        """
        Create payment entry for an individual Mollie payment within a settlement.

        Uses clearing account workflow:
        - paid_from: Mollie Clearing Account (not bank - settlement already deposited there)
        - paid_to: Customer receivable account (invoice payment)

        This is reconciliation accounting, not real-time payment processing.
        The actual payment was already recorded when it arrived via webhook.
        This creates the accounting link between the settlement and the invoice.
        """

        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        # Second line of defence for a direct caller: refuse BEFORE the insert rather
        # than insert-and-skip-the-submit. `process_mollie_settlement` already checks
        # this once per settlement, which is where the refusal belongs (it happens
        # before ANY of the settlement's entries exist); this only guarantees that no
        # caller can leave a draft behind.
        self._require_submit_permission("Payment Entry")

        # Get the invoice
        invoice = frappe.get_doc("Sales Invoice", invoice_name)
        payment_amount = self._safe_decimal(mollie_payment.get("amount", {}).get("value", 0))

        # Create payment entry via clearing account
        payment_entry = get_payment_entry(dt="Sales Invoice", dn=invoice.name, party_amount=payment_amount)

        # Set payment details
        payment_entry.posting_date = bank_trans.date
        payment_entry.reference_no = mollie_payment.get("id")
        payment_entry.reference_date = bank_trans.date
        payment_entry.mode_of_payment = "Mollie"

        # Route the received funds through the Mollie clearing account instead of
        # the physical bank account (the settlement already landed in clearing).
        # For a "Receive" Payment Entry the party/receivable account is `paid_from`
        # (it must stay equal to the invoice's debtor account) and the asset the
        # money is received INTO is `paid_to`. Overriding `paid_from` corrupted the
        # party account and made ERPNext reject every settlement payment entry with
        # "... is associated with Debtors, but Party Account is <clearing>"; set
        # `paid_to` so the clearing account is the destination, as intended.
        try:
            payment_entry.paid_to = self.config.get_clearing_account()
        except frappe.ValidationError:
            pass  # Use default if clearing account not configured

        # Add custom fields for tracking
        payment_entry.custom_mollie_payment_id = mollie_payment.get("id")
        payment_entry.custom_mollie_settlement_id = settlement_data.get("id")
        payment_entry.custom_bank_transaction = bank_trans.name

        # Validate and save. The submit is unconditional: the permission was checked
        # above, and a Payment Entry left at docstatus 0 is invisible to
        # `_is_mollie_payment_processed` and `_settlement_has_posted_accounting`.
        # Atomic, because the permission check cannot cover a submit that fails at
        # DOCUMENT level -- see `_insert_and_submit`.
        self._insert_and_submit(payment_entry)

        return payment_entry

    def _settlement_stated_fee(self, settlement_data):
        """What Mollie says it charged for this settlement, or None if it did not say.

        Read from ``periods[<year>][<month>].costs[*].amountNet`` -- Mollie's own figure.
        Deliberately NOT derived by summing the settlement's payments and subtracting the
        payout, which is what this code used to do by way of ``total_reconciled``:

        * ``sum(payments) - payout`` is ``fees + refunds + chargebacks``. Refunds and
          chargebacks are separate endpoints (``list_settlement_refunds`` /
          ``list_settlement_chargebacks``) and never appear in
          ``get_payments_for_settlement``, so a settlement carrying one refund would book
          the refund as a processing fee -- the same fabrication the completeness gate
          below exists to stop, with different arithmetic underneath it.
        * a payment's ``amount`` is in the payment's own currency, while the payout is in
          the settlement's. ``list_settlement_reconciliation`` and
          ``settlement_bank_transaction_processor`` both read ``settlementAmount`` for
          exactly that reason.
        * those two siblings do compute ``payments - refunds - chargebacks``, which takes
          three more fetches, each of which can fail. There is no such failure mode in
          reading a number the payload already carries.

        Returns ``None`` -- distinct from ``Decimal("0")``, which is a real answer -- when
        the payload carries no costs at all, so the caller can decline to book rather than
        book a guess. The walk does not assume a nesting depth: the API nests periods by
        year and then by month, while this app's ``Settlement`` model assumes a single
        level, and this has never been exercised against a real settlement payload.
        """
        found = False
        total = Decimal("0")

        def walk(node):
            nonlocal found, total
            if not isinstance(node, dict):
                return
            for item in node.get("costs") or []:
                net = (item or {}).get("amountNet") or {}
                if "value" in net:
                    found = True
                    total += self._safe_decimal(net["value"], "settlement cost")
            for value in node.values():
                walk(value)

        walk(settlement_data.get("periods") or {})
        return total if found else None

    def _create_mollie_fee_entry(self, bank_trans, fee_amount, settlement_data):
        """Create journal entry for Mollie fees"""

        fee_amount_decimal = self._safe_decimal(fee_amount)
        if abs(fee_amount_decimal) < Decimal("0.01"):
            return None

        # As in `_create_mollie_payment_entry`: refuse before inserting. An
        # unsubmitted fee Journal Entry defeats `_existing_settlement_fee_entry`, the
        # settlement-level idempotency key.
        self._require_submit_permission("Journal Entry")

        import erpnext
        from frappe import get_doc

        # Check if Mollie accounts are configured
        try:
            mollie_clearing_account = self.config.get_clearing_account()
        except frappe.ValidationError:
            _log_error_with_traceback(
                "Mollie Fee Processing", "Cannot create Mollie fee entry - clearing account not configured"
            )
            return None

        # Journal Entry.company is mandatory; derive it from the clearing account's
        # company so the fee entry validates (the GL accounts in `accounts` all
        # belong to this company). Without this the entry fails "Company is
        # mandatory" whenever settlement fees are booked.
        company = frappe.db.get_value("Account", mollie_clearing_account, "company")

        # The fees account is a P&L account, for which ERPNext requires a cost
        # center on the row (it is NOT auto-filled from the company default during
        # Journal Entry validation). Stamp every row with the company default cost
        # center so the fee entry validates instead of throwing "Cost Center is
        # required for 'Profit and Loss' account ...".
        default_cost_center = erpnext.get_default_cost_center(company)

        # A fee is a COST: it debits the expense account and credits clearing.
        #
        # This app states the clearing convention in words in two places --
        # `donation_journal_entry_creator`: "Debit: Mollie Clearing Account (asset
        # increases - we received money)", and `donation_refund_journal_entry_creator`:
        # "Credit: Mollie Clearing Account (money leaves the clearing account)". A Mollie
        # fee is money that leaves: Mollie keeps it out of the payout.
        #
        # It follows from the surrounding entries too. `_create_mollie_payment_entry` sets
        # `paid_to = clearing`, so every matched payment DEBITS clearing by its gross;
        # with the deposit crediting clearing by the payout, the residual left in clearing
        # is a debit equal to the fee, and clearing has to be CREDITED to clear it. This
        # used to debit clearing a second time and credit the expense account, so clearing
        # drifted by twice the fee per settlement while the fees account accumulated a
        # credit balance (#501). Both directions were pinned by tests that asserted the
        # behaviour without asking whether it was right.
        #
        # A negative fee is Mollie crediting a charge back -- money arriving -- and is the
        # exact mirror.
        fee_leg = float(abs(fee_amount_decimal))
        fee_is_a_cost = fee_amount_decimal > 0
        accounts = [
            {
                "account": mollie_clearing_account,
                "cost_center": default_cost_center,
                "debit_in_account_currency": 0 if fee_is_a_cost else fee_leg,
                "credit_in_account_currency": fee_leg if fee_is_a_cost else 0,
            },
            {
                "account": self._get_payment_processing_fees_account(),
                "cost_center": default_cost_center,
                "debit_in_account_currency": fee_leg if fee_is_a_cost else 0,
                "credit_in_account_currency": 0 if fee_is_a_cost else fee_leg,
            },
        ]

        journal_entry = get_doc(
            {
                "doctype": "Journal Entry",
                "company": company,
                "posting_date": bank_trans.date,
                "voucher_type": "Journal Entry",
                "user_remark": f"Mollie settlement fees - Settlement {settlement_data.get('id')}",
                # Queryable settlement id, not just the free-text remark above: this is
                # the key the settlement-level idempotency guard and the posted-accounting
                # discriminator both read.
                "custom_mollie_settlement_id": settlement_data.get("id"),
                "accounts": accounts,
            }
        )

        # Atomic for the same reason as the Payment Entry: an unsubmitted fee entry
        # defeats `_existing_settlement_fee_entry`, the settlement-level idempotency
        # key, so a draft left here would let the next run book the fees again.
        self._insert_and_submit(journal_entry)

        return journal_entry

    def _book_settlement_payout(self, bank_trans, settlement_data):
        """Book the payout leg AND allocate the deposit to it.

        Named for both halves because it does both: a name saying only "create entry"
        hid the fact that it mutates the caller's ``bank_trans.payment_entries``.

        This is the FIRST of the three legs ``process_mollie_settlement``'s docstring
        names -- "The bulk settlement deposit in your bank -> Mollie Clearing Account" --
        and it was never implemented (#508). Without it clearing accumulates a debit
        balance of gross-minus-fees on every settlement and the physical bank account
        never records the payout through this path at all.

        Direction follows the same convention the fee entry documents: the matched
        payments DEBIT clearing by their gross, the fee CREDITS it by what Mollie kept,
        and the payout CREDITS it by what Mollie actually sent -- leaving clearing at
        zero, which is the property worth asserting about a settled settlement.

        The amount is the BANK's figure (``bank_trans.deposit``), not the settlement's
        stated ``amount``. The bank statement is the authority for what arrived in the
        bank, and the matcher admits a settlement within a tolerance (0.1%), so the two
        can differ. Booking the bank's number keeps the physical bank account equal to
        what the statement says and leaves any difference as a residual in the clearing
        BALANCE, instead of absorbing it into a leg that claims to be the payout. Using
        the settlement's stated amount would be strictly worse: it would put a number
        the bank never received into the one account that must reconcile to a statement.

        Note what this does NOT do: nothing announces that residual. It is visible in
        the clearing account's balance and nowhere else -- no comment, no Error Log, no
        status flag -- so at the matcher's tolerance ceiling a difference can sit in
        clearing unremarked. Surfacing it is worth doing and is not done here.
        """
        # `<=`, not `abs(...) <`: the debit/credit direction below is FIXED, so a negative
        # deposit would post a debit to the bank for the positive amount -- the wrong
        # direction -- rather than refusing. Its sibling `_create_mollie_fee_entry` pairs
        # `abs()` with an explicit `fee_is_a_cost` flag so a negative value mirrors; there
        # is no such mirror here, and a negative payout is not a real state
        # (`match_mollie_settlement` never matches a non-positive deposit).
        payout = self._safe_decimal(bank_trans.deposit)
        if payout <= Decimal("0.01"):
            return None

        # A re-run must REPAIR the allocation, not just skip the booking. A first run
        # can insert and submit the payout leg and then die before the caller's
        # `bank_trans.save()` persists the child row -- the entry is on the ledger and the
        # deposit is left unallocated. Returning early on the idempotency key alone left
        # that state permanent, because nothing else ever appends the row.
        existing_payout = self._existing_settlement_payout_entry(settlement_data.get("id"))
        if existing_payout:
            self._ensure_deposit_allocated(bank_trans, existing_payout, float(payout))
            return None

        import erpnext
        from frappe import get_doc

        try:
            clearing_account = self.config.get_clearing_account()
            bank_account = self.config.get_bank_account_gl()
        except frappe.ValidationError:
            _log_error_with_traceback(
                "Mollie Settlement Bank Leg",
                "Cannot book the settlement payout - clearing or bank account not configured",
            )
            return None

        # One account configured as both sides needs no payout leg, and this is NOT a
        # misconfiguration: with no intermediate account there is nothing to drain.
        # `_create_mollie_payment_entry` sets `paid_to = clearing`, so the payments land
        # directly in the bank account and the fee reduces it, leaving exactly the
        # deposit -- measured, and asserted by
        # `test_one_account_configured_as_both_sides_needs_no_payout_leg`. A transfer
        # from an account to itself would post two rows that cancel.
        #
        # Deliberately NOT logged. veg11 is in this configuration today, so an Error Log
        # row here would fire on every settlement to report a ledger that is already
        # correct.
        if clearing_account == bank_account:
            return None

        # As in `_create_mollie_fee_entry`: refuse before inserting, because an
        # unsubmitted entry is invisible to every `docstatus: 1` guard here.
        self._require_submit_permission("Journal Entry")

        company = frappe.db.get_value("Account", clearing_account, "company")
        default_cost_center = erpnext.get_default_cost_center(company)

        leg = float(payout)
        journal_entry = get_doc(
            {
                "doctype": "Journal Entry",
                "company": company,
                "posting_date": bank_trans.date,
                # "Bank Entry", not "Journal Entry": this is what distinguishes the
                # payout leg from the fee entry, which carries the same settlement id.
                # `_existing_settlement_fee_entry` filters on the fee entry's own
                # voucher_type for exactly that reason -- without the distinction this
                # entry would silently become the fee entry's idempotency key.
                "voucher_type": self.SETTLEMENT_PAYOUT_VOUCHER_TYPE,
                # ERPNext makes Reference No / Reference Date MANDATORY for a Bank
                # Entry (Journal Entry.validate_reference_doc -> "Reference No &
                # Reference Date is required for Bank Entry"). The bank statement line
                # is the natural reference: it is the record of the payout arriving.
                "cheque_no": bank_trans.reference_number or settlement_data.get("id"),
                "cheque_date": bank_trans.date,
                "user_remark": f"Mollie settlement payout - Settlement {settlement_data.get('id')}",
                "custom_mollie_settlement_id": settlement_data.get("id"),
                "accounts": [
                    {
                        "account": bank_account,
                        "cost_center": default_cost_center,
                        "debit_in_account_currency": leg,
                        "credit_in_account_currency": 0,
                    },
                    {
                        "account": clearing_account,
                        "cost_center": default_cost_center,
                        "debit_in_account_currency": 0,
                        "credit_in_account_currency": leg,
                    },
                ],
            }
        )

        self._insert_and_submit(journal_entry)

        # Stamp the clearance date ourselves, because ERPNext will not. Its
        # `clear_linked_payment_entry` is reached only from `allocate_payment_entries`,
        # which skips any row already carrying a non-zero `allocated_amount`; and even
        # with a zero row, `get_clearance_details`' `should_clear` only clears a voucher
        # whose OTHER bank accounts are fully allocated -- and this voucher's other leg is
        # the clearing account, which is itself `account_type = "Bank"`. A Bank-to-Bank
        # transfer is a shape ERPNext never auto-clears, so without this the payout sits
        # on the Bank Reconciliation Statement as an outstanding item forever while the
        # Bank Transaction reads Reconciled -- two ERPNext views disagreeing, which is the
        # class of disagreement #508 was filed about.
        frappe.db.set_value("Journal Entry", journal_entry.name, "clearance_date", bank_trans.date)

        self._ensure_deposit_allocated(bank_trans, journal_entry.name, leg)

        return journal_entry

    def _allocate_single_account_settlement(self, bank_trans, settlement_id, payments):
        """Link the settlement's vouchers to the deposit when clearing == bank (#4460).

        With one account on both sides there is no payout leg (`_book_settlement_payout`
        returns early, correctly), so nothing was ever linked and a SUBMITTED deposit kept
        ERPNext's ``Unreconciled`` / ``allocated_amount = 0``, which the summary reads as
        unmatched forever. No single voucher equals the deposit: the gross Payment Entries
        debit the account and the fee Journal Entry credits it, and only together do they
        net to what the bank received. So every voucher is linked with its SIGNED effect on
        the account (maintainer ruling 2026-12-19, option A): the fee entry as a negative
        allocation.

        All or nothing. An explicit non-zero ``allocated_amount`` bypasses ERPNext's own
        over-allocation check, so this guards itself: it links only when every payment of the
        settlement resolves to a submitted Payment Entry that lands in the account (booked by
        this run OR earlier by the webhook, hence resolved by payment id), no voucher is
        already held by another Bank Transaction, and the signed total equals the deposit.
        Otherwise nothing is linked and the row stays Unreconciled for manual review.

        Two-account configurations are untouched: their payout leg is the link.
        """
        if not settlement_id or not payments:
            return
        try:
            clearing_account = self.config.get_clearing_account()
            bank_account = self.config.get_bank_account_gl()
        except frappe.ValidationError:
            return
        if clearing_account != bank_account:
            return

        vouchers = self._single_account_settlement_vouchers(settlement_id, payments, bank_account)
        if vouchers is None:
            reason = "a payment of the settlement has no submitted Payment Entry in the bank account"
        elif flt(sum(amount for _doctype, _name, amount in vouchers), 2) != flt(bank_trans.deposit, 2):
            reason = "the settlement's vouchers do not net to the deposit"
        elif self._vouchers_held_by_another_bank_transaction(bank_trans, vouchers):
            reason = "a voucher is already allocated to another Bank Transaction"
        else:
            for doctype, name, amount in vouchers:
                self._ensure_deposit_allocated(bank_trans, name, amount, doctype)
            return
        # Not linking is silent otherwise: the row is marked processed yet stays Unreconciled.
        self._add_comment_without_failing(
            bank_trans,
            f"Mollie settlement {settlement_id}: vouchers not linked to this Bank Transaction "
            f"({reason}); needs manual review.",
        )

    @staticmethod
    def _submitted_payment_entry_for_payment(payment_id, fields, paid_to=None):
        """The submitted Receive Payment Entry booked for a Mollie payment id (booked by this run OR
        earlier by the webhook, so resolved by payment id, not by settlement id), or None.

        The one resolution shared by the single-account linker (#4460, with ``paid_to``) and the
        staff notice for a failed settlement save (#4552, any account)."""
        filters = {"custom_mollie_payment_id": payment_id, "docstatus": 1, "payment_type": "Receive"}
        if paid_to:
            filters["paid_to"] = paid_to
        return frappe.db.get_value("Payment Entry", filters, fields, as_dict=True)

    def _single_account_settlement_vouchers(self, settlement_id, payments, bank_account):
        """``[(doctype, name, signed effect on bank_account)]`` or None if any payment is unresolved."""
        vouchers = []
        seen = set()
        for payment in payments:
            payment_entry = self._submitted_payment_entry_for_payment(
                payment.get("id"), ["name", "received_amount"], paid_to=bank_account
            )
            if not payment_entry:
                return None
            if payment_entry.name not in seen:
                seen.add(payment_entry.name)
                vouchers.append(("Payment Entry", payment_entry.name, flt(payment_entry.received_amount)))

        for name in frappe.get_all(
            "Journal Entry",
            filters={
                "custom_mollie_settlement_id": settlement_id,
                "voucher_type": self.SETTLEMENT_FEE_VOUCHER_TYPE,
                "docstatus": 1,
            },
            pluck="name",
            order_by="name",
        ):
            rows = frappe.get_all(
                "Journal Entry Account",
                filters={"parent": name, "account": bank_account},
                fields=["debit", "credit"],
            )
            vouchers.append(("Journal Entry", name, sum(flt(r.debit) - flt(r.credit) for r in rows)))
        return vouchers

    @staticmethod
    def _vouchers_held_by_another_bank_transaction(bank_trans, vouchers):
        """True when a submitted OTHER Bank Transaction already holds any of the vouchers."""
        for doctype, name, _amount in vouchers:
            held = frappe.db.sql(
                """
                SELECT bt.name FROM `tabBank Transaction Payments` btp
                JOIN `tabBank Transaction` bt ON bt.name = btp.parent
                WHERE btp.payment_document = %s AND btp.payment_entry = %s
                    AND bt.docstatus = 1 AND bt.name != %s
                LIMIT 1
                """,
                (doctype, name, bank_trans.name),
            )
            if held:
                return True
        return False

    def _allocate_submitted_payment_entries(self, bank_trans, payment_entries):
        """Link each SUBMITTED Payment Entry into ``bank_trans.payment_entries`` (#521).

        Thin wrapper: the SEPA reconciliation writers (#3713) call the module-level
        ``allocate_submitted_payment_entries`` directly, so there is one implementation.
        """
        allocate_submitted_payment_entries(bank_trans, payment_entries)

    def _ensure_deposit_allocated(
        self, bank_trans, journal_entry_name, amount, payment_document="Journal Entry"
    ):
        """Allocate the deposit to its payout leg, idempotently (see ``ensure_deposit_allocated``)."""
        ensure_deposit_allocated(bank_trans, journal_entry_name, amount, payment_document)

    def _get_payment_processing_fees_account(self):
        """Get configured payment processing fees account"""

        # Check if configured in Mollie Settings
        # Check if configured in Mollie Settings (use optional getter)
        fees_account = self.config.get_fees_account_optional()
        if fees_account:
            return fees_account

        # Try to find a suitable account by name patterns
        fee_account_patterns = [
            "Payment Processing Fees",
            "Transaction Fees",
            "Banking Fees",
            "Financial Service Charges",
        ]

        for pattern in fee_account_patterns:
            account = frappe.db.get_value("Account", {"account_name": ["like", f"%{pattern}%"]}, "name")
            if account:
                return account

        frappe.throw(
            _(
                "No suitable account found for payment processing fees. Please configure payment_processing_fees_account in Mollie Settings."
            )
        )

    def _safe_decimal(self, value, description="amount"):
        """Safely convert *value* to ``Decimal``.

        Thin delegator to the shared :func:`safe_decimal` helper. The coercion
        rules (currency-symbol stripping, None/int/float/Decimal handling,
        garbage -> ``Decimal("0")``) are identical to the previous inline
        implementation, so the returned value is unchanged for every input.

        Intentional behavior change: the previous implementation wrote a
        ``frappe.log_error`` on the unexpected-type / unparseable branches. That
        log is deliberately dropped here — an Error Log on every unparseable
        decimal is operational noise, and the return value is identical, so no
        downstream behavior depends on it. ``description`` is retained for call
        signature compatibility but no longer used.
        """
        return safe_decimal(value)

    def _is_mollie_payment_processed(self, mollie_payment_id):
        """Check if Mollie payment has already been processed"""
        if mollie_payment_id in self._processed_mollie_payments:
            return True

        # Check database for existing payment entries with this Mollie payment ID
        existing = frappe.db.exists(
            "Payment Entry", {"custom_mollie_payment_id": mollie_payment_id, "docstatus": 1}
        )

        if existing or self._has_booked_donation_entry(mollie_payment_id):
            self._processed_mollie_payments.add(mollie_payment_id)
            return True

        return False

    @staticmethod
    def _has_booked_donation_entry(mollie_payment_id):
        """A donation is booked as a Journal Entry (Dr clearing / Cr income) keyed by the
        payment id in `cheque_no`, never as a Payment Entry, so the Payment Entry lookup above
        cannot see it (#4008). Maintainer ruling 2026-12-07: a SUBMITTED entry whose `cheque_no`
        EQUALS the payment id accounts for that payment, with no new field.

        Equality is compared in Python: the column collation is case- and trailing-space
        insensitive, so SQL equality alone is not exact. It is not a prefix/LIKE match either:
        a reversal reference is `<id>_<type>_<id>` and must not read as the payment it reverses.

        Scoped, like the Payment Entry stamp, to an entry that DEBITS the clearing account,
        the leg the settlement's payout (Dr bank / Cr clearing) closes. A bank reconciliation
        voucher (Dr bank / Cr income) carries the same id in `cheque_no`; counting it would
        book the money twice. No configured clearing account means no match."""
        from verenigingen.verenigingen_payments.utils.mollie_idempotency_key import (
            get_mollie_clearing_account_or_none,
        )

        clearing = get_mollie_clearing_account_or_none()
        if not clearing:
            return False
        names = [
            row.name
            for row in frappe.get_all(
                "Journal Entry",
                filters={"cheque_no": mollie_payment_id, "docstatus": 1},
                fields=["name", "cheque_no"],
            )
            if row.cheque_no == mollie_payment_id
        ]
        return bool(names) and bool(
            frappe.db.exists(
                "Journal Entry Account",
                {
                    "parenttype": "Journal Entry",
                    "parent": ["in", names],
                    "account": clearing,
                    "debit_in_account_currency": [">", 0],
                },
            )
        )

    def _mark_mollie_payment_processed(self, mollie_payment_id):
        """Mark Mollie payment as processed"""
        self._processed_mollie_payments.add(mollie_payment_id)

    def _validate_transaction_amount(self, transaction_amount, expected_amount, tolerance_percent=1.0):
        """Validate transaction amounts with proper decimal precision"""
        try:
            trans_decimal = self._safe_decimal(transaction_amount, "transaction amount")
            expected_decimal = self._safe_decimal(expected_amount, "expected amount")

            if trans_decimal == expected_decimal:
                return True, "exact_match", Decimal("0")

            difference = abs(trans_decimal - expected_decimal)
            tolerance = expected_decimal * Decimal(str(tolerance_percent / 100))

            if difference <= tolerance:
                return True, "within_tolerance", difference
            else:
                return False, "outside_tolerance", difference

        except Exception as e:
            reraise_if_run_must_stop(e)
            frappe.log_error(f"Error validating transaction amounts: {str(e)}")
            return False, "validation_error", Decimal("0")


@frappe.whitelist()
@standard_api(operation_type=OperationType.FINANCIAL)
@require_sepa_permission(SEPAPermissionLevel.CREATE, SEPAOperation.BATCH_VALIDATE)
def process_sepa_return_file(file_content=None, file_type="pain.002", file_url=None):
    """Process SEPA return/status file from bank.

    The bank file arrives either as raw ``file_content`` or, from the Direct Debit Batch
    dialog, as ``file_url`` (an Attach control yields the uploaded File's URL, never its
    content, #3031). A ``file_url`` is resolved through its File document, never opened as
    a path. A file that is not a parseable pain.002 document is refused, not reported as
    "0 of 0 returns".
    """

    PaymentReconciliationManager()

    if file_url:
        file_content = _read_uploaded_return_file(file_url)
    if file_content is None:
        frappe.throw(_("No return file was provided"))

    if file_type == "pain.002":
        # Parse pain.002 status report
        return_data = parse_pain002_file(file_content, strict=True)
    else:
        # Parse other formats (MT940, CAMT, etc.)
        frappe.throw(_("File type {0} not yet supported").format(file_type))

    processed_count = 0
    dunning_failed = 0

    for return_item in return_data:
        if return_item["status"] == "Rejected":
            # Handle rejection
            rejection = handle_payment_rejection(
                return_item["end_to_end_id"],
                return_item["reason_code"],
                return_item["reason_text"],
                file_key=hashlib.sha256(str(file_content).encode("utf-8")).hexdigest()[:16],
            )
            processed_count += 1
            # None unless dunning ran and failed.
            dunning_failed += 1 if rejection and rejection.get("dunning_failed") else 0

        elif return_item["status"] == "Accepted":
            # Mark as successfully processed
            mark_payment_successful(return_item["end_to_end_id"])
            processed_count += 1

    summary = {"processed": processed_count, "total": len(return_data)}
    if dunning_failed:
        from verenigingen.services.billing.sepa_return_dunning_service import dunning_failed_message

        summary["dunning_failed"] = dunning_failed
        summary["message"] = dunning_failed_message(dunning_failed)
    return summary


def _read_uploaded_return_file(file_url):
    """Return the content of an uploaded File the caller may read, resolved by its File doc.

    The URL is only a lookup key into ``tabFile``: no caller-supplied path is ever opened.
    An unknown URL, a File the caller may not read and a File that is not a local upload
    are refused with the SAME exception and message.

    The lookup is a permission-filtered ``get_list``, so an unknown and a forbidden URL both
    stop after the same single query (equal query count, #3031 review N1). File's
    ``permission_query_conditions`` mirrors ``File.has_permission`` (owner, public, shares,
    readable attachment doctype); the one residual difference is a record-level hook on the
    attached doctype, so a surviving row is re-checked with ``has_permission`` and refused if
    that disagrees. Only that last case costs extra queries.
    """
    refusal = _("Return file not found or not accessible")
    rows = frappe.get_list("File", filters={"file_url": str(file_url)}, pluck="name", limit_page_length=0)
    for name in rows:
        file_doc = frappe.get_doc("File", name)
        # a remote (http...) url has no local content to read
        if not (file_doc.file_url or "").startswith(("/files/", "/private/files/")):
            continue
        if not frappe.has_permission("File", "read", doc=file_doc):
            continue
        try:
            return file_doc.get_content()
        except (OSError, frappe.DoesNotExistError):
            continue
    frappe.throw(refusal, frappe.PermissionError)


def parse_pain002_file(file_content, strict=False):
    """Parse a pain.002 (Customer Payment Status Report) XML file.

    Extracts per-transaction status from the OrgnlPmtInfAndSts/TxInfAndSts blocks
    and maps the ISO 20022 transaction-status codes to the internal
    Rejected/Accepted/Pending vocabulary used by process_sepa_return_file.

    Returns:
        list[dict]: one entry per transaction with keys
            end_to_end_id, status (Rejected|Accepted|Pending),
            reason_code, reason_text, raw_status.
        Returns an empty list when the document contains no transaction blocks
        (so callers can iterate safely instead of crashing on None).
    """
    from verenigingen.utils.secure_xml import (
        MAX_SEPA_RETURN_SIZE_BYTES,
        XMLSecurityError,
        XMLSizeError,
        parse_xml_safely,
    )

    def localname(tag):
        # Strip the namespace prefix ({urn:...}TxSts -> TxSts) so the parser is
        # namespace-version agnostic (pain.002.001.03 / .10 / etc.).
        return tag.rsplit("}", 1)[-1]

    def find_descendant_text(element, name):
        for child in element.iter():
            if localname(child.tag) == name and child.text:
                return child.text.strip()
        return None

    def find_reason_code(element):
        # Scope the reason code to StsRsnInf/Rsn/Cd rather than the first <Cd>
        # descendant: a TxInfAndSts block can carry other <Cd> elements (e.g. inside
        # the original transaction reference) that would otherwise be misread as the
        # rejection reason.
        for rsn_inf in element.iter():
            if localname(rsn_inf.tag) != "StsRsnInf":
                continue
            for rsn in rsn_inf.iter():
                if localname(rsn.tag) != "Rsn":
                    continue
                code = find_descendant_text(rsn, "Cd")
                if code:
                    return code
        return None

    # The file comes from outside the app, so it is read with the guarded reader and the
    # size limit of the other return-file route (plain XML only, no declared entities).
    try:
        root = parse_xml_safely(
            file_content,
            max_size=MAX_SEPA_RETURN_SIZE_BYTES,
            source_description="pain.002 return file",
        )
    except (XMLSecurityError, ValueError) as e:
        _log_error_with_traceback("SEPA Return File Parsing", f"Failed to parse pain.002 file: {str(e)}")
        if strict and isinstance(e, XMLSizeError):
            frappe.throw(
                _("The return file is larger than the maximum of {0} MB").format(
                    MAX_SEPA_RETURN_SIZE_BYTES // (1024 * 1024)
                )
            )
        if strict:
            frappe.throw(_("The return file is not a valid pain.002 XML document"))
        return []

    if strict and localname(root.tag) != "Document":
        frappe.throw(_("The return file is not a valid pain.002 XML document"))

    return_data = []
    for element in root.iter():
        if localname(element.tag) != "TxInfAndSts":
            continue

        raw_status = find_descendant_text(element, "TxSts")
        return_data.append(
            {
                "end_to_end_id": find_descendant_text(element, "OrgnlEndToEndId") or "",
                "status": PAIN002_STATUS_MEANINGS.get((raw_status or "").upper(), "Pending"),
                "raw_status": raw_status,
                "reason_code": find_reason_code(element) or "",
                "reason_text": find_descendant_text(element, "AddtlInf") or "",
            }
        )

    return return_data


# Invoice-reference patterns used to resolve a Sales Invoice name from a free-text
# bank reference string. Ordered most-specific-first so e.g. "ACC-SINV-2024-0001"
# is matched as a whole before the shorter "SINV-"/"INV-" fragments.
INVOICE_REFERENCE_PATTERNS = (
    r"(ACC-SINV-\d{4}-\d+)",
    r"(SINV-\d+)",
    r"(INV-\d+)",
)


def resolve_invoice_from_reference(reference):
    """Resolve a Sales Invoice name from a free-text bank reference string.

    Its only production caller was ``bank_integration.BankStatementImporter``,
    deleted in #2881; only tests call it now (#3700).

    Resolution order:
    1. A direct match where the whole reference is itself a Sales Invoice name.
    2. The first ``INVOICE_REFERENCE_PATTERNS`` substring that names an existing
       Sales Invoice.

    Only a SUBMITTED invoice (docstatus 1) resolves (#939, the class of #856/#209):
    a draft or cancelled invoice is not payable, so a reference naming one returns
    ``None`` and the caller reports the bank line as unmatched.

    Args:
        reference: Raw reference text from the bank transaction.

    Returns:
        The matched Sales Invoice name, or ``None`` when nothing matches.
    """
    if not reference:
        return None

    # Direct reference match (the reference is itself an invoice name).
    if frappe.db.exists("Sales Invoice", {"name": reference, "docstatus": 1}):
        return reference

    # Extract an invoice number embedded in the reference text.
    for pattern in INVOICE_REFERENCE_PATTERNS:
        match = re.search(pattern, reference)
        if match and frappe.db.exists("Sales Invoice", {"name": match.group(1), "docstatus": 1}):
            return match.group(1)

    return None


def handle_payment_rejection(end_to_end_id, reason_code, reason_text, file_key=None):
    """Handle rejected SEPA payment"""

    # Extract invoice number from end-to-end ID
    invoice_name = invoice_name_from_end_to_end_id(end_to_end_id)
    if not invoice_name:
        return

    result = None

    # Dunning (#3347); the file hash makes re-processing the same file count once.
    if file_key:
        from verenigingen.services.billing.sepa_return_dunning_service import (
            FAILED,
            record_failed_collection,
        )

        outcome = record_failed_collection(
            invoice_name, f"pain002-{file_key}-{invoice_name}", reason_text, reason_code
        )
        if outcome == FAILED:
            # Otherwise visible only in the Error Log 'SEPA Return Dunning Failed'.
            result = {"dunning_failed": True}

    # Schedule retry
    from verenigingen.verenigingen_payments.utils.payment_retry import PaymentRetryManager

    retry_manager = PaymentRetryManager()
    outcome = retry_manager.schedule_retry(invoice_name, reason_code, reason_text)
    # The caller (pain.002 import) has no use for the outcome, so a refused retry (paid or
    # cancelled invoice, already escalated; #2596) would otherwise vanish without a trace.
    if not outcome.get("scheduled"):
        frappe.log_error(
            title="SEPA rejection: retry not scheduled",
            message=f"Invoice {invoice_name}, reason {reason_code}: {outcome.get('message')}",
        )
    return result


def mark_payment_successful(end_to_end_id):
    """Mark payment as successful"""

    # Extract invoice number from end-to-end ID
    invoice_name = invoice_name_from_end_to_end_id(end_to_end_id)
    if not invoice_name:
        return

    # Update invoice status
    invoice = frappe.get_doc("Sales Invoice", invoice_name)
    if invoice.status in COLLECTABLE_INVOICE_STATUSES:
        # Payment will be created when bank transaction is imported
        invoice.add_comment("Comment", "SEPA payment accepted by bank")


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
@require_sepa_permission(SEPAPermissionLevel.READ, SEPAOperation.BATCH_VALIDATE)
def get_reconciliation_summary(from_date=None, to_date=None):
    """Get summary of reconciliation status"""

    # A single "date" key can't hold both bounds — assigning both would silently
    # drop the from_date lower bound. Use "between" when both are supplied.
    filters = {}
    if from_date and to_date:
        filters["date"] = ["between", [from_date, to_date]]
    elif from_date:
        filters["date"] = [">=", from_date]
    elif to_date:
        filters["date"] = ["<=", to_date]

    # A submitted row's state is ERPNext's status; a draft's is the pool's own outcome
    # marker, because ERPNext keeps every draft at "Pending" (#2082).
    bts = bank_transaction_status

    def count(extra):
        return frappe.db.count("Bank Transaction", {**filters, **extra})

    summary = {
        "total_transactions": count({}),
        "reconciled": count({"docstatus": 1, "status": "Reconciled"})
        + count({"docstatus": 0, bts.FIELD: ["in", list(bts.RECONCILED_OUTCOMES)]}),
        "pending": count({"docstatus": 0, bts.FIELD: ["not in", list(bts.TERMINAL_OUTCOMES)]}),
        "unmatched": count({"docstatus": 1, "status": "Unreconciled"})
        + count({"docstatus": 0, bts.FIELD: bts.FAILED}),
    }

    summary["reconciliation_rate"] = (
        (summary["reconciled"] / summary["total_transactions"] * 100)
        if summary["total_transactions"] > 0
        else 0
    )

    return summary


def reconcile_bank_transactions(bank_account=None, from_date=None, to_date=None):
    """Module-level function for scheduled job to reconcile bank transactions"""
    if not get_lock("sched_reconcile_bank_transactions", timeout=0):
        frappe.logger().info("reconcile_bank_transactions already running, skipping")
        return None

    try:
        manager = PaymentReconciliationManager(commit_each_deposit=True)
        return manager.reconcile_bank_transactions(bank_account, from_date, to_date)
    finally:
        release_lock("sched_reconcile_bank_transactions")
