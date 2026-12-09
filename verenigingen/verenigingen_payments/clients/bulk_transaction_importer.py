"""
Mollie Bulk Transaction Importer
Hybrid bulk import: settlements (net) plus refunds/chargebacks, no gross payments (#4009)
"""

from datetime import datetime, timezone
from typing import Dict, List, Optional

import frappe
from frappe import _
from frappe.utils import formatdate, getdate

from verenigingen.utils.security.api_security_framework import OperationType, critical_api
from verenigingen.utils.sql_like import escape_sql_like_wildcards
from verenigingen.utils.validation.iban_validator import validate_iban

from ..core.compliance.audit_trail import AuditEventType, AuditSeverity, ImmutableAuditTrail as AuditTrail
from ..core.mollie_base_client import MollieBaseClient
from ..utils.bank_transaction_reference_key import SYSTEM_ISSUED_FIELDNAME
from ..utils.timezone_utils import ensure_timezone_aware, mollie_timestamp_to_local_date
from .balances_client import BalancesClient
from .payments_client import PaymentsClient
from .settlements_client import SettlementsClient


class BulkTransactionImporter(MollieBaseClient):
    """
    Bulk transaction importer for Mollie backend data

    Provides:
    - Hybrid data fetching (settlements + their refunds/chargebacks)
    - Historical transaction backfill
    - Gap detection and reconciliation
    - Integration with existing reconciliation engine
    - Performance-optimized bulk processing
    """

    def __init__(self):
        """Initialize bulk importer with required clients"""
        super().__init__()
        self.audit_trail = AuditTrail()

        # Initialize API clients
        self.balances_client = BalancesClient()
        self.settlements_client = SettlementsClient()
        self.payments_client = PaymentsClient()

        # Track import state
        self.import_id = None
        self.start_time = None
        self.errors = []
        self.warnings = []
        self.imported_transactions = []

    def import_transactions(
        self,
        from_date: datetime,
        to_date: datetime,
        import_strategy: str = "hybrid",
        company: Optional[str] = None,
        bank_account: Optional[str] = None,
    ) -> Dict:
        """
        Import transactions for a date range using specified strategy

        Args:
            from_date: Start date for import
            to_date: End date for import
            import_strategy: "settlements", "payments", or "hybrid". "hybrid" is the
                settlements (net) plus their refunds and chargebacks and NO gross payments:
                a payment is already inside its settlement, so booking both counted every
                payment twice, and a payments listing also holds failed ones (#4009).
            company: Company to import for
            bank_account: Bank account to link transactions to

        Returns:
            Dict with import results
        """
        # Ensure dates are timezone-aware before using them
        from ..utils.timezone_utils import ensure_timezone_aware

        from_date = ensure_timezone_aware(from_date)
        to_date = ensure_timezone_aware(to_date)

        self.import_id = frappe.generate_hash(length=10)
        self.start_time = datetime.now()
        self.errors = []
        self.warnings = []
        self.imported_transactions = []

        self.audit_trail.log_event(
            AuditEventType.SETTLEMENT_PROCESSED,
            AuditSeverity.INFO,
            f"Starting bulk transaction import: {self.import_id}",
            details={
                "from_date": from_date.isoformat(),
                "to_date": to_date.isoformat(),
                "strategy": import_strategy,
            },
        )

        results = {
            "import_id": self.import_id,
            "start_time": self.start_time.isoformat(),
            "strategy": import_strategy,
            "company": company,  # ✅ Add missing company parameter
            "bank_account": bank_account,  # ✅ Add missing bank_account parameter
            "date_range": {"from": from_date.isoformat(), "to": to_date.isoformat()},
            "status": "in_progress",
            "transactions": {
                "settlements_imported": 0,
                "payments_imported": 0,
                "reversals_imported": 0,
                "duplicates_skipped": 0,
                "errors": 0,
            },
        }

        try:
            if import_strategy in ["settlements", "hybrid"]:
                # Import settlement/balance transaction data
                settlement_results = self._import_settlement_data(from_date, to_date, company, bank_account)
                results["transactions"]["settlements_imported"] = settlement_results.get("imported", 0)

                if settlement_results.get("errors"):
                    self.errors.extend(settlement_results["errors"])
                if settlement_results.get("warnings"):
                    self.warnings.extend(settlement_results["warnings"])

            if import_strategy == "hybrid":
                # Refunds and chargebacks are not in the settlement net as separate rows
                reversal_results = self._import_reversal_data(from_date, to_date, company, bank_account)
                results["transactions"]["reversals_imported"] = reversal_results.get("imported", 0)

                if reversal_results.get("errors"):
                    self.errors.extend(reversal_results["errors"])

            if import_strategy == "payments":
                # Import individual payment data
                payment_results = self._import_payment_data(from_date, to_date, company, bank_account)
                results["transactions"]["payments_imported"] = payment_results.get("imported", 0)
                results["transactions"]["duplicates_skipped"] += payment_results.get("duplicates_skipped", 0)

                if payment_results.get("errors"):
                    self.errors.extend(payment_results["errors"])
                if payment_results.get("warnings"):
                    self.warnings.extend(payment_results["warnings"])

            # Determine overall status
            if self.errors:
                results["status"] = "completed_with_errors"
            elif self.warnings:
                results["status"] = "completed_with_warnings"
            else:
                results["status"] = "completed"

        except Exception as e:
            results["status"] = "failed"
            results["error"] = str(e)
            self.errors.append(str(e))

            self.audit_trail.log_event(
                AuditEventType.ERROR_OCCURRED,
                AuditSeverity.ERROR,
                f"Bulk import failed: {str(e)}",
                details={"import_id": self.import_id},
            )

        finally:
            # Finalize results
            results["end_time"] = datetime.now().isoformat()
            results["duration_seconds"] = (datetime.now() - self.start_time).total_seconds()
            results["errors"] = self.errors
            results["warnings"] = self.warnings
            results["transactions"]["total_imported"] = (
                results["transactions"]["settlements_imported"]
                + results["transactions"]["payments_imported"]
                + results["transactions"]["reversals_imported"]
            )
            results["transactions"]["errors"] = len(self.errors)

            self._save_import_record(results)

        return results

    def _import_settlement_data(
        self,
        from_date: datetime,
        to_date: datetime,
        company: Optional[str] = None,
        bank_account: Optional[str] = None,
    ) -> Dict:
        """
        Import settlement/balance transaction data for bulk historical import

        Args:
            from_date: Start date
            to_date: End date
            company: Company to import for
            bank_account: Bank account to link to

        Returns:
            Dict with settlement import results
        """
        results = {"imported": 0, "skipped": 0, "errors": [], "warnings": []}

        try:
            # Get settlements for the date range
            settlements = self.settlements_client.get_settlements_by_date_range(
                from_date.strftime("%Y-%m-%d"), to_date.strftime("%Y-%m-%d")
            )

            frappe.logger().info(f"Found {len(settlements)} settlements for bulk import")

            for settlement in settlements:
                try:
                    # Process each settlement
                    settlement_result = self._process_settlement_for_import(settlement, company, bank_account)

                    if settlement_result.get("imported"):
                        results["imported"] += settlement_result["imported"]
                    if settlement_result.get("skipped"):
                        results["skipped"] += settlement_result["skipped"]
                    if settlement_result.get("error"):
                        # A skip for a legitimate reason carries no "error"; a failed
                        # creation does, and must turn the run completed_with_errors (#3011).
                        results["errors"].append(settlement_result["error"])

                except Exception as e:
                    error_msg = f"Error processing settlement {settlement.get('id', 'unknown')}: {str(e)}"
                    results["errors"].append(error_msg)
                    frappe.log_error(error_msg, "Bulk Settlement Import")

        except Exception as e:
            results["errors"].append(f"Settlement data import failed: {str(e)}")
            frappe.log_error(f"Settlement bulk import error: {str(e)}", "Bulk Transaction Import")

        return results

    def _import_payment_data(
        self,
        from_date: datetime,
        to_date: datetime,
        company: Optional[str] = None,
        bank_account: Optional[str] = None,
    ) -> Dict:
        """
        Import individual payment data for detailed transaction records

        Args:
            from_date: Start date
            to_date: End date
            company: Company to import for
            bank_account: Bank account to link to

        Returns:
            Dict with payment import results
        """
        results = {"imported": 0, "duplicates_skipped": 0, "errors": [], "warnings": []}

        try:
            # Convert naive datetime objects to timezone-aware (UTC) for proper comparison
            from datetime import timezone

            # Handle timezone conversion with logging for audit trail
            if from_date.tzinfo is None:
                from_date_tz = from_date.replace(tzinfo=timezone.utc)
                frappe.logger().info(f"Converting naive from_date {from_date} to UTC: {from_date_tz}")
            else:
                from_date_tz = from_date

            if to_date.tzinfo is None:
                to_date_tz = to_date.replace(tzinfo=timezone.utc)
                frappe.logger().info(f"Converting naive to_date {to_date} to UTC: {to_date_tz}")
            else:
                to_date_tz = to_date

            # Get payments for the date range
            payments = self.payments_client.list_payments(from_date=from_date_tz, to_date=to_date_tz)

            frappe.logger().info(f"Found {len(payments)} payments for bulk import")

            # Process in batches for large datasets
            batch_size = 100  # Process 100 transactions at a time
            total_batches = (len(payments) + batch_size - 1) // batch_size

            for batch_num in range(total_batches):
                start_idx = batch_num * batch_size
                end_idx = min((batch_num + 1) * batch_size, len(payments))
                batch_payments = payments[start_idx:end_idx]

                frappe.logger().info(
                    f"Processing batch {batch_num + 1}/{total_batches} ({len(batch_payments)} payments)"
                )

                for payment in batch_payments:
                    try:
                        # Create transaction data for duplicate checking. "date" must be the
                        # day _create_bank_transaction_from_payment stores (site-local, #2192).
                        created_at = datetime.fromisoformat(
                            payment.get("createdAt", "").replace("Z", "+00:00")
                        )
                        transaction_data = {
                            "custom_mollie_payment_id": payment.get("id"),
                            "date": mollie_timestamp_to_local_date(created_at),
                            # Rows imported before #2192 carry the UTC day.
                            "legacy_utc_date": ensure_timezone_aware(created_at)
                            .astimezone(timezone.utc)
                            .date(),
                            "deposit": (
                                float(payment.get("amount", {}).get("value", "0"))
                                if float(payment.get("amount", {}).get("value", "0")) > 0
                                else 0
                            ),
                            "withdrawal": (
                                abs(float(payment.get("amount", {}).get("value", "0")))
                                if float(payment.get("amount", {}).get("value", "0")) < 0
                                else 0
                            ),
                            "reference_number": payment.get("id"),
                        }

                        # Enhanced duplicate detection
                        if self._validate_duplicate_transaction(transaction_data, bank_account, company):
                            results["duplicates_skipped"] += 1
                            continue

                        # Process payment for import
                        payment_result = self._process_payment_for_import(payment, company, bank_account)

                        if payment_result.get("imported"):
                            results["imported"] += 1
                            self.imported_transactions.append(payment_result["transaction"])
                        elif payment_result.get("error"):
                            results["errors"].append(payment_result["error"])

                    except (ValueError, TypeError) as e:
                        error_msg = (
                            f"Data validation error for payment {payment.get('id', 'unknown')}: {str(e)}"
                        )
                        results["errors"].append(error_msg)
                        frappe.log_error(error_msg, "Payment Data Validation")
                    except frappe.PermissionError as e:
                        error_msg = (
                            f"Permission error processing payment {payment.get('id', 'unknown')}: {str(e)}"
                        )
                        results["errors"].append(error_msg)
                        frappe.log_error(error_msg, "Payment Permission Error")
                    except Exception as e:
                        error_msg = (
                            f"Unexpected error processing payment {payment.get('id', 'unknown')}: {str(e)}"
                        )
                        results["errors"].append(error_msg)
                        frappe.log_error(error_msg, "Bulk Payment Import")

                # Commit batch to database
                frappe.db.commit()
                frappe.logger().info(f"Completed batch {batch_num + 1}/{total_batches}")

        except (ConnectionError, TimeoutError) as e:
            results["errors"].append(f"Network error during payment import: {str(e)}")
            frappe.log_error(f"Network error in payment bulk import: {str(e)}", "Bulk Payment Network Error")
        except frappe.ValidationError as e:
            results["errors"].append(f"Validation error: {str(e)}")
            frappe.log_error(f"Validation error in payment bulk import: {str(e)}", "Bulk Payment Validation")
        except Exception as e:
            results["errors"].append(f"Payment data import failed: {str(e)}")
            frappe.log_error(f"Payment bulk import error: {str(e)}", "Bulk Transaction Import")

        return results

    def _import_reversal_data(
        self,
        from_date: datetime,
        to_date: datetime,
        company: Optional[str] = None,
        bank_account: Optional[str] = None,
    ) -> Dict:
        """
        Import the refunds and chargebacks of the settlements in the date range (#4009).

        Each becomes a withdrawal keyed by ``build_reversal_key(paymentId, type, own id)``,
        the key the webhook and balance-transaction paths use, so a re-import (or the same
        refund arriving by another route) is recognised and never swallowed as its payment.
        """
        results = {"imported": 0, "errors": []}
        try:
            settlements = self.settlements_client.get_settlements_by_date_range(
                from_date.strftime("%Y-%m-%d"), to_date.strftime("%Y-%m-%d")
            )
            for settlement in settlements:
                settlement_id = settlement.get("id")
                listings = (
                    ("refund", self.settlements_client.list_settlement_refunds(settlement_id)),
                    ("chargeback", self.settlements_client.list_settlement_chargebacks(settlement_id)),
                )
                for reversal_type, reversals in listings:
                    for reversal in reversals:
                        self._import_one_reversal(reversal_type, reversal, company, bank_account, results)
        except Exception as e:
            results["errors"].append(f"Reversal data import failed: {str(e)}")
            frappe.log_error(title="Bulk Reversal Import", message=str(e))

        return results

    def _import_one_reversal(
        self, reversal_type: str, reversal: Dict, company, bank_account, results: Dict
    ) -> None:
        """Book one refund/chargeback as a withdrawal; record the outcome in ``results``."""
        from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import (
            build_reversal_key,
        )

        reversal_id = reversal.get("id")
        # A refund that failed or was canceled moved no money.
        if reversal.get("status") in ("failed", "canceled"):
            return
        if not (reversal_id and reversal.get("paymentId") and reversal.get("createdAt")):
            results["errors"].append(f"Incomplete {reversal_type} {reversal_id or 'unknown'}")
            return

        try:
            company, bank_account = self._resolve_import_target(company, bank_account)
            if not bank_account:
                results["errors"].append(f"No bank account found for {reversal_type} {reversal_id}")
                return

            self._validate_mollie_custom_fields()
            from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
                get_bank_transaction_creator,
            )

            created_at = datetime.fromisoformat(reversal["createdAt"].replace("Z", "+00:00"))
            name = get_bank_transaction_creator().create_from_dict(
                transaction_data={
                    "date": mollie_timestamp_to_local_date(created_at),
                    # Mollie states a reversal's amount as a positive value; it leaves the account.
                    "amount": -abs(float(reversal.get("amount", {}).get("value", "0"))),
                    "currency": reversal.get("amount", {}).get("currency", "EUR"),
                    "description": f"Mollie {reversal_type} {reversal_id} of {reversal['paymentId']}",
                    "reference_number": build_reversal_key(reversal["paymentId"], reversal_type, reversal_id),
                    SYSTEM_ISSUED_FIELDNAME: 1,  # a Mollie reversal key (#1349)
                    "custom_mollie_import_source": "Bulk Import",
                    "custom_import_batch_id": self.import_id,
                },
                bank_account=bank_account,
                company=company,
                source_type="Mollie Bulk Reversal Import",
            )
            if name:
                results["imported"] += 1
            else:
                results["errors"].append(
                    f"Failed to create bank transaction for {reversal_type} {reversal_id}"
                )
        except Exception as e:
            results["errors"].append(f"Error processing {reversal_type} {reversal_id}: {str(e)}")
            frappe.log_error(title="Bulk Reversal Import", message=f"{reversal_type} {reversal_id}: {e}")

    def _process_settlement_for_import(
        self, settlement: Dict, company: Optional[str] = None, bank_account: Optional[str] = None
    ) -> Dict:
        """
        Process a single settlement for import

        Args:
            settlement: Settlement data from Mollie API
            company: Company to import for
            bank_account: Bank account to link to

        Returns:
            Dict with processing results
        """
        result = {"imported": 0, "skipped": 0}

        try:
            settlement_id = settlement.get("id")
            settlement_date = settlement.get("settledAt")

            if not settlement_date:
                return {"skipped": 1, "reason": "No settlement date"}

            # Parse settlement date
            from datetime import datetime

            settled_at = datetime.fromisoformat(settlement_date.replace("Z", "+00:00"))

            # Create Bank Transaction for the settlement
            bank_transaction = self._create_bank_transaction_from_settlement(
                settlement, settled_at, company, bank_account
            )

            if bank_transaction:
                result["imported"] = 1
                result["transaction"] = bank_transaction.name

                # Log successful import
                frappe.logger().info(
                    f"Imported settlement {settlement_id} as Bank Transaction {bank_transaction.name}"
                )
            else:
                result["skipped"] = 1
                result["reason"] = "Failed to create bank transaction"
                result["error"] = f"Failed to create bank transaction for settlement {settlement_id}"

        except Exception as e:
            frappe.log_error(f"Settlement processing error: {str(e)}", "Bulk Settlement Processing")
            result["error"] = str(e)

        return result

    def _process_payment_for_import(
        self, payment: Dict, company: Optional[str] = None, bank_account: Optional[str] = None
    ) -> Dict:
        """
        Process a single payment for import

        Args:
            payment: Payment data from Mollie API
            company: Company to import for
            bank_account: Bank account to link to

        Returns:
            Dict with processing results
        """
        result = {"imported": False}

        try:
            payment_id = payment.get("id")
            created_at = payment.get("createdAt")

            if not created_at:
                return {"error": "No payment date"}

            # Parse payment date
            payment_date = datetime.fromisoformat(created_at.replace("Z", "+00:00"))

            # Create Bank Transaction for the payment
            bank_transaction = self._create_bank_transaction_from_payment(
                payment, payment_date, company, bank_account
            )

            if bank_transaction:
                result["imported"] = True
                result["transaction"] = bank_transaction.name

                frappe.logger().info(
                    f"Imported payment {payment_id} as Bank Transaction {bank_transaction.name}"
                )
            else:
                result["error"] = f"Failed to create bank transaction for payment {payment_id}"

        except Exception as e:
            frappe.log_error(f"Payment processing error: {str(e)}", "Bulk Payment Processing")
            result["error"] = str(e)

        return result

    def _create_bank_transaction_from_settlement(
        self,
        settlement: Dict,
        settlement_date: datetime,
        company: Optional[str] = None,
        bank_account: Optional[str] = None,
    ) -> Optional[object]:
        """
        Create Bank Transaction from settlement data

        Args:
            settlement: Settlement data from Mollie
            settlement_date: When settlement occurred
            company: Company to link to
            bank_account: Bank account to link to

        Returns:
            Bank Transaction document or None
        """
        try:
            company, bank_account = self._resolve_import_target(company, bank_account)

            if not bank_account:
                frappe.logger().warning("No bank account found for settlement import")
                return None

            # Validate custom fields exist before using them
            self._validate_mollie_custom_fields()

            # Create Bank Transaction using centralized service
            from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
                get_bank_transaction_creator,
            )

            creator = get_bank_transaction_creator()
            bank_transaction_name = creator.create_from_dict(
                transaction_data={
                    "date": mollie_timestamp_to_local_date(settlement_date),
                    "amount": float(settlement.get("amount", {}).get("value", "0")),
                    "currency": settlement.get("amount", {}).get("currency", "EUR"),
                    "description": f"Mollie Settlement {settlement.get('reference', settlement.get('id', ''))}",
                    "reference_number": settlement.get("id"),
                    # Mollie-specific custom fields
                    SYSTEM_ISSUED_FIELDNAME: 1,  # a Mollie settlement id (#1349)
                    "custom_mollie_settlement_id": settlement.get("id"),
                    "custom_mollie_reference": settlement.get("reference"),
                    "custom_mollie_import_source": "Bulk Import",
                    "custom_import_batch_id": self.import_id,
                },
                bank_account=bank_account,
                company=company,
                source_type="Mollie Bulk Settlement Import",
            )

            if not bank_transaction_name:
                frappe.logger().error("Failed to create Bank Transaction from settlement")
                return None

            # Return the created Bank Transaction document
            bank_transaction = frappe.get_doc("Bank Transaction", bank_transaction_name)
            return bank_transaction

        except Exception as e:
            frappe.log_error(
                f"Error creating bank transaction from settlement: {str(e)}", "Bulk Settlement Import"
            )
            return None

    def _create_bank_transaction_from_payment(
        self,
        payment: Dict,
        payment_date: datetime,
        company: Optional[str] = None,
        bank_account: Optional[str] = None,
    ) -> Optional[object]:
        """
        Create Bank Transaction from individual payment data

        Args:
            payment: Payment data from Mollie
            payment_date: When payment occurred
            company: Company to link to
            bank_account: Bank account to link to

        Returns:
            Bank Transaction document or None
        """
        try:
            company, bank_account = self._resolve_import_target(company, bank_account)

            if not bank_account:
                frappe.logger().warning("No bank account found for payment import")
                return None

            # Determine amount and direction
            amount = float(payment.get("amount", {}).get("value", "0"))

            # Extract consumer details for iDEAL and other payment methods
            consumer_name = None
            consumer_account = None
            consumer_iban = None
            payment_details = payment.get("details", {})

            if payment.get("method") == "ideal" and payment_details:
                consumer_name = payment_details.get("consumerName")
                consumer_account = payment_details.get("consumerAccount")
                # iDEAL's consumerAccount is a valid IBAN; populate consumer_iban
                # for consistency with the banktransfer/directdebit branches below
                # (previously iDEAL was the only method that left bank_party_iban
                # unset even though it always supplies an IBAN).
                consumer_iban = (
                    consumer_account
                    if (consumer_account and validate_iban(consumer_account)["valid"])
                    else None
                )
            elif payment.get("method") == "banktransfer" and payment_details:
                # Use standard Mollie API field names (not bankHolderName/bankAccount)
                consumer_name = payment_details.get("consumerName")
                consumer_account = payment_details.get("consumerAccount")
                consumer_iban = (
                    consumer_account
                    if (consumer_account and validate_iban(consumer_account)["valid"])
                    else None
                )
            elif payment.get("method") == "directdebit" and payment_details:
                consumer_name = payment_details.get("consumerName")
                consumer_account = payment_details.get("consumerAccount")
                consumer_account_raw = payment_details.get("consumerAccount")
                consumer_iban = (
                    consumer_account_raw
                    if (consumer_account_raw and validate_iban(consumer_account_raw)["valid"])
                    else None
                )

            # Determine party information and attempt member matching
            party_type = None
            party = None

            # Try to match with existing Member based on IBAN or name
            if consumer_iban or consumer_account:
                matched_member = self._find_member_by_payment_details(
                    consumer_name, consumer_iban or consumer_account
                )
                if matched_member:
                    party_type = "Member"
                    party = matched_member

            # Validate custom fields exist before using them
            self._validate_mollie_custom_fields()

            # Create Bank Transaction using centralized service
            from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
                get_bank_transaction_creator,
            )

            creator = get_bank_transaction_creator()
            bank_transaction_name = creator.create_from_dict(
                transaction_data={
                    "date": mollie_timestamp_to_local_date(payment_date),
                    "amount": amount,  # Positive=deposit, negative=withdrawal
                    "currency": payment.get("amount", {}).get("currency", "EUR"),
                    "description": payment.get("description", f"Mollie Payment {payment.get('id', '')}"),
                    "reference_number": payment.get("id"),
                    # Standard Bank Transaction party fields
                    "party_type": party_type,
                    "party": party,
                    "bank_party_name": consumer_name,
                    "bank_party_iban": consumer_iban,
                    "bank_party_account_number": consumer_account,
                    # Mollie-specific custom fields
                    SYSTEM_ISSUED_FIELDNAME: 1,  # a Mollie payment id (#1349)
                    "custom_mollie_payment_id": payment.get("id"),
                    "custom_mollie_status": payment.get("status"),
                    "custom_mollie_method": payment.get("method"),
                    "custom_mollie_import_source": "Bulk Import",
                    "custom_import_batch_id": self.import_id,
                },
                bank_account=bank_account,
                company=company,
                source_type="Mollie Bulk Payment Import",
            )

            if not bank_transaction_name:
                frappe.logger().error("Failed to create Bank Transaction from payment")
                return None

            # Return the created Bank Transaction document
            bank_transaction = frappe.get_doc("Bank Transaction", bank_transaction_name)
            return bank_transaction

        except Exception as e:
            frappe.log_error(f"Error creating bank transaction from payment: {str(e)}", "Bulk Payment Import")
            return None

    def _check_existing_payment_transaction(
        self, payment: Dict, bank_account: Optional[str] = None, company: Optional[str] = None
    ) -> bool:
        """
        Check if a payment has already been imported to avoid duplicates

        Args:
            payment: Payment data from Mollie
            bank_account: Bank account the payment would be imported to (#2694); a row
                on another account, or a cancelled one, is not an import. Defaults to
                the writer's account (company default, else first).
            company: See ``bank_account``.

        Returns:
            True if payment already exists, False otherwise
        """
        try:
            payment_id = payment.get("id")
            if not payment_id:
                return False

            scope = self._duplicate_scope(bank_account, company)
            return bool(
                frappe.db.exists(
                    "Bank Transaction",
                    {**self._live_row_filters("custom_mollie_payment_id", payment_id, scope), "docstatus": 1},
                )
            )

        except Exception as e:
            frappe.logger().warning(f"Error checking for existing payment: {str(e)}")
            return False

    def _validate_mollie_custom_fields(self):
        """
        Validate that required Mollie custom fields exist on Bank Transaction DocType

        Raises:
            ValidationError if required fields are missing
        """
        required_fields = [
            "custom_mollie_settlement_id",
            "custom_mollie_payment_id",
            "custom_mollie_reference",
            "custom_mollie_status",
            "custom_mollie_method",
            "custom_mollie_consumer_name",
            "custom_mollie_consumer_account",
            "custom_mollie_import_source",
            "custom_import_batch_id",
        ]

        # Get Bank Transaction DocType meta
        try:
            bank_transaction_meta = frappe.get_meta("Bank Transaction")
            existing_fields = [field.fieldname for field in bank_transaction_meta.fields]

            missing_fields = []
            for field in required_fields:
                if field not in existing_fields:
                    missing_fields.append(field)

            if missing_fields:
                error_msg = (
                    f"Missing required custom fields on Bank Transaction DocType: {', '.join(missing_fields)}"
                )
                frappe.log_error(error_msg, "Mollie Bulk Import Validation")
                raise frappe.ValidationError(error_msg)

        except Exception as e:
            if "ValidationError" in str(type(e)):
                raise  # Re-raise validation errors
            frappe.log_error(f"Error validating custom fields: {str(e)}", "Mollie Field Validation")
            # Continue without field validation if meta loading fails

    @staticmethod
    def _resolve_import_target(company: Optional[str], bank_account: Optional[str]):
        """The (company, bank account) an import lands on.

        The ONE rule, shared by both writers and the duplicate check so they cannot drift
        (#2694): the caller's values, else the company's ``is_default`` Bank Account, else
        its first one. ``bank_account`` is None when the company has none.
        """
        if not company:
            company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value(
                "Global Defaults", "default_company"
            )
        if not bank_account:
            bank_account = frappe.db.get_value("Bank Account", {"company": company, "is_default": 1}, "name")
            if not bank_account:
                bank_account = frappe.db.get_value("Bank Account", {"company": company}, "name")
        return company, bank_account

    def _duplicate_scope(self, bank_account: Optional[str], company: Optional[str]) -> Dict:
        """Where a Mollie import would land (see ``_resolve_import_target``); ``{}``
        (unscoped, as before #2694) when the company has no Bank Account."""
        company, bank_account = self._resolve_import_target(company, bank_account)
        return {"bank_account": bank_account, "company": company} if bank_account else {}

    @staticmethod
    def _live_row_filters(id_field: str, mollie_id: str, scope: Dict) -> Dict:
        """Filters for a non-cancelled Bank Transaction carrying a Mollie id on ``scope``.

        Same scope as #2620's ``find_mollie_bank_transaction``, but keyed on the Mollie id
        FIELD: that helper keys on reference_number, and a row that merely shares the
        reference is not this import (pinned by test_mollie_local_day_2192).
        """
        return {id_field: mollie_id, "docstatus": ["!=", 2], **{k: v for k, v in scope.items() if v}}

    def _validate_duplicate_transaction(
        self, transaction_data: Dict, bank_account: Optional[str] = None, company: Optional[str] = None
    ) -> bool:
        """
        Enhanced duplicate detection for financial transactions

        Args:
            transaction_data: Transaction data to check
            bank_account: Bank account the row would be imported to (#2694)
            company: See ``bank_account``

        Returns:
            True if duplicate found, False otherwise
        """
        try:
            # Check multiple criteria for duplicate detection
            filters = []

            # Primary check: Mollie IDs
            mollie_settlement_id = transaction_data.get("custom_mollie_settlement_id")
            mollie_payment_id = transaction_data.get("custom_mollie_payment_id")

            scope = self._duplicate_scope(bank_account, company)

            if mollie_settlement_id:
                # Cancelled rows are not imports. Account scope is deliberately NOT added:
                # which account a settlement id belongs to is undecided (#2620 left it too).
                filters.append(
                    self._live_row_filters("custom_mollie_settlement_id", mollie_settlement_id, {})
                )

            if mollie_payment_id:
                filters.append(self._live_row_filters("custom_mollie_payment_id", mollie_payment_id, scope))

            # Secondary check: amount, date, and reference combination. NOT account-scoped
            # (#2694): the orchestrator/webhook rows this must match carry the payment id only
            # as reference_number, on the Mollie account; scoping it imports a second copy.
            amount_filter = {}
            if transaction_data.get("deposit"):
                amount_filter["deposit"] = transaction_data["deposit"]
            if transaction_data.get("withdrawal"):
                amount_filter["withdrawal"] = transaction_data["withdrawal"]

            if amount_filter and transaction_data.get("date") and transaction_data.get("reference_number"):
                filters.append(
                    {
                        **amount_filter,
                        # The site-local day, plus the UTC day rows imported before #2192 carry
                        "date": ["in", self._candidate_days(transaction_data)],
                        "reference_number": transaction_data["reference_number"],
                        "docstatus": ["!=", 2],  # Not cancelled
                    }
                )

            # Check each filter condition
            for filter_condition in filters:
                existing = frappe.db.exists("Bank Transaction", filter_condition)
                if existing:
                    frappe.logger().info(f"Duplicate transaction found: {existing}")
                    return True

            return False

        except Exception as e:
            frappe.log_error(f"Error in duplicate validation: {str(e)}", "Duplicate Detection")
            # If validation fails, assume no duplicate to avoid blocking imports
            return False

    @staticmethod
    def _candidate_days(transaction_data: Dict) -> list:
        """The days an already-imported row for this transaction may carry (#2192)."""
        return [d for d in (transaction_data["date"], transaction_data.get("legacy_utc_date")) if d]

    def _map_strategy_for_doctype(self, strategy: str) -> str:
        """
        Map frontend strategy values to DocType-compatible values

        Args:
            strategy: Strategy from frontend ("payments", "balances", "hybrid")

        Returns:
            DocType-compatible strategy value
        """
        strategy_mapping = {
            "payments": "payments_only",
            "balances": "balances_only",
            "settlements": "balances_only",
            "hybrid": "hybrid",
        }
        return strategy_mapping.get(strategy, "hybrid")

    def _save_import_record(self, results: Dict):
        """
        Save bulk import record for tracking and history

        Args:
            results: Import results dictionary
        """
        try:
            # 🔍 DEBUG: Log the entire results dictionary
            frappe.logger().error(f"🔍 _save_import_record called with results keys: {list(results.keys())}")
            frappe.logger().error(f"🔍 results.get('bank_account'): '{results.get('bank_account')}'")
            frappe.logger().error(f"🔍 results.get('company'): '{results.get('company')}'")

            # 🔍 DEBUG: Check bank account resolution
            bank_account_from_results = results.get("bank_account")
            frappe.logger().error(
                f"🔍 bank_account_from_results: '{bank_account_from_results}' (type: {type(bank_account_from_results)})"
            )

            # Get fallback bank account if needed
            fallback_bank_account = None
            if not bank_account_from_results:
                fallback_bank_account = frappe.db.get_value("Bank Account", {}, "name")
                frappe.logger().error(f"🔍 fallback_bank_account: '{fallback_bank_account}'")

            final_bank_account = bank_account_from_results or fallback_bank_account
            frappe.logger().error(f"🔍 final_bank_account: '{final_bank_account}'")

            # 🔍 DEBUG: Check if bank account exists
            if final_bank_account:
                bank_exists = frappe.db.exists("Bank Account", final_bank_account)
                frappe.logger().error(f"🔍 Bank Account '{final_bank_account}' exists: {bank_exists}")
                if not bank_exists:
                    # List available bank accounts
                    all_banks = frappe.db.get_all("Bank Account", fields=["name", "account_name"])
                    frappe.logger().error(f"🔍 Available Bank Accounts: {all_banks}")

            # Create or update MT940 Import record to track this bulk import
            import_record = frappe.new_doc("MT940 Import")

            # 🔍 DEBUG: Log values before assignment
            company_value = results.get("company", frappe.defaults.get_user_default("Company"))
            frappe.logger().error(
                f"🔍 About to set fields - bank_account: '{final_bank_account}', company: '{company_value}'"
            )

            import_record.update(
                {
                    "import_type": "Mollie Bulk Import",
                    "bank_account": final_bank_account,
                    "company": company_value,
                    "import_date": getdate(),
                    "import_status": results["status"].title().replace("_", " "),
                    "import_summary": (
                        f"Bulk import {results['import_id']}: "
                        f"{results['transactions']['total_imported']} transactions imported"
                    ),
                    "transactions_created": results["transactions"]["total_imported"],
                    "transactions_skipped": results["transactions"]["duplicates_skipped"],
                    "descriptive_name": (
                        f"Mollie Bulk Import - {formatdate(getdate())} "
                        f"({results['transactions']['total_imported']} txns)"
                    ),
                    "statement_from_date": getdate(results["date_range"]["from"]),
                    "statement_to_date": getdate(results["date_range"]["to"]),
                    # Add required Mollie fields for validation
                    "mollie_from_date": getdate(results["date_range"]["from"]),
                    "mollie_to_date": getdate(results["date_range"]["to"]),
                    "mollie_import_strategy": self._map_strategy_for_doctype(
                        results.get("strategy", "hybrid")
                    ),
                    # Store detailed results in error log field (repurposed as import details)
                    "error_log": frappe.as_json(results, indent=2),
                }
            )

            # 🔍 DEBUG: Log document fields after assignment
            frappe.logger().error("🔍 Document fields after update:")
            frappe.logger().error(f"🔍   import_record.import_type: '{import_record.import_type}'")
            frappe.logger().error(f"🔍   import_record.bank_account: '{import_record.bank_account}'")
            frappe.logger().error(f"🔍   import_record.company: '{import_record.company}'")

            # Check permission to create import records
            if not frappe.has_permission("MT940 Import", "create"):
                frappe.log_error("No permission to create MT940 Import record", "Bulk Import Record")
                return

            # 🔍 DEBUG: Log before validation/insertion
            frappe.logger().error("🔍 About to call import_record.insert()")

            import_record.insert()
            frappe.db.commit()

            frappe.logger().info(f"Saved bulk import record: {import_record.name}")

        except Exception as e:
            frappe.log_error(f"Failed to save bulk import record: {str(e)}", "Bulk Import Record")

    def get_import_history(self, days: int = 30) -> List[Dict]:
        """
        Get history of bulk imports

        Args:
            days: Number of days to look back

        Returns:
            List of import records
        """
        from frappe.utils import add_days

        from_date = add_days(getdate(), -days)

        records = frappe.get_all(
            "MT940 Import",
            filters={"import_date": [">=", from_date], "import_summary": ["like", "%Bulk import%"]},
            fields=[
                "name",
                "descriptive_name",
                "import_date",
                "import_status",
                "transactions_created",
                "transactions_skipped",
                "import_summary",
            ],
            order_by="import_date desc",
        )

        return records

    def estimate_import_size(self, from_date: datetime, to_date: datetime, strategy: str = "hybrid") -> Dict:
        """
        Estimate the size of a bulk import before running it

        Args:
            from_date: Start date
            to_date: End date
            strategy: Import strategy ("settlements", "payments", or "hybrid")

        Returns:
            Dict with size estimates
        """
        estimates = {
            "date_range": {
                "from": from_date.isoformat(),
                "to": to_date.isoformat(),
                "days": (to_date - from_date).days,
            },
            "estimated_transactions": 0,
            "strategy": strategy,
            "warnings": [],
        }

        try:
            if strategy in ["settlements", "hybrid"]:
                # Estimate settlements
                settlements = self.settlements_client.get_settlements_by_date_range(
                    from_date.strftime("%Y-%m-%d"), to_date.strftime("%Y-%m-%d")
                )
                estimates["settlements_count"] = len(settlements)
                estimates["estimated_transactions"] += len(settlements)

            if strategy == "payments":
                # For payments, we can't easily get count without fetching all
                # Provide rough estimate based on date range
                days = (to_date - from_date).days
                estimated_payments = days * 50  # Rough estimate: 50 payments per day
                estimates["estimated_payments"] = estimated_payments
                estimates["estimated_transactions"] += estimated_payments

                if days > 90:
                    estimates["warnings"].append(
                        f"Large date range ({days} days) may result in slow import. "
                        "Consider splitting into smaller ranges."
                    )

        except Exception as e:
            estimates["error"] = f"Could not estimate import size: {str(e)}"

        return estimates

    def _find_member_by_payment_details(self, consumer_name: str = None, consumer_iban: str = None) -> str:
        """
        Find a Member record based on consumer payment details

        Args:
            consumer_name: Consumer name from payment details
            consumer_iban: Consumer IBAN/account from payment details

        Returns:
            Member name if found, None otherwise
        """
        try:
            # First try to match by IBAN in SEPA Mandates
            if consumer_iban and validate_iban(consumer_iban)["valid"]:
                # Clean and standardize IBAN format
                clean_iban = consumer_iban.replace(" ", "").upper()

                # Look for SEPA Mandate with matching IBAN (secure SQL query)
                sepa_mandates = frappe.db.sql(
                    """
                    SELECT member, iban
                    FROM `tabSEPA Mandate`
                    WHERE UPPER(REPLACE(iban, ' ', '')) = %s AND status = %s
                    LIMIT 1
                """,
                    (clean_iban, "Active"),
                    as_dict=True,
                )

                if sepa_mandates and sepa_mandates[0].member:
                    frappe.logger().info(f"Member matched by IBAN: {sepa_mandates[0].member}")
                    return sepa_mandates[0].member

            # Second, try to match by consumer name if provided
            if consumer_name:
                # Try exact match on full_name
                member_by_name = frappe.db.get_value("Member", {"full_name": consumer_name}, "name")
                if member_by_name:
                    frappe.logger().info(f"Member matched by exact name: {member_by_name}")
                    return member_by_name

                # Try partial match on full_name (fuzzy matching). consumer_name is
                # Mollie-supplied, so a literal '%'/'_' must be escaped before it is
                # used as a LIKE literal, or it acts as a wildcard (#1153/#1320).
                members = frappe.get_all(
                    "Member",
                    filters={"full_name": ["like", f"%{escape_sql_like_wildcards(consumer_name)}%"]},
                    fields=["name", "full_name"],
                    limit=5,
                )

                if len(members) == 1:
                    # Single fuzzy match found
                    frappe.logger().info(f"Member matched by name similarity: {members[0].name}")
                    return members[0].name
                elif len(members) > 1:
                    # Multiple matches - log for manual review but don't auto-assign
                    member_names = [m.name for m in members]
                    frappe.logger().info(f"Multiple members matched name '{consumer_name}': {member_names}")

            return None

        except Exception as e:
            frappe.log_error(f"Error in member matching: {str(e)}", "Member Payment Matching")
            return None


