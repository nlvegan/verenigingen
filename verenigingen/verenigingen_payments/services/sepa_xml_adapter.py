"""
SEPA XML Adapter Service

This adapter bridges the Direct Debit Batch document with the EnhancedSEPAXMLGenerator.
It handles the transformation of batch invoice data into SEPATransaction dataclasses
and manages mandate sign date lookups with caching to prevent N+1 queries.

Key responsibilities:
- Transform batch invoices to SEPATransaction objects
- Look up mandate sign dates with DB fallback (configurable strict mode)
- Cache mandate data to prevent N+1 queries
- Generate SEPA XML using EnhancedSEPAXMLGenerator
- Track and report skipped transactions for operational alerting
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Dict, List, Optional

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, get_datetime, getdate, now_datetime

from verenigingen.utils.email_addresses import split_email_addresses
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.ponto.clients.betaalverzoek_client import sanitize_sepa_text
from verenigingen.verenigingen_payments.services.batch_processing_service import batch_processing_service
from verenigingen.verenigingen_payments.services.sepa_configuration_service import sepa_config_service
from verenigingen.verenigingen_payments.utils import mandate_candidates
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    COLLECTED_ROW_STATUSES,
    MAX_CREDITOR_NAME_LENGTH,
    MAX_DEBTOR_NAME_LENGTH,
    MAX_PAYMENT_INFO_ID_LENGTH,
    ROW_NOT_IN_FILE_CODE,
    keep_batch_advice,
    non_locking_batch_sql_condition,
    row_left_out_of_file,
    row_returned_by_bank,
)
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id
from verenigingen.verenigingen_payments.utils.sepa_utilities import BatchLoggingUtilities
from verenigingen.verenigingen_payments.utils.sepa_xml_enhanced_generator import (
    EnhancedSEPAXMLGenerator,
    SEPACreditor,
    SEPADebtor,
    SEPALocalInstrument,
    SEPAMandate,
    SEPAPaymentInfo,
    SEPASequenceType,
    SEPATransaction,
)

# The monthly job, the daily optimizer and the payment retry skip an invoice that has a row in a
# batch, also a row that is not in its file. Only the batch form offers it again.
LEFT_OUT_ADVICE = (
    "An invoice left out here is not collected automatically while this batch exists: "
    "add it to a new batch by hand, once no other batch asks the bank for it."
)

# Of a reason why a row is not in the file, in an error or an alert. Long enough for a whole sentence.
MAX_REASON_LENGTH = 300


def _sanitize_sepa_name(text: str, field_name: str, max_length: int = MAX_CREDITOR_NAME_LENGTH) -> str:
    """Sanitise a party name, then cut it to the EPC limit (#3535).

    The cut comes AFTER sanitising: sanitising drops, collapses and rewrites
    characters, so only the sanitised length is what the generator checks. An
    over-long name is truncated rather than refused, because the generator
    raises for the WHOLE batch and a bank accepts a shortened name. A name that
    sanitises to nothing stays empty, so the caller's per-row skip still applies.
    """
    return (sanitize_sepa_text(text, field_name) or "")[:max_length].rstrip()


@dataclass
class BatchValidationSummary:
    """Summary of batch validation results for operational alerting."""

    total_invoices: int = 0
    successful_transactions: int = 0
    skipped_transactions: int = 0
    missing_mandate_dates: int = 0
    skipped_invoice_details: List[dict] = field(default_factory=list)
    missing_mandate_date_details: List[dict] = field(default_factory=list)

    @property
    def has_issues(self) -> bool:
        """Return True if any transactions were skipped or mandates missing."""
        return self.skipped_transactions > 0 or self.missing_mandate_dates > 0

    def add_missing_mandate_date(self, invoice: str, mandate_reference: str) -> None:
        """Record an invoice whose mandate sign date could not be resolved.

        Named so a strict-mode failure can tell an operator exactly which
        mandate(s) to fix, rather than only a count (#631).
        """
        self.missing_mandate_dates += 1
        self.missing_mandate_date_details.append({"invoice": invoice, "mandate_reference": mandate_reference})

    def add_skipped(self, invoice: str, reason: str) -> None:
        """Record a skipped transaction."""
        self.skipped_transactions += 1
        self.skipped_invoice_details.append({"invoice": invoice, "reason": reason})


class SEPAXMLAdapter:
    """
    Adapter for generating SEPA XML from Direct Debit Batch documents.

    Uses EnhancedSEPAXMLGenerator for proper pain.008.001.08 compliance
    with correct mandate sign dates (DtOfSgntr).

    Supports strict validation mode via Verenigingen Settings:
    - Strict mode: Fails XML generation if any mandate sign date is missing (default,
      #631 -- a fabricated signature date must not reach the bank)
    - Permissive mode: Falls back to today's date with warning (opt-in)
    """

    def __init__(self):
        self.generator = EnhancedSEPAXMLGenerator()
        self._mandate_cache: Dict[str, dict] = {}
        self._validation_summary: Optional[BatchValidationSummary] = None
        # True while a read-only build is running (validate_batch_against_rulebook, #3936).
        self._dry_run = False
        # Invoice -> the other batch whose file asks the bank for it; read anew for every file.
        self._asked_elsewhere: Dict[str, str] = {}

    def _is_strict_mode(self) -> bool:
        """Check if strict mandate validation is enabled."""
        try:
            return (
                frappe.db.get_single_value("Verenigingen Settings", "sepa_strict_mandate_validation") or False
            )
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            return False

    def _get_financial_admin_emails(self) -> List[str]:
        """Get financial admin email addresses for alerts."""
        try:
            emails = frappe.db.get_single_value("Verenigingen Settings", "stuck_schedule_notification_emails")
            if emails:
                return split_email_addresses(emails)
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
        return []

    def generate_xml_for_batch(
        self,
        batch_doc,
        message_id: str,
        payment_info_id: str,
        dry_run: bool = False,
    ) -> str:
        """
        Generate SEPA XML for a Direct Debit Batch document.

        Args:
            batch_doc: Direct Debit Batch document
            message_id: Unique message identifier
            payment_info_id: Payment information identifier
            dry_run: Build the exact same XML but write nothing to the database and send no
                alert (row status, entry_count/total_amount, batch_log, Error Log, email).
                For callers that only inspect the file (#3936); the in-memory ``batch_doc``
                may still be adjusted, so pass a throwaway document.

        Returns:
            XML string in pain.008.001.08 format

        Raises:
            frappe.ValidationError: If strict mode is enabled and mandate dates are missing,
                                   or if no valid transactions can be built.
        """
        self._dry_run = dry_run
        try:
            return self._generate_xml_for_batch(batch_doc, message_id, payment_info_id)
        finally:
            self._dry_run = False

    def _generate_xml_for_batch(self, batch_doc, message_id: str, payment_info_id: str) -> str:
        # Initialize validation summary for this batch
        self._validation_summary = BatchValidationSummary(total_invoices=len(batch_doc.invoices))

        # Get SEPA configuration settings
        settings = sepa_config_service.get_sepa_settings()

        # Create creditor from settings
        creditor = self._build_creditor_from_settings(settings)

        # Build transactions from batch invoices. Each row carries its OWN SeqTp
        # (FRST vs RCUR is per mandate); there is no batch-level fallback (#2839).
        transactions = self._build_transactions_from_batch(batch_doc)

        # Update validation summary
        self._validation_summary.successful_transactions = len(transactions)

        # Check for issues and handle based on strict mode
        if self._validation_summary.has_issues:
            self._handle_validation_issues(batch_doc.name)

        if not transactions:
            self._refuse_empty_file(batch_doc)

        # Create payment info
        collection_date = getdate(batch_doc.batch_date)
        if isinstance(collection_date, str):
            collection_date = datetime.strptime(collection_date, "%Y-%m-%d").date()

        # Build one SEPAPaymentInfo per sequence type. The EPC scheme requires a
        # PmtInf to be homogeneous in SeqTp (the generator enforces this via
        # _validate_sequence_type_consistency), and _build_transaction already
        # stamps each transaction with its OWN sequence_type from the per-row
        # value. A batch mixing FRST and RCUR rows therefore needs one PmtInf per
        # group, each carrying that group's SeqTp.
        payment_infos = self._build_payment_infos_by_sequence_type(
            transactions=transactions,
            payment_info_id=payment_info_id,
            collection_date=collection_date,
            creditor=creditor,
            local_instrument=self._get_local_instrument(batch_doc.batch_type),
        )

        # Use the batch's stored generation timestamp (set by the generation
        # service) so regenerating the same batch yields byte-identical XML and
        # is correctly recognized as a duplicate upload; fall back to now().
        #
        # The fallback is site-tz because `sepa_generation_date` -- the value it
        # stands in for -- is stored as `f"{nowdate()} {nowtime()}"`, and because
        # `sepa_rulebook_validator.validate_creation_datetime` (MSG002, CRITICAL)
        # judges the resulting CreDtTm with `> now_datetime()`. A process-clock
        # fallback ahead of the site clock re-creates the exact false positive #634
        # fixed on the primary path (#637).
        creation_datetime = now_datetime()
        stored_gen_date = batch_doc.get("sepa_generation_date")
        # Only honour real datetime/str values (mocked batches in tests may
        # return non-date objects here).
        if isinstance(stored_gen_date, (str, datetime)):
            try:
                parsed = get_datetime(stored_gen_date)
                if isinstance(parsed, datetime):
                    creation_datetime = parsed
            except Exception:
                creation_datetime = now_datetime()

        # Generate XML using enhanced generator
        xml_string = self.generator.generate_sepa_xml(
            message_id=message_id,
            creation_datetime=creation_datetime,
            payment_infos=payment_infos,
            initiating_party_name=_sanitize_sepa_name(settings["organization_name"], "initiatingParty"),
        )

        # Log summary
        summary = self._validation_summary
        frappe.logger().info(
            f"Generated SEPA XML for batch {batch_doc.name}: "
            f"{len(transactions)} transactions, total {sum(t.amount for t in transactions):.2f} EUR"
            f"{f', {summary.skipped_transactions} skipped' if summary.skipped_transactions else ''}"
            f"{f', {summary.missing_mandate_dates} missing mandate dates' if summary.missing_mandate_dates else ''}"
        )

        return xml_string

    # Deterministic SeqTp ordering so regenerating the same batch yields
    # byte-identical XML (duplicate-upload detection depends on this).
    _SEQUENCE_TYPE_ORDER = (
        SEPASequenceType.FRST,
        SEPASequenceType.RCUR,
        SEPASequenceType.FNAL,
        SEPASequenceType.OOFF,
    )

    # Unique 1-char SeqTp suffix for multi-group PmtInfIds (FRST/FNAL both start
    # 'F', so the mapping is explicit, not value[0]). A short suffix keeps the id
    # within the SEPA 35-char limit with maximal headroom.
    _SEQUENCE_TYPE_ID_SUFFIX = {
        SEPASequenceType.FRST: "F",
        SEPASequenceType.RCUR: "R",
        SEPASequenceType.FNAL: "L",
        SEPASequenceType.OOFF: "O",
    }

    def _suffix_payment_info_id(self, base_id: str, seq_type: "SEPASequenceType") -> str:
        """Append a unique 1-char SeqTp suffix to a multi-group PmtInfId, keeping
        it within the SEPA 35-char limit by truncating the (shared) base if needed.
        Each group's suffix differs, so ids stay unique even after truncation."""
        suffix = "-" + self._SEQUENCE_TYPE_ID_SUFFIX.get(seq_type, seq_type.value[:1])
        return base_id[: MAX_PAYMENT_INFO_ID_LENGTH - len(suffix)] + suffix

    def _build_payment_infos_by_sequence_type(
        self,
        transactions: List[SEPATransaction],
        payment_info_id: str,
        collection_date: date,
        creditor: SEPACreditor,
        local_instrument: SEPALocalInstrument,
    ) -> List[SEPAPaymentInfo]:
        """Group transactions by their per-row SeqTp and build one homogeneous
        SEPAPaymentInfo per group.

        A pain.008 PmtInf must be homogeneous in SeqTp, so a batch mixing FRST and
        RCUR rows produces one PmtInf per sequence type. The generator computes
        each PmtInf's NbOfTxs / CtrlSum from its own transactions, so grouping
        makes the control sums correct automatically.

        Byte-stability: when there is only ONE sequence-type group the original
        ``payment_info_id`` is preserved unchanged (no suffix), so existing
        single-sequence batches produce byte-identical XML. Only when there are
        MULTIPLE groups does each get a unique ``{payment_info_id}-{SeqTp}`` id.
        """
        # Preserve insertion order within each group while grouping by SeqTp.
        groups: Dict[SEPASequenceType, List[SEPATransaction]] = {}
        for txn in transactions:
            groups.setdefault(txn.sequence_type, []).append(txn)

        # Emit groups in a stable, scheme-ordered sequence (FRST before RCUR ...).
        ordered_seq_types = [s for s in self._SEQUENCE_TYPE_ORDER if s in groups]
        # Defensive: include any sequence type not in the canonical order list.
        ordered_seq_types += [s for s in groups if s not in ordered_seq_types]

        multiple_groups = len(ordered_seq_types) > 1

        payment_infos: List[SEPAPaymentInfo] = []
        for seq_type in ordered_seq_types:
            pi_id = (
                self._suffix_payment_info_id(payment_info_id, seq_type)
                if multiple_groups
                else payment_info_id
            )
            payment_infos.append(
                SEPAPaymentInfo(
                    payment_info_id=pi_id,
                    payment_method="DD",
                    batch_booking=True,
                    requested_collection_date=collection_date,
                    creditor=creditor,
                    local_instrument=local_instrument,
                    sequence_type=seq_type,
                    transactions=groups[seq_type],
                )
            )

        return payment_infos

    def _refuse_empty_file(self, batch_doc) -> None:
        """Name the reasons in the error itself: the request rolls back, and the rows lose theirs."""
        message = "No valid transactions to include in SEPA XML"
        details = self._validation_summary.skipped_invoice_details
        if details:
            shown = "; ".join(f"{d['invoice']}: {d['reason'].rstrip('.')}" for d in details[:10])
            more = f"; and {len(details) - 10} more" if len(details) > 10 else ""
            message += f": {shown}{more}."
            if self._asked_elsewhere:
                message += " " + keep_batch_advice(self._asked_elsewhere.values())
            if self._stays_submitted_without_a_file(batch_doc):
                message += " " + _(
                    "Batch {0} is submitted without a SEPA file. Cancel batch {0}: an invoice that no other "
                    "batch asks for can then be collected in a new batch."
                ).format(batch_doc.name)
        frappe.throw(message)

    @staticmethod
    def _refuse_an_incomplete_rebuild(batch_doc, reasons) -> None:
        """The existing file may be at the bank, so a new one repeats all its rows or is not made (#4741).

        Leaving a row out would free its invoice for another batch while the bank can still collect it, and
        would give the batch the total of a file that the bank may never use. Refused, the batch still
        describes the existing file: marking as paid, a return and the reconciliation keep working.
        """
        shown = "; ".join(reasons[:10])
        more = f"; and {len(reasons) - 10} more" if len(reasons) > 10 else ""
        frappe.throw(
            _(
                "The SEPA file of batch {0} cannot be made again. Its existing file already asks the bank for "
                "these invoices, and they cannot be put in a new file: {1}. The batch and its existing file "
                "stay as they are. "
            ).format(batch_doc.name, shown + more)
            + SEPAXMLAdapter._way_out_of_a_refused_rebuild(batch_doc)
        )

    @staticmethod
    def _way_out_of_a_refused_rebuild(batch_doc) -> str:
        """A second file asks every member again, so all advice to make one is under a condition.

        A file that was submitted to the bank or booked is not made again at all: see
        `sepa_batch_file.refuse_if_file_is_final`. The rulebook check still comes here for such a batch.
        """
        rows = batch_doc.invoices
        returned = any(row_returned_by_bank(row.status, row.result_code) for row in rows)
        booked = any(row.status in COLLECTED_ROW_STATUSES for row in rows)
        submitted = batch_doc.docstatus == 1

        if returned:
            advice = _("The bank returned a debit of this file, so it was used:")
        else:
            advice = _("If the bank has the existing file, or may have it:")
        advice += " " + _("do not make or upload another one, it would debit every member in it twice.")
        if not submitted:
            # A draft cannot be cancelled, and is only submitted while each mandate has the IBAN of its row.
            advice += " " + _(
                "Batch {0} is a draft. Solve the reasons above so that each mandate has the IBAN on its row "
                "in this batch, and submit the batch first."
            )
        if returned:
            # Marking as paid books a returned row again, although the bank gave the money back (#4717).
            advice += " " + _(
                "Process the returns on batch {0}. Do not mark batch {0} as paid after a return: that also "
                "books the returned invoices as paid. Book other payments of this batch that are not booked "
                "yet by hand, each with {0} in the field 'SEPA Batch' before it is submitted."
            )
        else:
            advice += " " + _(
                "Mark batch {0} as paid, or process the returns on it, when the bank has answered."
            )
            if booked:
                advice += " " + _(
                    "Do not cancel batch {0} for this: the invoices that are marked as paid would stay paid."
                )
            else:
                advice += " " + _(
                    "Only if the existing file was not sent to the bank: choose 'The file was not sent to the "
                    "bank' on the batch, solve the reasons above and make a new file"
                )
                if submitted:
                    advice += _(", or cancel batch {0} and collect its invoices in a new batch")
                advice += "."
        return advice.format(batch_doc.name)

    @staticmethod
    def _stays_submitted_without_a_file(batch_doc) -> bool:
        """False during the submit itself: the refusal undoes that submit, and a draft cannot be cancelled."""
        if not isinstance(batch_doc, Document) or batch_doc.sepa_file_generated:
            return False
        before = batch_doc.get_doc_before_save()
        if before and before.docstatus == 0:
            return False
        return batch_processing_service.is_stored_as_submitted(batch_doc)

    def _handle_validation_issues(self, batch_name: str) -> None:
        """Handle validation issues based on strict mode setting."""
        summary = self._validation_summary
        strict_mode = self._is_strict_mode()

        # Build issue message
        issues = []
        if summary.skipped_transactions > 0:
            issues.append(f"{summary.skipped_transactions} transactions skipped")
        if summary.missing_mandate_dates > 0:
            issues.append(f"{summary.missing_mandate_dates} mandates missing sign dates (using today)")

        issue_msg = f"SEPA XML batch {batch_name}: {', '.join(issues)}"

        if strict_mode and summary.missing_mandate_dates > 0:
            # In strict mode, fail if any mandate dates are missing. Name which
            # invoice(s)/mandate(s) so a batch operator knows what to fix,
            # rather than only a count (#631).
            frappe.throw(
                f"Strict SEPA validation failed: {summary.missing_mandate_dates} mandate(s) "
                f"missing sign dates: {self._format_missing_mandate_details(summary)}. "
                f"Fix the mandate data (or its sign_date) or disable strict validation in settings."
            )

        # Log warning
        frappe.logger().warning(issue_msg)

        # Send alert to financial admins if any transactions were skipped
        if summary.skipped_transactions > 0 and not self._dry_run:
            self._send_validation_alert(batch_name, summary)

    @staticmethod
    def _format_missing_mandate_details(summary: BatchValidationSummary, limit: int = 20) -> str:
        """Render the invoice/mandate pairs a strict-mode failure names.

        Capped so a large batch does not produce an unreadable wall of text in
        the raised error; the count in the surrounding message already carries
        the total.
        """
        details = summary.missing_mandate_date_details
        if not details:
            # Defensive: missing_mandate_dates > 0 without details would mean a
            # caller incremented the counter directly instead of going through
            # add_missing_mandate_date().
            return "(no invoice/mandate details recorded)"

        rendered = [f"invoice {d['invoice']} (mandate {d['mandate_reference']})" for d in details[:limit]]
        if len(details) > limit:
            rendered.append(f"and {len(details) - limit} more")
        return "; ".join(rendered)

    def _send_validation_alert(self, batch_name: str, summary: BatchValidationSummary) -> None:
        """Send alert email to financial admins about validation issues."""
        try:
            from verenigingen.services.communication.email_service import get_email_service
            from verenigingen.verenigingen_payments.api.sepa_batch_notifications import (
                _is_enabled,
                get_financial_admin_emails,
            )

            # A disabled key means nobody is mailed (ruling 2026-12-03, #3717/#3761): check it before any
            # recipient list, including the settings list, is read.
            if not _is_enabled("sepa_batch_warning"):
                return

            recipients = self._get_financial_admin_emails()
            if not recipients:
                # The shared staff resolver (key first, then the admin roles, never Administrator, #2036)

                recipients = get_financial_admin_emails("sepa_batch_warning")

            if not recipients:
                frappe.logger().warning(f"No recipients for SEPA validation alert for batch {batch_name}")
                return

            # Build details table
            # invoice names, skip reasons and the batch name can carry typed text: escape them.
            escape = frappe.utils.escape_html
            details_html = ""
            if summary.skipped_invoice_details:
                rows = "".join(
                    f"<tr><td>{escape(d['invoice'])}</td><td>{escape(d['reason'])}</td></tr>"
                    for d in summary.skipped_invoice_details[:20]  # Limit to 20
                )
                if len(summary.skipped_invoice_details) > 20:
                    rows += f"<tr><td colspan='2'>... and {len(summary.skipped_invoice_details) - 20} more</td></tr>"
                details_html = f"""
                <h4>Skipped Transactions:</h4>
                <table border='1' cellpadding='5'>
                    <tr><th>Invoice</th><th>Reason</th></tr>
                    {rows}
                </table>
                """

            # Every batch is reported: the key's cooldown must not hold back the next one.
            result = get_email_service().send_simple_email(
                recipients=recipients,
                subject=f"SEPA Batch {batch_name}: Validation Issues",
                message=f"""
                <h3>SEPA XML Generation Alert</h3>
                <p>Batch <strong>{escape(batch_name)}</strong> was generated with validation issues:</p>
                <ul>
                    <li>Total invoices: {summary.total_invoices}</li>
                    <li>Successful transactions: {summary.successful_transactions}</li>
                    <li>Skipped transactions: {summary.skipped_transactions}</li>
                    <li>Missing mandate sign dates: {summary.missing_mandate_dates}</li>
                </ul>
                {details_html}
                <p>{LEFT_OUT_ADVICE if summary.skipped_transactions else ""}</p>
                <p>Please review the batch and mandate data.</p>
                """,
                notification_key="sepa_batch_warning",
                bypass_cooldown=True,
                ignore_preferences=True,
            )
            if not result.success or result.skip_reason:
                frappe.log_error(
                    title="SEPA validation alert failed",
                    message=f"Batch {batch_name}: nobody was mailed: {result.skip_reason or result.error_message}",
                )
                return

            # EmailService only queues (#2336); send this one right after the commit, like sendmail(now=True).
            if email_queue := result.data["email_queue"]:
                frappe.db.after_commit.add(frappe.get_doc("Email Queue", email_queue).send)

            frappe.logger().info(
                f"Queued SEPA validation alert for batch {batch_name} to {result.data['recipients_count']} recipients"
            )

        except NON_RESUMABLE_DB_ERRORS:
            # A 1213 has undone every write of the batch: going on would leave a half-made batch (#3659).
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            frappe.log_error(
                title="SEPA validation alert failed",
                message=f"Batch {batch_name}: {e}\n{frappe.get_traceback(with_context=False)}",
            )

    def _build_creditor_from_settings(self, settings: dict) -> SEPACreditor:
        """Build SEPACreditor from SEPA configuration settings."""
        return SEPACreditor(
            name=_sanitize_sepa_name(settings["organization_name"], "creditorName"),
            iban=settings["iban"],
            bic=settings.get("bic", ""),
            creditor_id=settings["creditor_id"],
            country="NL",
        )

    def _build_transactions_from_batch(
        self,
        batch_doc,
    ) -> List[SEPATransaction]:
        """
        Build SEPATransaction list from batch invoice items.

        Takes sign date, BIC and IBAN from each row's Active mandate (#3486, #3942).
        Caches mandate lookups to prevent N+1 queries.
        Tracks skipped transactions in validation summary.
        """
        transactions = []

        # Pre-fetch all mandate data for the batch to avoid N+1 queries. Start from an
        # empty cache: this adapter is a process singleton, and a mandate corrected
        # since the last batch must not be sent with its old sign date or BIC (#3486).
        self.clear_cache()
        self._prefetch_mandate_data(batch_doc.invoices)
        self._asked_elsewhere = self._find_invoices_asked_elsewhere(batch_doc)
        stored_in_file = self._rows_stored_as_in_the_file(batch_doc)

        cannot_be_repeated = []
        asked = defaultdict(float)  # per invoice, in this file
        for invoice_item in batch_doc.invoices:
            # Asked before the release below, which already changes the row in memory when it fails.
            in_existing_file = batch_processing_service.row_in_existing_file(batch_doc, invoice_item)
            try:
                self._refuse_a_second_debit(batch_doc, invoice_item, asked[invoice_item.invoice])
                if (
                    invoice_item.name,
                    invoice_item.invoice,
                    invoice_item.mandate_reference,
                ) not in stored_in_file:
                    self._refuse_a_mandate_for_another_purpose(invoice_item)
                transaction = self._build_transaction(invoice_item)
                if transaction:
                    # Release first: when it fails, the row stays "not in the file" and must not be in it.
                    self._release_row_left_out_earlier(invoice_item)
                    transactions.append(transaction)
                    asked[invoice_item.invoice] += flt(invoice_item.amount)
            except NON_RESUMABLE_DB_ERRORS:
                # A deadlock says nothing about this row; the caller abandons the whole generation.
                raise
            except Exception as e:
                reraise_if_job_timeout(e)
                error_msg = str(e)
                if not self._dry_run:
                    frappe.log_error(
                        title="SEPA XML Adapter - Transaction Build Error",
                        message=(
                            f"Error building transaction for invoice {invoice_item.invoice}: {error_msg}\n"
                            f"Traceback: {frappe.get_traceback()}"
                        ),
                    )
                if in_existing_file:
                    reason = error_msg[:MAX_REASON_LENGTH].rstrip(".")
                    cannot_be_repeated.append(f"{invoice_item.invoice}: {reason}")
                    continue
                # Track skipped transaction
                if self._validation_summary:
                    self._validation_summary.add_skipped(
                        invoice_item.invoice or "UNKNOWN", error_msg[:MAX_REASON_LENGTH]
                    )
                self._record_row_left_out(invoice_item, error_msg)

        if cannot_be_repeated:
            self._refuse_an_incomplete_rebuild(batch_doc, cannot_be_repeated)

        original_totals = (batch_doc.entry_count, flt(batch_doc.total_amount))
        self._sync_batch_totals_to_file(batch_doc)
        self._log_left_out_rows(batch_doc, original_totals)
        if transactions and self._asked_elsewhere and not self._dry_run:
            # Without any transaction, _refuse_empty_file gives the same reasons.
            frappe.msgprint(
                _("Not in the SEPA file, because another batch already asks the bank for it: {0}.").format(
                    ", ".join(f"{invoice} ({other})" for invoice, other in self._asked_elsewhere.items())
                )
                + f" {keep_batch_advice(self._asked_elsewhere.values())} {_(LEFT_OUT_ADVICE)}"
            )
        return transactions

    def _find_invoices_asked_elsewhere(self, batch_doc) -> Dict[str, str]:
        """The invoices this file would ask for the first time, that another batch's file asks for (#4741).

        Two batches that make their file at the same time must not both pass. So: a plain read, which
        refuses without a lock; then lock the invoices, ordered by name; then read again with a locking
        read. The session that has to wait does not go on to read the other's rows: it gets a deadlock
        error (1213) and its whole transaction is undone. Trying again gives the clear refusal. Invoices
        before batches is the order of sepa_race_condition_manager. The locks last until the transaction
        ends.
        """
        names = {
            row.invoice
            for row in batch_doc.invoices
            if row.invoice and not batch_processing_service.row_in_existing_file(batch_doc, row)
        }
        if not names:
            return {}
        asked = self._other_files_asking(names, batch_doc.name)
        free = tuple(sorted(names - asked.keys()))
        if free and not self._dry_run:
            frappe.db.sql(
                "SELECT name FROM `tabSales Invoice` WHERE name IN %s ORDER BY name FOR UPDATE", (free,)
            )
            asked.update(self._other_files_asking(free, batch_doc.name, for_share=True))
        return asked

    @staticmethod
    def _other_files_asking(invoices, batch_name, for_share=False) -> Dict[str, str]:
        """{invoice: batch} for the batches with a file that still ask the bank for these invoices.

        A message id without a file counts as a file: the id is stored first, and a generation can stop
        halfway. A row no longer asks when it was left out of the file, when the bank returned it, or
        when its Payment Entries stand for its whole amount: then the invoice's outstanding amount
        already counts the debit. Booked for less, the rest is with the bank and not in the books.
        """
        rows = frappe.db.sql(
            f"""
            SELECT ddi.invoice, ddi.parent, ddi.amount, ddi.status, ddi.result_code
            FROM `tabDirect Debit Batch Invoice` ddi
            JOIN `tabDirect Debit Batch` ddb ON ddi.parent = ddb.name
            WHERE ddi.invoice IN %(invoices)s
              AND ddb.docstatus != 2
              AND NOT {non_locking_batch_sql_condition("ddb")}
              AND (ddb.sepa_file_generated = 1 OR IFNULL(ddb.sepa_message_id, '') != '')
            {"LOCK IN SHARE MODE" if for_share else ""}
            """,
            {"invoices": tuple(invoices)},
            as_dict=True,
        )
        asking = {}
        for row in rows:
            # Skipping the own batch here and not in the SQL (#4702) does not promise few locks: on a small
            # table the plan is a full scan, and the locking read then holds every batch to the end.
            if (
                row.parent == batch_name
                or row_left_out_of_file(row.status, row.result_code)
                or row_returned_by_bank(row.status, row.result_code)
            ):
                continue
            if not batch_processing_service.row_is_booked_in_full(row):
                asking[row.invoice] = row.parent
        return asking

    def _refuse_a_second_debit(self, batch_doc, invoice_item, already_asked=0) -> None:
        """Leave out a row that would debit what the member already paid, or what another batch asks (#4741).

        The file can be made long after the submit (deferred generation), and a submitted row keeps its
        amount. Staff can then put the invoice in another batch for what is still owed, so a rebuilt file
        may only take the row back when no other batch holds the invoice. The rows of the existing file
        are repeated unchanged, because it may already be at the bank.
        """
        asked_by = self._asked_elsewhere.get(invoice_item.invoice)
        if asked_by:
            frappe.throw(_("another batch ({0}) already asks the bank for this invoice").format(asked_by))
        if row_left_out_of_file(invoice_item.status, invoice_item.result_code):
            other = SEPAXMLAdapter._other_batch_holding(invoice_item.invoice, batch_doc.name)
            if other:
                frappe.throw(_("another batch ({0}) collects this invoice").format(other))
        self._refuse_a_row_that_does_not_fit_its_invoice(batch_doc, invoice_item, already_asked)

    def _refuse_a_row_that_does_not_fit_its_invoice(self, batch_doc, invoice_item, already_asked) -> None:
        """What a save checks too. The invoice can have changed since, and a row can be older than the check."""
        if batch_processing_service.row_in_existing_file(batch_doc, invoice_item):
            return
        left = batch_processing_service.member_who_left(invoice_item, for_update=not self._dry_run)
        if left:
            frappe.throw(_("{0} is terminated ({1})").format(*left))
        self._refuse_a_mandate_without_a_signature(invoice_item)
        # The invoice is locked already (`_find_invoices_asked_elsewhere`), so read what is true now.
        invoice = frappe.db.get_value(
            "Sales Invoice",
            invoice_item.invoice,
            ["outstanding_amount", "currency", "docstatus"],
            as_dict=True,
            for_update=not self._dry_run,
        )
        if not invoice:
            frappe.throw(_("the invoice does not exist"))
        if invoice.docstatus != 1:
            frappe.throw(_("the invoice is not submitted"))
        if invoice.currency != "EUR":
            frappe.throw(_("the invoice is in {0}, and SEPA collects only EUR").format(invoice.currency))
        if batch_processing_service.invoice_is_for_another_member(batch_doc, invoice_item):
            frappe.throw(_("the invoice does not belong to the row's member"))
        owner = (self._mandate_cache.get(invoice_item.mandate_reference) or {}).get("member")
        if owner and owner != invoice_item.member:
            frappe.throw(_("the mandate does not belong to the row's member"))
        problem = batch_processing_service.row_problem(batch_doc, invoice_item, invoice, already_asked)
        if problem:
            frappe.throw(problem)

    def _refuse_a_mandate_without_a_signature(self, invoice_item) -> None:
        """Leave out only this row, so that the strict check of the sign dates does not stop everybody (#3943).

        That check still refuses a file that is made again. Without it, an Active mandate may lack the date.
        """
        _date, missing = self._get_mandate_sign_date(invoice_item)
        if not missing:
            return
        reference = invoice_item.mandate_reference
        if not reference:
            frappe.throw(_("the row has no SEPA mandate"))
        status = frappe.db.get_value("SEPA Mandate", {"mandate_id": reference}, "status")
        if not status:
            frappe.throw(_("SEPA mandate {0} does not exist").format(reference))
        if status != "Active":
            frappe.throw(_("SEPA mandate {0} is {1}").format(reference, _(status)))
        if self._is_strict_mode():
            frappe.throw(_("SEPA mandate {0} has no sign date").format(reference))

    @staticmethod
    def _rows_stored_as_in_the_file(batch_doc) -> set:
        """{(row, invoice, mandate)} that the existing file asks the bank for, as stored (#4847).

        Stored and not from ``batch_doc``: the button on the form sends its own copy of the batch, with
        changes that no save has checked.
        """
        if not frappe.db.get_value("Direct Debit Batch", batch_doc.name, "sepa_file_generated"):
            return set()
        rows = frappe.get_all(
            "Direct Debit Batch Invoice",
            filters={"parent": batch_doc.name},
            fields=["name", "invoice", "mandate_reference", "status", "result_code"],
        )
        return {
            (row.name, row.invoice, row.mandate_reference)
            for row in rows
            if not row_left_out_of_file(row.status, row.result_code)
        }

    @staticmethod
    def _refuse_a_mandate_for_another_purpose(invoice_item) -> None:
        """Leave out a row that the check at submit did not see: submitted earlier, or changed since (#4847)."""
        problem = mandate_candidates.mandate_purpose_problem(
            invoice_item.invoice, invoice_item.mandate_reference
        )
        if problem:
            frappe.throw(problem)

    @staticmethod
    def _other_batch_holding(invoice_name, batch_name) -> str | None:
        """A batch, not cancelled or rolled back, that asks (or will ask) the bank for this invoice.

        A past-dated draft counts too, unlike in the batch selectors: staff can still move its date.
        """
        rows = frappe.db.sql(
            f"""
            SELECT ddb.name
            FROM `tabDirect Debit Batch Invoice` ddi
            JOIN `tabDirect Debit Batch` ddb ON ddi.parent = ddb.name
            WHERE ddi.invoice = %(invoice)s
              AND ddb.name != %(batch)s
              AND ddb.docstatus != 2
              AND NOT {non_locking_batch_sql_condition("ddb")}
              AND NOT (IFNULL(ddi.status, '') = 'Failed' AND IFNULL(ddi.result_code, '') = %(left_out)s)
            LIMIT 1
            """,
            {"invoice": invoice_name, "batch": batch_name, "left_out": ROW_NOT_IN_FILE_CODE},
        )
        return rows[0][0] if rows else None

    def _set_row_state(self, invoice_item, status: str, result_code, result_message) -> None:
        """Write a batch row's status fields. The batch is submitted and these child fields are not
        allow_on_submit, so persist with set_value (no save, no commit), like
        batch_processing_service._set_invoice_status_after_submit. A row that is not persisted
        (an unsaved document or a test double) only gets the in-memory update."""
        values = {"status": status, "result_code": result_code, "result_message": result_message}
        for fieldname, value in values.items():
            setattr(invoice_item, fieldname, value)
        if (
            not self._dry_run
            and isinstance(invoice_item, Document)
            and isinstance(invoice_item.name, str)
            and frappe.db.exists(invoice_item.doctype, invoice_item.name)
        ):
            frappe.db.set_value(invoice_item.doctype, invoice_item.name, values, update_modified=False)

    def _record_row_left_out(self, invoice_item, reason: str) -> None:
        """Mark a row the file does not contain (#2839), so mark-as-paid never books it and
        its invoice can be collected again. Staff see the reason on the row."""
        if invoice_item.status in ("Successful", "Processed"):
            return  # booked before #1242 without a file; making one must not un-collect it
        self._set_row_state(invoice_item, "Failed", ROW_NOT_IN_FILE_CODE, f"Not in the SEPA file: {reason}")

    def _release_row_left_out_earlier(self, invoice_item) -> None:
        """A regeneration that now includes a row an earlier one left out makes it Pending again."""
        if row_left_out_of_file(invoice_item.status, invoice_item.result_code):
            self._set_row_state(invoice_item, "Pending", None, None)

    def _log_left_out_rows(self, batch_doc, original_totals) -> None:
        """Say on the batch which invoices the file leaves out (batch_log is not allow_on_submit)."""
        skipped = self._validation_summary.skipped_invoice_details if self._validation_summary else []
        if not skipped or not isinstance(batch_doc, Document) or self._dry_run:
            return
        names = ", ".join(d["invoice"] for d in skipped)
        original_count, original_total = original_totals
        BatchLoggingUtilities.add_to_document_batch_log(
            batch_doc,
            f"{len(skipped)} invoice(s) left out of the SEPA file: {names} "
            f"(batch was {original_count} / {original_total:.2f}). {LEFT_OUT_ADVICE}",
        )
        if isinstance(batch_doc.name, str) and frappe.db.exists(batch_doc.doctype, batch_doc.name):
            frappe.db.set_value(
                batch_doc.doctype, batch_doc.name, "batch_log", batch_doc.batch_log, update_modified=False
            )

    def _sync_batch_totals_to_file(self, batch_doc) -> None:
        """Keep entry_count/total_amount equal to what the file contains.

        The bank credits the file's control sum, and reconciliation compares a deposit to
        batch.total_amount, so a total that still counted a left-out row would never match.
        The left-out row stays visible on the batch as Failed, with its reason.
        """
        if not isinstance(batch_doc, Document):
            return
        rows = [r for r in batch_doc.invoices if not row_left_out_of_file(r.status, r.result_code)]
        entry_count = len(rows)
        total_amount = sum(flt(r.amount) for r in rows)
        if batch_doc.entry_count == entry_count and flt(batch_doc.total_amount) == flt(total_amount):
            return
        batch_doc.entry_count = entry_count
        batch_doc.total_amount = total_amount
        if self._dry_run:
            return
        if isinstance(batch_doc.name, str) and frappe.db.exists(batch_doc.doctype, batch_doc.name):
            frappe.db.set_value(
                batch_doc.doctype,
                batch_doc.name,
                {"entry_count": entry_count, "total_amount": total_amount},
                update_modified=False,
            )

    def _build_transaction(
        self,
        invoice_item,
    ) -> Optional[SEPATransaction]:
        """Build a single SEPATransaction from an invoice item."""
        # Refuse an undeterminable SeqTp first (#2839), so a row that is left out never
        # counts toward the strict-mode missing-mandate-date abort below. A blank/unknown
        # value raises and the per-invoice handler records the row as skipped (like an
        # invalid IBAN), so the rest of the batch still ships.
        sequence_type = self._get_sequence_type(invoice_item.sequence_type, invoice_item.invoice)

        # Get mandate sign date with fallback lookup
        mandate_sign_date, used_fallback = self._get_mandate_sign_date(invoice_item)

        # Track if we used fallback (missing mandate date), naming the invoice
        # and mandate so a strict-mode failure can point at what to fix (#631).
        if used_fallback and self._validation_summary:
            self._validation_summary.add_missing_mandate_date(
                invoice_item.invoice or "UNKNOWN", invoice_item.mandate_reference or "UNKNOWN"
            )

        # Validate the debtor IBAN up front. An invalid IBAN raises here and is caught
        # by the per-invoice handler in _build_transactions_from_batch, which records it
        # as a skipped transaction and lets the batch continue. Previously the IBAN was
        # only checked at the final XML-validation step, where one bad IBAN raised for
        # the ENTIRE batch — stopping every other member's debit.
        from verenigingen.utils.validation.iban_validator import validate_iban

        debtor_iban = self._get_mandate_iban(invoice_item)
        iban_result = validate_iban(debtor_iban)
        if not iban_result["valid"]:
            raise ValueError(f"Invalid debtor IBAN: {iban_result['message']}")

        # Transliterate the name to the EPC basic Latin set (Zoe with a diaeresis ->
        # Zoe, "&" -> "+"). The generator refuses the WHOLE message on one name
        # outside that set (#3485). A name with nothing left raises here, so only
        # its row is left out, like an invalid IBAN above.
        debtor_name = _sanitize_sepa_name(
            invoice_item.member_name or "UNKNOWN", "debtorName", MAX_DEBTOR_NAME_LENGTH
        )
        if not debtor_name:
            raise ValueError(f"Debtor name {invoice_item.member_name!r} has no SEPA-allowed characters")

        # Build debtor
        debtor = SEPADebtor(
            name=debtor_name,
            iban=debtor_iban,
            bic=self._get_mandate_bic(invoice_item),
            country="NL",
        )

        # Build mandate
        mandate = SEPAMandate(
            mandate_id=invoice_item.mandate_reference or "UNKNOWN",
            date_of_signature=mandate_sign_date,
        )

        # The pain.002 handlers read this id back with the same module (#4002).
        end_to_end_id = build_end_to_end_id(invoice_item.invoice or "UNKNOWN")

        # Build transaction. No "or 'EUR'" fallback (#1464): a blank/missing
        # currency must reach the generator's `_validate_transaction`
        # (currency != "EUR") as itself, so it is refused rather than silently
        # treated as EUR-safe -- the same fail-closed direction #1442 already
        # established for the guard-shaped occurrences.
        return SEPATransaction(
            end_to_end_id=end_to_end_id,
            amount=Decimal(str(invoice_item.amount or 0)),
            currency=invoice_item.currency,
            debtor=debtor,
            mandate=mandate,
            remittance_info=f"Invoice {invoice_item.invoice}",
            sequence_type=sequence_type,
        )

    def _get_mandate_sign_date(self, invoice_item) -> tuple[date, bool]:
        """
        Get the mandate sign date from the row's Active mandate (#3486).

        The row's own ``mandate_sign_date`` is deliberately ignored: ruling #3048 says
        a row's bank data comes from its Active mandate, and a caller-set or stale row
        copy would otherwise reach the bank as ``DtOfSgntr``.

        Priority:
        1. Cached mandate data (filled per batch by ``_prefetch_mandate_data``)
        2. DB lookup with caching
        3. Fallback to today's date, flagged so strict mode can refuse

        Returns:
            Tuple of (mandate sign date, used_fallback: bool)
            used_fallback is True if we fell back to today's date
        """
        # Check cache
        mandate_ref = invoice_item.mandate_reference
        if mandate_ref and mandate_ref in self._mandate_cache:
            cached_date = self._mandate_cache[mandate_ref].get("sign_date")
            if cached_date:
                result_date = getdate(cached_date) if isinstance(cached_date, str) else cached_date
                return result_date, False

        # DB lookup as fallback
        return self._lookup_mandate_sign_date(
            mandate_reference=mandate_ref,
            member=getattr(invoice_item, "member", None),
        )

    def _get_mandate_bic(self, invoice_item) -> Optional[str]:
        """BIC of the row's Active mandate, never the row's own copy (#3486, #3048).

        A mandate with no BIC gives None, so the generator derives one from the IBAN
        exactly as it does for a blank row BIC today.
        """
        mandate_ref = invoice_item.mandate_reference
        if mandate_ref and mandate_ref not in self._mandate_cache:
            self._prefetch_mandate_data([invoice_item])
        return (self._mandate_cache.get(mandate_ref) or {}).get("bic") or None

    def _get_mandate_iban(self, invoice_item) -> str:
        """IBAN of the row's Active mandate, the same one BIC, MndtId and DtOfSgntr come from (#3942).

        An Active mandate's IBAN can be edited in place after the row was written, and
        the row's copy would then ship next to the mandate's BIC. With no Active mandate
        the row's IBAN is kept: that row already counts as a missing mandate (strict mode
        refuses the batch), exactly as before.
        """
        mandate_ref = invoice_item.mandate_reference
        if mandate_ref and mandate_ref not in self._mandate_cache:
            self._prefetch_mandate_data([invoice_item])
        return (self._mandate_cache.get(mandate_ref) or {}).get("iban") or invoice_item.iban or ""

    def _lookup_mandate_sign_date(
        self,
        mandate_reference: Optional[str],
        member: Optional[str],
    ) -> tuple[date, bool]:
        """
        Look up mandate sign date from database.

        Falls back to today's date if mandate not found.

        Returns:
            Tuple of (date, used_fallback: bool)
        """
        if not mandate_reference:
            frappe.logger().warning("No mandate reference provided, using today's date as sign date")
            # `getdate()` (site tz), not `date.today()` (server/UTC tz). In the late-UTC
            # window the two name different calendar days, and this date is written into
            # the XML as `DtOfSgntr`. `dues_payment_processor` already carries this fix
            # with the same reasoning -- it was a real TZ-boundary bug there, not a flake.
            return getdate(), True

        try:
            # Try to find by mandate_id first
            mandate_data = frappe.db.get_value(
                "SEPA Mandate",
                {"mandate_id": mandate_reference, "status": "Active"},
                ["sign_date", "bic", "iban", "name"],
                as_dict=True,
            )

            if mandate_data and mandate_data.sign_date:
                sign_date = getdate(mandate_data.sign_date)
                # Cache for future lookups
                self._mandate_cache[mandate_reference] = {
                    "sign_date": sign_date,
                    "bic": mandate_data.bic,
                    "iban": mandate_data.iban,
                }
                return sign_date, False

            # There is deliberately NO fallback to "another Active mandate of this
            # member" (#605). This function is asked for the signature date of ONE
            # mandate, named by `mandate_reference`, and that date is written into
            # the XML as `DtOfSgntr` for that mandate. Substituting a different
            # mandate's date -- previously the member's most recently created Active
            # one, with no purpose filter, so a donation mandate's date could be sent
            # for a dues debit -- reports a signature the debtor never gave for this
            # collection, and returned used_fallback=False, telling the caller the
            # date came from the named mandate.
            #
            # A purpose filter would not have been enough: borrowing the MEMBERSHIP
            # mandate's date is the same substitution, just harder to notice. Falling
            # through to the (today, True) return below is the honest answer, and it
            # is already the designed channel for this: `_build_transaction` counts it
            # as `missing_mandate_dates`, which strict mode turns into a batch-level
            # failure naming the problem instead of a silently wrong date.

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            frappe.logger().warning(f"Error looking up mandate sign date for {mandate_reference}: {str(e)}")

        # Fallback to today (site tz -- see the `getdate()` note above) if no mandate found
        frappe.logger().warning(
            f"Mandate {mandate_reference} (member {member}) not found as Active or has no "
            f"sign date; reporting a missing sign date rather than borrowing another mandate's"
        )
        return getdate(), True

    def _prefetch_mandate_data(self, invoices) -> None:
        """
        Pre-fetch mandate data for all invoices to prevent N+1 queries.

        Populates the mandate cache with sign dates for all mandates
        referenced in the batch.
        """
        # Get unique mandate references that need lookup
        mandate_refs_to_lookup = set()
        for invoice in invoices:
            mandate_ref = invoice.mandate_reference
            if mandate_ref and mandate_ref not in self._mandate_cache:
                mandate_refs_to_lookup.add(mandate_ref)

        if not mandate_refs_to_lookup:
            return

        # Batch fetch mandate data
        try:
            mandates = frappe.db.get_all(
                "SEPA Mandate",
                filters={
                    "mandate_id": ["in", list(mandate_refs_to_lookup)],
                    "status": "Active",
                },
                fields=["mandate_id", "sign_date", "bic", "iban", "member"],
            )

            for mandate in mandates:
                # Cached even without a sign date, so the BIC is still the mandate's;
                # _get_mandate_sign_date treats a missing date as "missing" (strict mode).
                self._mandate_cache[mandate.mandate_id] = {
                    "sign_date": getdate(mandate.sign_date) if mandate.sign_date else None,
                    "bic": mandate.bic,
                    "iban": mandate.iban,
                    "member": mandate.member,
                }

            frappe.logger().info(f"Pre-fetched {len(mandates)} mandates for SEPA XML generation")

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            frappe.logger().warning(f"Error pre-fetching mandate data: {str(e)}")

    def _get_sequence_type(self, type_str: Optional[str], invoice: Optional[str] = None) -> SEPASequenceType:
        """Convert a row's sequence type string to SEPASequenceType, or refuse.

        A blank or unknown value is NOT defaulted: FRST vs RCUR is a fact about the
        mandate's usage history, and a guessed SeqTp reaches the bank (#2839).
        A scheme value such as "CORE" says nothing about first-vs-recurring either.
        """
        type_map = {
            "FRST": SEPASequenceType.FRST,
            "RCUR": SEPASequenceType.RCUR,
            "OOFF": SEPASequenceType.OOFF,
            "FNAL": SEPASequenceType.FNAL,
        }
        if type_str not in type_map:
            # A plain raise, not frappe.throw: no message_log entry per refused row and no HTML
            # in str(e), which reaches the skip reason and the staff alert mail.
            raise frappe.ValidationError(
                _("Invoice {0}, sequence type {1}: blank or unknown, refusing to guess FRST/RCUR").format(
                    invoice or "UNKNOWN", type_str or _("(blank)")
                )
            )
        return type_map[type_str]

    def _get_local_instrument(self, batch_type: Optional[str]) -> SEPALocalInstrument:
        """Map the batch scheme (``batch_type``) to the pain.008 LclInstrm code.

        A legacy ``batch_type`` still holding a sequence value (FRST/RCUR/...)
        has no scheme meaning, so default to CORE.
        """
        mapping = {
            "CORE": SEPALocalInstrument.CORE,
            "B2B": SEPALocalInstrument.B2B,
            "COR1": SEPALocalInstrument.COR1,
        }
        return mapping.get(batch_type, SEPALocalInstrument.CORE)

    def clear_cache(self) -> None:
        """Clear the mandate cache."""
        self._mandate_cache.clear()


# Singleton instance
_adapter_instance: Optional[SEPAXMLAdapter] = None


def get_sepa_xml_adapter() -> SEPAXMLAdapter:
    """Get or create the SEPA XML adapter instance."""
    global _adapter_instance
    if _adapter_instance is None:
        _adapter_instance = SEPAXMLAdapter()
    return _adapter_instance
