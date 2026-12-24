"""
Mollie Bulk Transaction Importer
Hybrid bulk import: settlement net payouts only, no gross payments (#4009)
"""

from datetime import datetime, timezone
from typing import Dict, List, Optional

import frappe
from frappe import _
from frappe.utils import formatdate, getdate

from verenigingen.utils.security.api_security_framework import OperationType, critical_api

from ..core.compliance.audit_trail import AuditEventType, AuditSeverity, ImmutableAuditTrail as AuditTrail
from ..core.mollie_base_client import MollieBaseClient
from ..mollie.utils.amount_helpers import required_amount_float
from ..utils.bank_transaction_reference_key import SYSTEM_ISSUED_FIELDNAME
from ..utils.timezone_utils import mollie_timestamp_to_local_date
from .balances_client import BalancesClient
from .settlements_client import SettlementsClient

IMPORT_STRATEGIES = ("hybrid", "settlements")


def _resolve_strategy(strategy: Optional[str]) -> str:
    """Blank means "hybrid", as for a stored MT940 Import; an unknown strategy is refused, not
    silently finished as "completed" with nothing imported (#4009)."""
    strategy = strategy or "hybrid"
    if strategy not in IMPORT_STRATEGIES:
        frappe.throw(
            _('Unknown Mollie import strategy "{0}". Use one of: {1}.').format(
                strategy, ", ".join(IMPORT_STRATEGIES)
            )
        )
    return strategy


class BulkTransactionImporter(MollieBaseClient):
    """
    Bulk transaction importer for Mollie backend data

    Provides:
    - Hybrid data fetching (settlement net payouts; same as settlements)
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

        # Track import state
        self.import_id = None
        self.start_time = None
        self.errors = []
        self.warnings = []

    def import_transactions(
        self,
        from_date: datetime,
        to_date: datetime,
        import_strategy: Optional[str] = "hybrid",
        company: Optional[str] = None,
        bank_account: Optional[str] = None,
    ) -> Dict:
        """
        Import transactions for a date range using specified strategy

        Args:
            from_date: Start date for import
            to_date: End date for import
            import_strategy: "settlements" or "hybrid" (also when blank); anything else is refused.
                "hybrid" is the same code path as "settlements": the bank account only
                receives Mollie's NET payout, which already deducts refunds, chargebacks and
                fees, so gross payments (any status) and separate reversal rows would not
                match the bank (#4009).
            company: Company to import for
            bank_account: Bank account to link transactions to

        Returns:
            Dict with import results
        """
        import_strategy = _resolve_strategy(import_strategy)

        # Ensure dates are timezone-aware before using them
        from ..utils.timezone_utils import ensure_timezone_aware

        from_date = ensure_timezone_aware(from_date)
        to_date = ensure_timezone_aware(to_date)

        self.import_id = frappe.generate_hash(length=10)
        self.start_time = datetime.now()
        self.errors = []
        self.warnings = []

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
                "duplicates_skipped": 0,
                "errors": 0,
            },
        }

        try:
            # Import settlement/balance transaction data
            settlement_results = self._import_settlement_data(from_date, to_date, company, bank_account)
            results["transactions"]["settlements_imported"] = settlement_results.get("imported", 0)

            if settlement_results.get("errors"):
                self.errors.extend(settlement_results["errors"])
            if settlement_results.get("warnings"):
                self.warnings.extend(settlement_results["warnings"])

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
                results["transactions"]["settlements_imported"] + results["transactions"]["payments_imported"]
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
                    "amount": required_amount_float(settlement, f"Settlement {settlement.get('id')}"),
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
                title="Bulk Settlement Import",
                message=f"Error creating bank transaction from settlement: {str(e)}",
            )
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

        The ONE rule, shared by the writer and the duplicate check so they cannot drift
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
        reference is not this import.
        """
        return {id_field: mollie_id, "docstatus": ["!=", 2], **{k: v for k, v in scope.items() if v}}

    def _map_strategy_for_doctype(self, strategy: str) -> str:
        """
        Map frontend strategy values to DocType-compatible values

        Args:
            strategy: Strategy from frontend ("balances", "settlements", "hybrid")

        Returns:
            DocType-compatible strategy value
        """
        strategy_mapping = {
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

    def estimate_import_size(
        self, from_date: datetime, to_date: datetime, strategy: Optional[str] = "hybrid"
    ) -> Dict:
        """
        Estimate the size of a bulk import before running it

        Args:
            from_date: Start date
            to_date: End date
            strategy: Import strategy ("settlements" or "hybrid")

        Returns:
            Dict with size estimates
        """
        strategy = _resolve_strategy(strategy)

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
            # Estimate settlements
            settlements = self.settlements_client.get_settlements_by_date_range(
                from_date.strftime("%Y-%m-%d"), to_date.strftime("%Y-%m-%d")
            )
            estimates["settlements_count"] = len(settlements)
            estimates["estimated_transactions"] += len(settlements)

        except Exception as e:
            estimates["error"] = f"Could not estimate import size: {str(e)}"

        return estimates


# API endpoints for bulk import functionality
@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def estimate_bulk_import_size(from_date: str, to_date: str, strategy: Optional[str] = "hybrid") -> Dict:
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
    strategy: Optional[str] = "hybrid",
    company: Optional[str] = None,
    bank_account: Optional[str] = None,
) -> Dict:
    """
    API endpoint to run bulk transaction import

    Args:
        from_date: Start date (YYYY-MM-DD)
        to_date: End date (YYYY-MM-DD)
        strategy: Import strategy ("settlements" or "hybrid")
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