# API endpoints for bulk import functionality
@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def estimate_bulk_import_size(from_date: str, to_date: str, strategy: str = "hybrid") -> Dict:
    """
    API endpoint to estimate bulk import size

    Args:
        from_date: Start date (YYYY-MM-DD)
        to_date: End date (YYYY-MM-DD)
        strategy: Import strategy

    Returns:
        Dict with size estimates
    """
    try:
        from_dt = datetime.fromisoformat(from_date)
        to_dt = datetime.fromisoformat(to_date)

        importer = BulkTransactionImporter()
        return importer.estimate_import_size(from_dt, to_dt, strategy)

    except Exception as e:
        return {"error": str(e)}


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def run_bulk_import(
    from_date: str,
    to_date: str,
    strategy: str = "hybrid",
    company: Optional[str] = None,
    bank_account: Optional[str] = None,
) -> Dict:
    """
    API endpoint to run bulk transaction import

    Args:
        from_date: Start date (YYYY-MM-DD)
        to_date: End date (YYYY-MM-DD)
        strategy: Import strategy ("settlements", "payments", or "hybrid")
        company: Company to import for
        bank_account: Bank account to link to

    Returns:
        Dict with import results
    """
    if not frappe.has_permission("Bank Transaction", "create"):
        frappe.throw(_("Insufficient permissions to run bulk import"))

    try:
        from_dt = datetime.fromisoformat(from_date)
        to_dt = datetime.fromisoformat(to_date)

        # Ensure timezone-aware datetimes for proper Mollie API filtering
        if from_dt.tzinfo is None:
            from_dt = from_dt.replace(tzinfo=timezone.utc)
        if to_dt.tzinfo is None:
            to_dt = to_dt.replace(tzinfo=timezone.utc)

        # Run the import
        importer = BulkTransactionImporter()
        results = importer.import_transactions(from_dt, to_dt, strategy, company, bank_account)

        return results

    except Exception as e:
        frappe.log_error(f"Bulk import API error: {str(e)}", "Bulk Import API")
        return {"status": "failed", "error": str(e)}


@frappe.whitelist()
@critical_api(operation_type=OperationType.REPORTING)
def get_bulk_import_history(days: int = 30) -> List[Dict]:
    """
    API endpoint to get bulk import history

    Args:
        days: Number of days to look back

    Returns:
        List of import records
    """
    try:
        importer = BulkTransactionImporter()
        return importer.get_import_history(days)

    except Exception as e:
        return [{"error": str(e)}]
