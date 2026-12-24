"""
Settlement Bank Transaction Processor
Creates ERPNext Bank Transactions from Mollie Settlements

This processor bridges the gap between Mollie settlements (payouts to your bank)
and ERPNext Bank Transactions, enabling automated reconciliation of settlement
deposits against underlying Payment Entries.

Business Workflow:
1. Mollie pays out €10,000 to your bank account
2. You see the deposit in your bank statement with reference "1234.5678.90"
3. You call this processor with the bank reference
4. It creates a Bank Transaction in ERPNext
5. It links the BT to underlying Payment Entries via remarks
6. You can then use Bank Reconciliation Tool to match and reconcile

Security: Uses critical_api decorator for financial operations
Audit: Full logging of settlement processing activities
"""

from decimal import Decimal
from typing import Dict, List, Optional

import frappe
from frappe import _
from frappe.utils import getdate

from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.mollie.services.dues_payment_processor import DuesPaymentProcessor
from verenigingen.verenigingen_payments.services.settlement_cache import get_settlement_cache
from verenigingen.verenigingen_payments.utils.shared.invalid_amount_log import log_invalid_amount_once
from verenigingen.verenigingen_payments.utils.shared.money import strict_amount_value


class SettlementBankTransactionProcessor:
    """
    Process Mollie settlements into ERPNext Bank Transactions.

    Links settlement deposits to underlying Payment Entries for
    automated bank reconciliation via ERPNext Bank Reconciliation Tool.

    Uses settlement cache to work around Mollie API limitations.
    """

    def __init__(self):
        self.settlement_cache = get_settlement_cache()
        # One client, so that a run uses one token and asks for the settlements once (#4841)
        self.settlements_client = self.settlement_cache.settlements_client
        self.dues_processor = DuesPaymentProcessor()

        # Use centralized Bank Transaction creator
        from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
            get_bank_transaction_creator,
        )

        self.bank_tx_creator = get_bank_transaction_creator()

    def process_settlement_deposit(
        self, settlement_id: Optional[str] = None, bank_reference: Optional[str] = None
    ) -> Dict:
        """
        Create Bank Transaction from Mollie settlement.

        This method handles the complete workflow of converting a Mollie settlement
        (payout to your bank) into an ERPNext Bank Transaction with proper linkage
        to underlying Payment Entries.

        Args:
            settlement_id: Mollie settlement ID (e.g., "stl_jDk30akdN")
            bank_reference: Bank reference from statement (e.g., "1234.5678.90")
                           One of settlement_id or bank_reference must be provided.

        Returns:
            dict: {
                "status": "success" | "error" | "already_processed",
                "bank_transaction": str (BT name if created),
                "settlement_id": str,
                "settlement_reference": str (bank reference),
                "amount": float,
                "linked_payment_entries": int (Payment Entries that got the settlement note in this call),
                "unlinked_payments": int (payments whose Payment Entry could not get the note; call again
                    to retry). A payment without a submitted Payment Entry is in neither number.
                "link_errors": list of str (why),
                "reconciliation_details": dict with counts,
                "message": str (if already processed or error),
                "error": str (if error occurred)
            }

        Raises:
            frappe.ValidationError: If configuration is missing or invalid
            A lock error or job timeout: this settlement is then not booked by this call (#4822)

        Commits before the booking and after it, and rolls back when the booking fails, so call it
        without uncommitted work of your own.
        """
        result = {"status": "pending", "settlement_id": None, "bank_transaction": None}
        booking_started = False

        try:
            # Step 1: Lookup settlement by bank reference or ID
            settlement = self._get_settlement(settlement_id, bank_reference)
            if isinstance(settlement, dict) and settlement.get("status") == "error":
                return settlement

            result["settlement_id"] = settlement.id
            result["settlement_reference"] = settlement.reference

            # Refuse before reconciling: a NaN amount would crash the reconciliation maths, and a missing
            # one would reconcile as 0. This deliberately precedes the duplicate check (Step 4): an
            # already-booked settlement whose amount is now corrupt reports "error" (logged once),
            # and nothing is rebooked.
            settlement_amount = strict_amount_value(settlement.amount)
            if settlement_amount is None:
                # Missing or unparseable is NOT a zero: refuse, book nothing, leave the settlement
                # unprocessed so the next run retries it (#4273; ruling 2026-12-11, #4224).
                error = f"Settlement {settlement.id} has no valid amount"
                log_invalid_amount_once(
                    "Settlement Amount Invalid", f"Settlement {settlement.id}", error, "; nothing was booked."
                )
                return {"status": "error", "error": error, "settlement_id": settlement.id}

            # Step 2: Get detailed reconciliation data (use direct method to avoid re-fetching)
            reconciliation = self._reconcile_settlement_from_object(settlement)

            # Step 3: Validate configuration
            config_validation = self._validate_configuration()
            if config_validation.get("status") == "error":
                return config_validation

            bank_account = config_validation["bank_account"]
            company = config_validation["company"]

            # Step 4: Check for duplicate processing
            existing_check = self._check_existing_bank_transaction(settlement.id)
            if existing_check["exists"]:
                # Notes an earlier call could not add are added now (#4822)
                links = self._link_payment_entries(existing_check["name"], settlement.id, reconciliation)
                # Also without a new note: a note that failed keeps its Payment Entry locked until here,
                # and in a batch the calls to Mollie for the next settlement follow.
                frappe.db.commit()
                return {
                    "status": "already_processed",
                    "bank_transaction": existing_check["name"],
                    "settlement_id": settlement.id,
                    "settlement_reference": settlement.reference,
                    "message": f"Bank Transaction {existing_check['name']} already exists for this settlement",
                    **links,
                }

            # Step 5: Extract settlement financial data using centralized extractor
            from verenigingen.verenigingen_payments.utils.payment_data_extractor import (
                get_payment_data_extractor,
            )

            extractor = get_payment_data_extractor()

            # Settlement objects have similar structure to balance transactions (amount.decimal_value)
            # For now, extract manually until we add settlement-specific handling to extractor
            currency = settlement.amount.currency
            settlement_date = extractor.extract_date(settlement, field_name="settled_at")

            # Step 6: Create Bank Transaction using centralized service
            description = self._build_settlement_description(settlement, reconciliation)

            # Keeps the audit rows of the Mollie client if the booking fails and is rolled back (#4822)
            frappe.db.commit()
            booking_started = True
            bank_transaction_name = self.bank_tx_creator.create_from_settlement(
                settlement=settlement,
                bank_account=bank_account,
                company=company,
                settlement_amount=settlement_amount,
                settlement_date=settlement_date,
                currency=currency,
                description=description,
            )

            if not bank_transaction_name:
                frappe.db.rollback()
                return {
                    "status": "error",
                    "error": "Failed to create Bank Transaction",
                    "settlement_id": settlement.id,
                }

            # Step 7: Link underlying Payment Entries
            links = self._link_payment_entries(bank_transaction_name, settlement.id, reconciliation)

            # Step 8: Commit transaction to database
            frappe.db.commit()

            # Step 9: Log success
            frappe.logger().info(
                f"✅ Created Bank Transaction {bank_transaction_name} for settlement {settlement.id} "
                f"(amount: {currency} {settlement_amount}, linked PEs: {links['linked_payment_entries']})"
            )

            return {
                "status": "success",
                "bank_transaction": bank_transaction_name,
                "settlement_id": settlement.id,
                "settlement_reference": settlement.reference,
                "amount": settlement_amount,
                "currency": currency,
                **links,
                "reconciliation_details": {
                    "payments_count": reconciliation["components"]["payments"]["count"],
                    "payments_total": reconciliation["components"]["payments"]["total"],
                    "refunds_count": reconciliation["components"]["refunds"]["count"],
                    "refunds_total": reconciliation["components"]["refunds"]["total"],
                    "chargebacks_count": reconciliation["components"]["chargebacks"]["count"],
                    "chargebacks_total": reconciliation["components"]["chargebacks"]["total"],
                    "reconciled": reconciliation["reconciled"],
                    "discrepancy": reconciliation["discrepancy"],
                },
            }

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            if booking_started:
                # "error" means not booked, but the caller commits after a normal return (#4822). An
                # earlier error has no booking to undo, and a rollback would drop the audit rows.
                frappe.db.rollback()
            error_msg = str(e)
            frappe.log_error(
                title="Settlement Bank Transaction Processing Error",
                message=f"Error processing settlement deposit: {error_msg}",
            )
            return {
                "status": "error",
                "error": error_msg,
                "settlement_id": result.get("settlement_id"),
            }

    def _get_settlement(self, settlement_id: Optional[str], bank_reference: Optional[str]):
        """
        Retrieve settlement from cache by ID or bank reference.

        Uses settlement cache to work around Mollie API limitation where
        individual settlement retrieval is not supported via the standard API.

        Args:
            settlement_id: Mollie settlement ID
            bank_reference: Bank reference from statement

        Returns:
            Settlement object or error dict

        Raises:
            frappe.ValidationError: If Mollie could not be asked; that is not "not found" (#4797)
        """
        if not settlement_id and not bank_reference:
            return {
                "status": "error",
                "error": "Must provide either settlement_id or bank_reference",
            }

        # Try to get settlement from cache
        try:
            settlement = self.settlement_cache.get_settlement(
                settlement_id=settlement_id, bank_reference=bank_reference
            )
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            raise frappe.ValidationError(
                f"Settlement {settlement_id or bank_reference} could not be looked up: "
                f"the settlements could not be fetched from Mollie ({e})"
            ) from e

        if not settlement:
            # Not found even after cache refresh
            identifier = settlement_id or bank_reference
            return {
                "status": "error",
                "error": f"Settlement not found: {identifier}. "
                "Note: Only settlements from the last 90 days are available.",
            }

        return settlement

    def _reconcile_settlement_from_object(self, settlement) -> Dict:
        """
        Reconcile a settlement using an existing settlement object.

        This avoids the API limitation where individual settlements cannot be retrieved.

        Args:
            settlement: Settlement object from cache

        Returns:
            Dict with reconciliation results
        """
        # Get all components (these endpoints work fine)
        payments = self.settlements_client.list_settlement_payments(settlement.id)
        refunds = self.settlements_client.list_settlement_refunds(settlement.id)
        chargebacks = self.settlements_client.list_settlement_chargebacks(settlement.id)
        captures = self.settlements_client.list_settlement_captures(settlement.id)

        # Calculate totals
        payment_total = sum(Decimal(p.get("settlementAmount", {}).get("value", "0")) for p in payments)
        refund_total = sum(Decimal(r.get("settlementAmount", {}).get("value", "0")) for r in refunds)
        chargeback_total = sum(Decimal(c.get("settlementAmount", {}).get("value", "0")) for c in chargebacks)
        capture_total = sum(
            c.settlement_amount.decimal_value
            for c in captures
            if c.settlement_amount and hasattr(c.settlement_amount, "decimal_value")
        )

        # Calculate expected vs actual
        calculated_total = payment_total - refund_total - chargeback_total

        actual_amount = Decimal("0")
        if settlement.amount and hasattr(settlement.amount, "decimal_value"):
            actual_amount = settlement.amount.decimal_value

        discrepancy = actual_amount - calculated_total

        reconciliation = {
            "settlement_id": settlement.id,
            "status": settlement.status,
            "reference": settlement.reference,
            "components": {
                "payments": {"count": len(payments), "total": float(payment_total)},
                "refunds": {"count": len(refunds), "total": float(refund_total)},
                "chargebacks": {"count": len(chargebacks), "total": float(chargeback_total)},
                "captures": {"count": len(captures), "total": float(capture_total)},
            },
            "calculated_total": float(calculated_total),
            "actual_amount": float(actual_amount),
            "discrepancy": float(discrepancy),
            "reconciled": abs(discrepancy) < Decimal("0.01"),
            "revenue": float(settlement.get_total_revenue()),
            "costs": float(settlement.get_total_costs()),
            "reconciled_at": frappe.utils.now(),
            # For the notes: asking Mollie again after the booking would keep others waiting for it (#4822)
            "payments": payments,
        }

        # Log discrepancy if exists
        if not reconciliation["reconciled"]:
            frappe.logger().warning(f"⚠️ Settlement {settlement.id} has discrepancy: €{abs(discrepancy):.2f}")

        return reconciliation

    def _validate_configuration(self) -> Dict:
        """
        Validate Mollie and ERPNext configuration for settlement processing.

        Uses centralized MollieConfigurationService with comprehensive GL account validation.

        Returns:
            dict: Configuration details or error
        """
        from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

        try:
            # Use centralized validation from configuration service
            mollie_config = get_mollie_config()
            validation_result = mollie_config.validate_all_mollie_accounts(raise_on_error=False)

            if not validation_result["valid"]:
                # Log detailed validation errors
                for error in validation_result["errors"]:
                    frappe.log_error(
                        title="Settlement Processing Configuration Error",
                        message=f"Mollie GL Account validation failed: {error}",
                    )

                # Return first error for immediate feedback
                return {
                    "status": "error",
                    "error": f"Configuration validation failed: {', '.join(validation_result['errors'])}",
                }

            # Get Mollie bank account GL (now validated)
            mollie_bank_account_gl = mollie_config.get_bank_account_gl()

            # Get Bank Account linked to GL Account
            bank_account = frappe.db.get_value("Bank Account", {"account": mollie_bank_account_gl}, "name")

            if not bank_account:
                return {
                    "status": "error",
                    "error": f"No Bank Account found linked to GL Account '{mollie_bank_account_gl}'. "
                    f"Please create a Bank Account record and link it to this account.",
                }

            # Get company
            verenigingen_settings = frappe.get_single("Verenigingen Settings")
            company = verenigingen_settings.company or frappe.defaults.get_global_default("company")

            if not company:
                return {"status": "error", "error": "No company configured for settlement processing"}

            return {
                "status": "valid",
                "mollie_bank_account_gl": mollie_bank_account_gl,
                "bank_account": bank_account,
                "company": company,
            }

        except frappe.ValidationError as e:
            # MollieConfigurationService throws ValidationError for missing config
            return {"status": "error", "error": str(e)}

    def _check_existing_bank_transaction(self, settlement_id: str) -> Dict:
        """
        Check if Bank Transaction already exists for this settlement.

        Args:
            settlement_id: Mollie settlement ID

        Returns:
            dict: {"exists": bool, "name": str or None}
        """
        # A cancelled row frees its #1267 key (#2626), so it must not count as "already processed".
        existing_bt = frappe.db.get_value(
            "Bank Transaction", {"reference_number": settlement_id, "docstatus": ["!=", 2]}, "name"
        )

        return {"exists": bool(existing_bt), "name": existing_bt}

    def _build_settlement_description(self, settlement, reconciliation: Dict) -> str:
        """
        Build human-readable description for Bank Transaction.

        Args:
            settlement: Mollie settlement object
            reconciliation: Settlement reconciliation details

        Returns:
            str: Description text
        """
        components = reconciliation["components"]
        parts = []

        if components["payments"]["count"] > 0:
            parts.append(f"{components['payments']['count']} payments")
        if components["refunds"]["count"] > 0:
            parts.append(f"{components['refunds']['count']} refunds")
        if components["chargebacks"]["count"] > 0:
            parts.append(f"{components['chargebacks']['count']} chargebacks")

        component_str = ", ".join(parts) if parts else "no transactions"

        # Add discrepancy (Mollie fees) if present
        description = f"Mollie settlement {settlement.reference} ({component_str})"

        discrepancy = reconciliation.get("discrepancy", 0)
        if abs(discrepancy) >= 0.01:
            # Show as negative if settlement is less than gross (normal case - fees deducted)
            fee_amount = abs(discrepancy)
            description += f" | Fees: EUR {fee_amount:.2f}"

        return description

    def _link_payment_entries(
        self, bank_transaction_name: str, settlement_id: str, reconciliation: Dict
    ) -> Dict:
        """
        Find Payment Entries from this settlement and add settlement metadata.

        We can't auto-reconcile them here because ERPNext Bank Reconciliation Tool
        requires manual matching, but we add metadata to Payment Entry remarks
        to help with the reconciliation process.

        A note that cannot be added does not undo the booking: it is counted and explained in the
        result, and the next call for this settlement tries again (#4822).

        Args:
            bank_transaction_name: Bank Transaction of the settlement
            settlement_id: Mollie settlement ID
            reconciliation: Settlement reconciliation details, with the payments of the settlement

        Returns:
            dict: linked_payment_entries, unlinked_payments and link_errors, as described at
            process_settlement_deposit

        Raises:
            Lock errors and job timeouts, because the Bank Transaction may be rolled back
            frappe.ValidationError: If the Bank Transaction is gone
        """
        # Code that runs on every document can drop a deadlock, which rolls back the booking too.
        if not frappe.db.exists("Bank Transaction", bank_transaction_name):
            raise frappe.ValidationError(
                f"The booking of settlement {settlement_id} was rolled back by the database. Please try again."
            )

        linked, errors = 0, []
        note = f"[Mollie Settlement: {settlement_id}, Bank Transaction: {bank_transaction_name}]"
        for payment in reconciliation["payments"]:
            payment_id = payment.get("id")
            try:
                linked += self._add_settlement_note(payment_id, note)
            except NON_RESUMABLE_DB_ERRORS:
                raise
            except Exception as e:
                reraise_if_job_timeout(e)
                errors.append(f"Payment {payment_id}: {e}")

        if errors:
            frappe.log_error(
                title="Settlement Notes Missing",
                message=f"Settlement {settlement_id}, Bank Transaction {bank_transaction_name}: "
                f"{len(errors)} of {len(reconciliation['payments'])} payments did not get the settlement note "
                "on their Payment Entry. Process the settlement again to retry.\n" + "\n".join(errors),
            )

        return {"linked_payment_entries": linked, "unlinked_payments": len(errors), "link_errors": errors}

    def _add_settlement_note(self, payment_id: str, note: str) -> bool:
        """Add the note to the submitted Payment Entry of this payment; False if there is nothing to add."""
        entry = frappe.db.get_value(
            "Payment Entry", {"reference_no": payment_id, "docstatus": 1}, ["name", "remarks"], as_dict=True
        )
        if not entry or note in (entry.remarks or ""):
            return False

        # Read again under a lock and write one column: during the calls to Mollie a colleague may have
        # cleared or cancelled this entry, and saving the whole document would undo that (#4822).
        entry = frappe.db.get_value(
            "Payment Entry",
            {"name": entry.name, "docstatus": 1},
            ["name", "remarks"],
            as_dict=True,
            for_update=True,
        )
        if not entry or note in (entry.remarks or ""):
            return False

        frappe.db.set_value(
            "Payment Entry", entry.name, "remarks", f"{entry.remarks or ''}\n{note}", update_modified=False
        )
        return True

    def _log_stopped_batch(self, settlement_ids: List[str], results: List[Dict], error: Exception) -> None:
        """Log what a stopped batch did (#4822).

        Error Log is a MyISAM table, so the row survives the rollback of the caller. No commit here: the
        settlement the batch stopped at may be half booked.
        """
        done, not_done = [], []
        for settlement_id, result in zip(settlement_ids, results):
            (not_done if result["status"] == "error" else done).append(
                f"{settlement_id} ({result['status']})"
            )
        rest = settlement_ids[len(results) :]
        frappe.log_error(
            title="Settlement Batch Stopped",
            message=f"The batch stopped {f'at settlement {rest[0]}' if rest else 'after the last settlement'}: "
            f"{type(error).__name__}: {error}\n"
            f"Done: {', '.join(done) or 'none'}\n"
            f"Not done: {', '.join(not_done + rest) or 'none'}\n"
            "Run the batch again to continue.",
        )

    def batch_process_recent_settlements(self, days: int = 7) -> Dict:
        """
        Batch process all recent settlements into Bank Transactions.

        Useful for catching up on settlements that weren't processed automatically.

        Each settlement is committed before the next one starts. A lock error or job timeout stops the
        batch: the settlements before it stay booked, the current one and the rest are not booked, and
        running the batch again continues with those (#4822). The Error Log then says which are which.

        Args:
            days: Number of days to look back (default: 7)

        Returns:
            dict: Batch processing results
        """
        from datetime import datetime, timedelta

        end_date = datetime.now()
        start_date = end_date - timedelta(days=days)

        settlements = self.settlements_client.list_settlements(from_date=start_date, until_date=end_date)

        result = {
            "total_settlements": len(settlements),
            "processed": 0,
            "already_processed": 0,
            "errors": 0,
            "unlinked_payments": 0,
            "results": [],
        }

        # Only process settled (paid out) settlements
        paid_out = [settlement.id for settlement in settlements if settlement.status == "paidout"]
        try:
            for settlement_id in paid_out:
                process_result = self.process_settlement_deposit(settlement_id=settlement_id)

                result["results"].append(process_result)
                result["unlinked_payments"] += process_result.get("unlinked_payments", 0)

                if process_result["status"] == "success":
                    result["processed"] += 1
                elif process_result["status"] == "already_processed":
                    result["already_processed"] += 1
                elif process_result["status"] == "error":
                    result["errors"] += 1
        except Exception as e:
            try:
                self._log_stopped_batch(paid_out, result["results"], e)
            except Exception:
                # The caller needs the error that stopped the batch, not this one
                frappe.logger().error("The stopped settlement batch could not be reported", exc_info=True)
            raise

        frappe.logger().info(
            f"✅ Batch settlement processing complete: "
            f"{result['processed']} processed, "
            f"{result['already_processed']} already processed, "
            f"{result['errors']} errors, "
            f"{result['unlinked_payments']} payments without a note"
        )

        return result
