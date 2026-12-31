"""
Bank Transaction Creator Service

Reusable service for creating Bank Transactions from various sources
(Mollie payments, settlements, manual imports, etc.)
"""

from typing import Dict, List, Optional, Tuple

import frappe
from frappe.utils import getdate

from verenigingen.utils.secure_operations import (
    follow_on_ignore_permissions,
    is_duplicate_key_error as _is_duplicate_key_error,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.utils.bank_transaction_reference_key import SYSTEM_ISSUED_FIELDNAME


class BankTransactionCreator:
    """
    Service for creating Bank Transactions with idempotency and validation.

    Uses PaymentDataExtractor for consistent amount/currency/date extraction.
    """

    def __init__(self):
        """Initialize with PaymentDataExtractor for data extraction."""
        from verenigingen.verenigingen_payments.utils.payment_data_extractor import get_payment_data_extractor

        self._extractor = get_payment_data_extractor()

    def create_from_mollie_payment(
        self,
        payment,
        bank_account: str,
        company: Optional[str] = None,
        additional_description: Optional[str] = None,
        party_type: Optional[str] = None,
        party: Optional[str] = None,
        bank_party_name: Optional[str] = None,
    ) -> Optional[str]:
        """
        Create Bank Transaction from Mollie payment object.

        Args:
            payment: Mollie payment object (from SDK)
            bank_account: ERPNext Bank Account name
            company: Company name (auto-detected if not provided)
            additional_description: Optional text to append to description
            party_type: Optional party type (e.g., "Customer") for linking
            party: Optional party name (e.g., Customer name linked to Donor)
            bank_party_name: Optional counterparty name (e.g., donor name)

        Returns:
            Bank Transaction name if created/exists, None on failure
        """
        payment_id = payment.id

        # Auto-detect company if not provided (needed for currency validation, and
        # to scope the existing-Bank-Transaction check below).
        if not company:
            company = self._get_default_company()

        # Check for existing Bank Transaction first (before expensive validation)
        existing_bt = self._resolve_existing_bank_transaction(payment_id, bank_account, company)
        if existing_bt:
            frappe.logger().info(f"⏭️ Bank Transaction already exists: {existing_bt}")
            return existing_bt

        # Use centralized PaymentDataExtractor for consistent extraction
        amount = self._extractor.extract_amount(payment)
        currency = self._extractor.extract_currency(payment, company)
        payment_date = self._extractor.extract_date(payment, field_name="paid_at")

        # Extract description
        description = self._extractor.extract_description(
            payment, fallback_description=f"Mollie payment {payment_id}"
        )

        # Build description
        bt_description = description
        if additional_description:
            bt_description += f" | {additional_description}"

        # Create Bank Transaction
        return self._create_bank_transaction(
            date=payment_date,
            bank_account=bank_account,
            company=company,
            deposit=amount,
            withdrawal=0.0,
            currency=currency,
            reference_number=payment_id,
            description=bt_description,
            party_type=party_type,
            party=party,
            bank_party_name=bank_party_name,
            # A Mollie payment id is issued by Mollie, unique by construction (#1349).
            **{SYSTEM_ISSUED_FIELDNAME: 1},
        )

    def create_from_settlement(
        self,
        settlement,
        bank_account: str,
        company: str,
        settlement_amount: float,
        settlement_date,
        currency: str,
        description: str,
    ) -> Optional[str]:
        """
        Create Bank Transaction from Mollie settlement.

        Args:
            settlement: Mollie settlement object
            bank_account: ERPNext Bank Account name
            company: Company name
            settlement_amount: Settlement amount
            settlement_date: Settlement date
            currency: Currency code
            description: Settlement description

        Returns:
            Bank Transaction name if created/exists, None on failure
        """
        settlement_id = settlement.id

        # Check for existing Bank Transaction
        existing_bt = self._resolve_existing_bank_transaction(settlement_id, bank_account, company)
        if existing_bt:
            frappe.logger().info(f"⏭️ Bank Transaction already exists: {existing_bt}")
            return existing_bt

        # Create Bank Transaction
        return self._create_bank_transaction(
            date=settlement_date,
            bank_account=bank_account,
            company=company,
            deposit=settlement_amount,
            withdrawal=0.0,
            currency=currency,
            reference_number=settlement_id,
            description=description,
            # A Mollie settlement id is issued by Mollie, unique by construction (#1349).
            **{SYSTEM_ISSUED_FIELDNAME: 1},
        )

    def create_from_dict(
        self,
        transaction_data: Dict,
        bank_account: str,
        company: str,
        source_type: str = "Generic Import",
    ) -> Optional[str]:
        """
        Create Bank Transaction from generic dictionary data.

        This method enables Bank Transaction creation from any data source:
        - SEPA/CAMT XML imports
        - MT940 bank statement imports
        - Manual CSV/Excel imports
        - Member payment imports
        - Generic banking integrations

        Args:
            transaction_data: Dictionary with transaction details. Required keys:
                - date: Transaction date (datetime or date object, or ISO string)
                - amount: Transaction amount (float, positive=deposit, negative=withdrawal)

                Optional keys:
                - currency: Currency code (default: EUR)
                - description: Transaction description (default: generated from source_type)
                - reference_number: External reference (default: empty string)
                - transaction_id: Additional transaction ID for tracking
                - party_type: Party type (Customer, Supplier, Member)
                - party: Party name
                - bank_party_name: Counterparty name from bank statement
                - bank_party_iban: Counterparty IBAN
                - bank_party_account_number: Counterparty account number
                - Any custom_ fields will be passed through to Bank Transaction

            bank_account: ERPNext Bank Account name
            company: Company name
            source_type: Source identifier for description (e.g., "SEPA Import", "Member Payment")

        Returns:
            Bank Transaction name if created, None on failure

        Example:
            >>> creator = get_bank_transaction_creator()
            >>> bt_name = creator.create_from_dict(
            ...     transaction_data={
            ...         "date": "2025-10-22",
            ...         "amount": 100.50,
            ...         "currency": "EUR",
            ...         "description": "Monthly donation",
            ...         "reference_number": "DON-2025-001",
            ...         "bank_party_name": "John Doe",
            ...         "bank_party_iban": "NL91ABNA0417164300",
            ...     },
            ...     bank_account="Main Bank Account",
            ...     company="My Company",
            ...     source_type="Donation Import"
            ... )
        """
        # Extract and validate required fields
        date = transaction_data.get("date")
        amount = transaction_data.get("amount")

        if not date:
            frappe.logger().error(f"Missing required field 'date' in transaction_data for {source_type}")
            return None

        if amount is None:
            frappe.logger().error(f"Missing required field 'amount' in transaction_data for {source_type}")
            return None

        # Convert date to proper format if it's a string
        if isinstance(date, str):
            date = getdate(date)

        # Determine deposit/withdrawal based on amount sign
        deposit = float(amount) if amount > 0 else 0.0
        withdrawal = abs(float(amount)) if amount < 0 else 0.0

        # Extract optional fields
        currency = transaction_data.get("currency", "EUR")
        description = transaction_data.get("description", f"{source_type} transaction")
        reference_number = transaction_data.get("reference_number", "")
        transaction_id = transaction_data.get("transaction_id")

        # Check for existing Bank Transaction (idempotency)
        if reference_number:
            existing_bt = self._resolve_existing_bank_transaction(reference_number, bank_account, company)
            if existing_bt:
                frappe.logger().info(
                    f"Bank Transaction already exists for reference {reference_number}: {existing_bt}"
                )
                return existing_bt

        # Extract party fields
        party_type = transaction_data.get("party_type")
        party = transaction_data.get("party")

        # Extract bank party fields
        bank_party_name = transaction_data.get("bank_party_name")
        bank_party_iban = transaction_data.get("bank_party_iban")
        bank_party_account_number = transaction_data.get("bank_party_account_number")

        # Extract any custom fields (custom_* pattern)
        custom_fields = {
            key: value
            for key, value in transaction_data.items()
            if key.startswith("custom_") and value is not None
        }

        # Create Bank Transaction using centralized method
        return self._create_bank_transaction(
            date=date,
            bank_account=bank_account,
            company=company,
            deposit=deposit,
            withdrawal=withdrawal,
            currency=currency,
            reference_number=reference_number,
            description=description,
            transaction_id=transaction_id,
            party_type=party_type,
            party=party,
            bank_party_name=bank_party_name,
            bank_party_iban=bank_party_iban,
            bank_party_account_number=bank_party_account_number,
            **custom_fields,
        )

    def _check_existing_by_reference(self, reference_number: str) -> Optional[str]:
        """
        Check if a live Bank Transaction already exists with this reference number.

        Cancelled rows are excluded. A cancelled Bank Transaction is not a booking --
        it is one that was explicitly undone, and the reference is free again. This
        matches ``find_booked_reversal``, which has always treated ``docstatus=2`` as
        releasing the key.

        Without the filter, a reversal whose Journal Entry failed left a cancelled
        Bank Transaction that this lookup happily returned on the next delivery; the
        Journal Entry was then reconciled against a cancelled document, and that
        failure is swallowed one level down -- a booked reversal with no bank line and
        nothing said (#370).

        NOT scoped to a bank account: ``reference_number`` alone is not unique
        (measured: 10 non-cancelled rows sharing one reference on veg11), and with
        a dict filter ``frappe.db.get_value()`` returns the NEWEST matching row
        (see ``_find_matching_bank_transaction``), which may belong to a different
        account than the one a caller is actually asking about. This method is no
        longer used internally as a create-time idempotency gate for exactly that
        reason (#383) -- use ``_find_matching_bank_transaction`` for anything that
        needs to know "does MY account already have this". It is kept for callers
        that genuinely want "does this reference exist for ANYONE" and for the
        existing external test coverage that exercises it directly.

        Args:
            reference_number: Reference number to check (payment ID, settlement ID, etc.)

        Returns:
            Bank Transaction name if a non-cancelled one exists, None otherwise
        """
        return frappe.db.get_value(
            "Bank Transaction",
            {"reference_number": reference_number, "docstatus": ["!=", 2]},
            "name",
        )

    def _find_matching_bank_transaction(
        self,
        reference_number: str,
        bank_account: str,
        company: Optional[str] = None,
        fields: Optional[List[str]] = None,
    ) -> Optional["frappe._dict"]:
        """
        Find a non-cancelled Bank Transaction for this reference that belongs to
        THIS bank account (and company, when given) -- scoped in the QUERY itself,
        not by filtering a single already-fetched row.

        ``reference_number`` alone is NOT unique (measured: 10 non-cancelled rows
        sharing one reference on veg11). ``frappe.db.get_value()`` with a dict
        filter defaults to ``ORDER BY creation`` with no explicit direction, and
        an unparsed direction is treated as DESC (``_validate_order_by`` in
        ``frappe/database/query.py``) -- so an unscoped query returns the NEWEST
        non-cancelled row for the reference, which can belong to a different
        account than this caller's own OLDER row. Filtering that single fetched
        row after the fact (as an earlier version of this fix did) misses the
        caller's own draft whenever a newer row exists for a different account:
        the wrong row is fetched, its bank_account doesn't match, and the
        caller's own draft is never found -- the #383 defect survives in exactly
        the collision case this scoping exists to handle. Putting bank_account
        (and company) into the WHERE clause instead means the row returned, if
        any, is one this caller is responsible for by construction.

        A reference that matches nothing for THIS bank account -- even though
        rows exist for other accounts -- returns None: "not processed here, go
        create one" is the question every caller is actually asking (they are
        each about to create/act on a Bank Transaction for a SPECIFIC account),
        not "does this reference exist anywhere for anyone".

        Returns:
            A dict with ``name``/``docstatus`` for the matching row, or None.
        """
        filters = {
            "reference_number": reference_number,
            "docstatus": ["!=", 2],
            "bank_account": bank_account,
        }
        if company is not None:
            filters["company"] = company

        return frappe.db.get_value(
            "Bank Transaction",
            filters,
            fields or ["name", "docstatus"],
            as_dict=True,
        )

    def find_mollie_bank_transaction(
        self,
        reference_number: str,
        fields: Optional[List[str]] = None,
        config: Optional[Dict[str, any]] = None,
    ) -> Optional["frappe._dict"]:
        """The live Bank Transaction for a Mollie reference ON THE MOLLIE BANK ACCOUNT.

        ``reference_number`` is unique per bank account only (#1267), so a lookup by
        reference alone can return another account's row or a cancelled one and call
        this payment "already processed" (#2620, #2583). Returns ``name``/``docstatus``/
        ``party``/``date`` (or ``fields``) of the match, or None -- also when the Mollie account cannot be
        resolved, because then nothing could be created for it either.

        ``config`` is an already-resolved ``get_mollie_bank_account_config()`` result: a
        caller in a loop passes it so the account is validated once, not once per call.
        """
        config = config or self.get_mollie_bank_account_config()
        if config.get("error"):
            return None
        return self._find_matching_bank_transaction(
            reference_number,
            config["bank_account"],
            config["company"],
            fields=fields or ["name", "docstatus", "party", "date"],
        )

    def find_mollie_bank_transactions(
        self,
        reference_numbers: List[str],
        config: Optional[Dict[str, any]] = None,
        docstatus: Optional[int] = None,
    ) -> Dict[str, str]:
        """Batch form of ``find_mollie_bank_transaction``: ``{reference_number: name}``.

        Same scope (live row, Mollie bank account and company). A reference with several
        live rows on that account maps to one of them. ``docstatus`` restricts to that exact
        docstatus (e.g. 1: submitted only, so a draft does not count, #822); default: any live row.
        """
        if not reference_numbers:
            return {}
        config = config or self.get_mollie_bank_account_config()
        if config.get("error"):
            return {}
        rows = frappe.get_all(
            "Bank Transaction",
            filters={
                "reference_number": ["in", list(reference_numbers)],
                "docstatus": ["!=", 2] if docstatus is None else docstatus,
                "bank_account": config["bank_account"],
                "company": config["company"],
            },
            fields=["reference_number", "name"],
            limit_page_length=0,
        )
        return {row.reference_number: row.name for row in rows}

    def _resolve_existing_bank_transaction(
        self, reference_number: str, bank_account: str, company: Optional[str] = None
    ) -> Optional[str]:
        """
        Find an existing non-cancelled Bank Transaction for this reference and
        bank account, retrying the submit if it is still a draft.

        A draft can exist because an earlier caller lacked submit permission --
        ``_create_bank_transaction`` deliberately creates in draft rather than
        failing in that case. Without this retry, ``_check_existing_by_reference``
        matches that draft exactly as it would a submitted one, so every later
        caller -- including one who DOES hold submit permission -- is told the
        reference is "already processed" and the submit is never reattempted; the
        bank line stays unreconciled forever (#383).

        See ``_find_matching_bank_transaction`` for why the lookup is scoped to
        bank_account/company in the query rather than filtered after the fact.

        Returns:
            Bank Transaction name if one exists (submitted or still draft) for
            THIS bank account, None otherwise.
        """
        existing = self._find_matching_bank_transaction(reference_number, bank_account, company)
        if not existing:
            return None

        if existing.docstatus == 0:
            self._try_submit_existing_draft(existing.name, reference_number)

        return existing.name

    def _try_submit_existing_draft(self, bt_name: str, reference_number: str) -> None:
        """
        Attempt to submit an existing draft Bank Transaction that matches the
        caller's bank account/company.

        Uses the same has_permission-then-submit_atomically pattern as
        ``payment_entry_creation_service``'s graceful-degradation path (the
        reference implementation for "an unsubmitted draft is a legitimate
        outcome"): if the current user cannot submit, the draft is left untouched
        for a later caller to retry; if the submit itself throws partway through
        (e.g. ``before_submit`` clears a voucher then a validation fails),
        ``submit_atomically`` rolls back to the savepoint so the row stays a clean
        draft instead of a half-submitted one that no longer means "unfinished".

        A deadlock/timeout (``NON_RESUMABLE_DB_ERRORS``) is re-raised rather than
        swallowed -- the transaction is already gone at that point, and treating
        it as "resolved" would return a Bank Transaction name backed by a
        transaction the server discarded.
        """
        from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, submit_atomically

        try:
            bank_transaction = frappe.get_doc("Bank Transaction", bt_name)
            # Security: True only inside authorised_follow_on_steps (#1930), else None (the normal check)
            bank_transaction.flags.ignore_permissions = follow_on_ignore_permissions()
            if not (
                bank_transaction.flags.ignore_permissions
                or frappe.has_permission("Bank Transaction", "submit", bank_transaction)
            ):
                frappe.logger().info(
                    f"⏭️ Existing draft Bank Transaction {bt_name} (ref: {reference_number}) "
                    "still lacks submit permission"
                )
                return

            submit_atomically(bank_transaction)
            frappe.logger().info(
                f"✅ Submitted previously-draft Bank Transaction: {bt_name} (ref: {reference_number})"
            )
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            frappe.log_error(
                title="Bank Transaction Draft Resubmit Error",
                message=(
                    f"Failed to resubmit existing draft Bank Transaction {bt_name} "
                    f"(ref: {reference_number}): {e}"
                ),
            )

    def check_already_processed(
        self,
        reference_number: str,
        check_payment_entry: bool = False,
        bank_account: Optional[str] = None,
        company: Optional[str] = None,
    ) -> Dict[str, any]:
        """
        Comprehensive idempotency check for payment processing.

        Checks for existing Bank Transaction and optionally Payment Entry to prevent
        duplicate processing. Handles cancelled documents properly (allows reprocessing).

        Args:
            reference_number: Payment/settlement/transaction reference ID
            check_payment_entry: If True, also checks for Payment Entry (default: False)
            bank_account: Scope the Bank Transaction check to this bank account (and
                ``company`` when given). reference_number is unique per bank account only
                (#1267): without a scope another account's row counts as "processed" (#2620).
            company: See ``bank_account``.

        Returns:
            dict: {
                "already_processed": bool,  # True if found a submitted (or, for a Payment Entry, draft) document
                "bank_transaction": str or None,  # Bank Transaction name if found
                "payment_entry": str or None,  # Payment Entry name if found (when check_payment_entry=True)
                "docstatus": int or None,  # 0=Draft, 1=Submitted, 2=Cancelled
                "document_type": str or None,  # "Bank Transaction" or "Payment Entry"
                "details": str  # Human-readable description
            }

        Examples:
            # Basic check (Bank Transaction only)
            result = creator.check_already_processed("tr_abc123")
            if result["already_processed"]:
                print(f"Already exists: {result['details']}")

            # Dual mode check (both Bank Transaction and Payment Entry)
            result = creator.check_already_processed("tr_abc123", check_payment_entry=True)
            if result["already_processed"]:
                print(f"Found {result['document_type']}: {result['details']}")
        """
        result = {
            "already_processed": False,
            "bank_transaction": None,
            "payment_entry": None,
            "docstatus": None,
            "document_type": None,
            "details": "Not yet processed",
        }

        # Check Payment Entry first (if requested)
        if check_payment_entry:
            existing_entries = frappe.db.get_all(
                "Payment Entry",
                filters={"reference_no": reference_number},
                fields=["name", "docstatus"],
                limit=1,
            )

            if existing_entries:
                entry = existing_entries[0]
                status_map = {0: "Draft", 1: "Submitted", 2: "Cancelled"}
                status_text = status_map.get(entry.docstatus, "Unknown")

                # Cancelled documents can be reprocessed
                if entry.docstatus == 2:
                    frappe.logger().info(
                        f"Found cancelled Payment Entry {entry.name} for reference {reference_number}. "
                        f"Allowing reprocessing."
                    )
                    # Continue to check Bank Transaction below
                else:
                    # Draft or Submitted - already processed
                    result.update(
                        {
                            "already_processed": True,
                            "payment_entry": entry.name,
                            "docstatus": entry.docstatus,
                            "document_type": "Payment Entry",
                            "details": f"Payment Entry {entry.name} already exists ({status_text})",
                        }
                    )
                    return result

        # Check Bank Transaction. Cancelled rows are filtered in the QUERY: fetching the
        # newest row and testing its docstatus let a newer cancelled row hide an older
        # live one (#2620). Cancelled documents can be reprocessed.
        filters = {"reference_number": reference_number, "docstatus": ["!=", 2]}
        if bank_account:
            filters["bank_account"] = bank_account
        if company:
            filters["company"] = company
        existing_bt = frappe.db.get_all(
            "Bank Transaction",
            filters=filters,
            fields=["name", "docstatus"],
            limit=1,
        )

        if existing_bt:
            bt = existing_bt[0]
            status_text = {0: "Draft", 1: "Submitted"}.get(bt.docstatus, "Unknown")
            result.update(
                {
                    # A DRAFT is an unfinished import (an earlier caller lacked submit permission,
                    # #383), not a booking (#3379, as #822): it is reported, but not as processed,
                    # so the callers that offer or process "unprocessed" payments pick it up and
                    # the creator's resubmit completes it.
                    "already_processed": bt.docstatus != 0,
                    "bank_transaction": bt.name,
                    "docstatus": bt.docstatus,
                    "document_type": "Bank Transaction",
                    "details": f"Bank Transaction {bt.name} already exists ({status_text})",
                }
            )

        return result

    def check_mollie_payment_processed(
        self, reference_number: str, check_payment_entry: bool = False
    ) -> Dict[str, any]:
        """``check_already_processed`` with the Bank Transaction check scoped to the Mollie
        bank account (#2620).

        FAILS CLOSED (#2698): when that account cannot be resolved the answer is UNKNOWN, not
        "look at every account". The result carries ``config_error`` and ``already_processed``
        False, and every caller must treat a ``config_error`` as "do not book": the unscoped
        lookup let another account's row (reference_number is unique per account only, #1267)
        stand in for this payment's booking. The config error itself is already logged by
        ``get_mollie_bank_account_config``."""
        config = self.get_mollie_bank_account_config()
        if config.get("error"):
            return {
                "already_processed": False,
                "bank_transaction": None,
                "payment_entry": None,
                "docstatus": None,
                "document_type": None,
                "details": "Mollie bank account configuration could not be resolved",
                "config_error": config["error"],
            }
        return self.check_already_processed(
            reference_number,
            check_payment_entry,
            bank_account=config["bank_account"],
            company=config["company"],
        )

    def get_mollie_bank_account_config(self) -> Dict[str, any]:
        """
        Get Mollie bank account configuration from settings with comprehensive validation.

        Uses centralized MollieConfigurationService with GL account validation.

        NOTE: This method is used for virtual account payment processing, so it skips
        settlement bank account validation. Settlement account is only relevant when
        processing Mollie settlement payouts, not individual payments received.

        Returns:
            dict with 'bank_account' and 'company', or error info

        Example:
            config = creator.get_mollie_bank_account_config()
            if config.get('error'):
                # Handle error
            else:
                bank_account = config['bank_account']
                company = config['company']
        """
        from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

        try:
            # Use centralized validation from configuration service
            # Skip settlement account validation - only needed for settlement processing
            mollie_config = get_mollie_config()
            validation_result = mollie_config.validate_all_mollie_accounts(
                raise_on_error=False, skip_settlement_account=True
            )

            if not validation_result["valid"]:
                # Log detailed validation errors
                for error in validation_result["errors"]:
                    frappe.log_error(
                        title="Bank Transaction Creator Configuration Error",
                        message=f"Mollie GL Account validation failed: {error}",
                    )

                # Return first error for immediate feedback
                return {
                    "error": f"Configuration validation failed: {', '.join(validation_result['errors'])}",
                }

            # Get clearing account GL (now validated)
            mollie_clearing_account = mollie_config.get_clearing_account()

            # Get Bank Account linked to Mollie clearing account
            # This should return "Mollie" Bank Account, not Triodos
            bank_account = frappe.db.get_value("Bank Account", {"account": mollie_clearing_account}, "name")

            if not bank_account:
                return {
                    "error": f"No Bank Account found for Mollie clearing account '{mollie_clearing_account}'",
                }

            # Get company
            company = self._get_default_company()

            frappe.logger().info(
                f"✅ Mollie config: Bank Account='{bank_account}', Clearing Account='{mollie_clearing_account}'"
            )

            return {
                "bank_account": bank_account,
                "company": company,
                "clearing_account": mollie_clearing_account,
            }

        except frappe.ValidationError as e:
            # MollieConfigurationService throws ValidationError for missing config
            return {"error": str(e)}

    def _get_default_company(self) -> str:
        """
        Get default company using centralized configuration service.

        Uses MollieConfigurationService for consistent company resolution with
        proper priority chain (Verenigingen Settings → Global Defaults → User defaults).

        Returns:
            Company name (validated to exist)

        Raises:
            frappe.ValidationError: If no company configured

        Note: This method wraps MollieConfigurationService.get_default_company()
        for backward compatibility within BankTransactionCreator.
        """
        from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

        return get_mollie_config().get_default_company()

    def create(
        self,
        date,
        bank_account: str,
        company: str,
        deposit: float,
        withdrawal: float,
        currency: str,
        reference_number: str,
        description: str,
        transaction_id: Optional[str] = None,
        party_type: Optional[str] = None,
        party: Optional[str] = None,
        **additional_fields,
    ) -> Optional[str]:
        """
        Create and submit Bank Transaction (low-level method for all transaction types).

        This is the canonical method for creating Bank Transactions from any source
        (Mollie payments, settlements, balance transactions, manual imports, etc.)

        Args:
            date: Transaction date
            bank_account: Bank Account name (ERPNext Bank Account DocType)
            company: Company name
            deposit: Deposit amount (incoming, use 0 for withdrawals)
            withdrawal: Withdrawal amount (outgoing, use 0 for deposits)
            currency: Currency code (e.g., EUR, USD)
            reference_number: Unique reference for idempotency (payment/settlement/balance ID)
            description: Human-readable description
            transaction_id: Optional additional transaction ID for tracking
            party_type: Optional party type (e.g., "Customer", "Supplier") for dues payments
            party: Optional party name (Customer/Supplier name) for dues payments
            **additional_fields: Additional fields to set on Bank Transaction (e.g., custom_member)

        Returns:
            Bank Transaction name if created, None on failure
        """
        # Check for existing Bank Transaction first (idempotency)
        existing_bt = self._resolve_existing_bank_transaction(reference_number, bank_account, company)
        if existing_bt:
            frappe.logger().info(f"⏭️ Bank Transaction already exists: {existing_bt}")
            return existing_bt

        return self._create_bank_transaction(
            date=date,
            bank_account=bank_account,
            company=company,
            deposit=deposit,
            withdrawal=withdrawal,
            currency=currency,
            reference_number=reference_number,
            description=description,
            transaction_id=transaction_id,
            party_type=party_type,
            party=party,
            **additional_fields,
        )

    def _create_bank_transaction(
        self,
        date,
        bank_account: str,
        company: str,
        deposit: float,
        withdrawal: float,
        currency: str,
        reference_number: str,
        description: str,
        transaction_id: Optional[str] = None,
        party_type: Optional[str] = None,
        party: Optional[str] = None,
        bank_party_name: Optional[str] = None,
        bank_party_iban: Optional[str] = None,
        bank_party_account_number: Optional[str] = None,
        **additional_fields,
    ) -> Optional[str]:
        """
        Internal method to create and submit Bank Transaction using secure operations framework.

        Uses secure_document_operation() to ensure proper permission validation and audit trail.

        Args:
            date: Transaction date
            bank_account: Bank Account name
            company: Company name
            deposit: Deposit amount (incoming)
            withdrawal: Withdrawal amount (outgoing)
            currency: Currency code
            reference_number: Unique reference (payment/settlement ID)
            description: Human-readable description
            transaction_id: Optional transaction ID field
            party_type: Optional party type (Customer, Supplier, Member)
            party: Optional party name
            bank_party_name: Optional counterparty name from bank statement
            bank_party_iban: Optional counterparty IBAN
            bank_party_account_number: Optional counterparty account number
            **additional_fields: Any additional fields to set on Bank Transaction

        Returns:
            Bank Transaction name if created, None on failure
        """
        import time

        from frappe.exceptions import DuplicateEntryError

        from verenigingen.utils.secure_operations import secure_document_operation
        from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

        # Deadlock retry configuration
        max_retries = 3
        retry_count = 0

        while retry_count < max_retries:
            try:
                # CRITICAL: Double-check for existing Bank Transaction immediately before insert
                # This minimizes the race condition window between check and insert.
                # Scoped to bank_account/company (see _find_matching_bank_transaction) so
                # this cannot mistake a different account's row sharing the reference for
                # "already exists" and skip creating THIS account's transaction (#383
                # review). Plain (non-resubmitting) check: this runs inside the
                # duplicate-entry/race retry loop (a QueryDeadlockError is re-raised, #2983),
                # where the transaction may already be gone -- retrying a submit from
                # here is not race detection's job.
                existing_match = self._find_matching_bank_transaction(reference_number, bank_account, company)
                existing_bt_name = existing_match.name if existing_match else None
                if existing_bt_name:
                    frappe.logger().info(
                        f"⏭️ Bank Transaction already exists (caught in retry loop): {existing_bt_name}"
                    )
                    return existing_bt_name

                bank_transaction_dict = {
                    "doctype": "Bank Transaction",
                    "date": date,
                    "bank_account": bank_account,
                    "company": company,
                    "deposit": deposit,
                    "withdrawal": withdrawal,
                    "currency": currency,
                    "reference_number": reference_number,
                    "description": description,
                    # No "status": ERPNext owns it. validate() makes every draft "Pending"
                    # and before_submit derives Unreconciled/Reconciled, so any value set
                    # here is overwritten (erpnext 7526af9b2; #2083 ruling).
                    "unallocated_amount": deposit if deposit > 0 else abs(withdrawal),
                    "allocated_amount": 0.0,
                }

                # Add transaction_id if provided (for balance transactions)
                if transaction_id:
                    bank_transaction_dict["transaction_id"] = transaction_id

                # Add party fields if provided (for dues payments)
                if party_type:
                    bank_transaction_dict["party_type"] = party_type
                if party:
                    bank_transaction_dict["party"] = party

                # Add bank party fields if provided (for SEPA/bank imports)
                if bank_party_name:
                    bank_transaction_dict["bank_party_name"] = bank_party_name
                if bank_party_iban:
                    bank_transaction_dict["bank_party_iban"] = bank_party_iban
                if bank_party_account_number:
                    bank_transaction_dict["bank_party_account_number"] = bank_party_account_number

                # Add any additional custom fields (e.g., Mollie-specific fields)
                for field, value in additional_fields.items():
                    if value is not None:
                        bank_transaction_dict[field] = value

                bank_transaction = frappe.get_doc(bank_transaction_dict)

                # Create Bank Transaction using secure operations framework
                # This handles permission validation and creates in draft if user lacks submit permission
                create_result = secure_document_operation(
                    operation="create",
                    doc=bank_transaction,
                    justification=f"Bank Transaction creation from {description[:50]}",
                    required_permissions=["Bank Transaction:create"],
                    allow_system_user=True,  # Allow system user fallback for webhook/automated contexts
                )

                if not create_result.success:
                    error_msg = ", ".join(create_result.errors) if create_result.errors else "Unknown error"

                    if _is_duplicate_key_error(error_msg):
                        # secure_document_operation() catches the IntegrityError /
                        # UniqueValidationError that doc.insert() raises on a real race
                        # and reports it as success=False with the error text here --
                        # it does NOT re-raise. So the `except (DuplicateEntryError,
                        # frappe.UniqueValidationError)` block below this loop, written
                        # for exactly this race, is never reached from this call (#1267).
                        # Recover the same way that block does.
                        frappe.logger().info(
                            f"⏭️ Bank Transaction create failed on a duplicate key for "
                            f"{reference_number} (bank_account={bank_account}); checking "
                            "for the row that won the race"
                        )
                        existing_match = self._find_matching_bank_transaction(
                            reference_number, bank_account, company
                        )
                        if existing_match:
                            frappe.logger().info(
                                "✅ Successfully recovered from race condition - using "
                                f"existing BT: {existing_match.name}"
                            )
                            return existing_match.name

                        # A cancel now frees the unique key (#2626), so a cancelled row holds it
                        # only if it was cancelled before that fix and the release patch has not
                        # run. Say so instead of reporting a race nobody lost (#1803).
                        cancelled_bt = frappe.db.get_value(
                            "Bank Transaction", {"reference_number": reference_number, "docstatus": 2}, "name"
                        )
                        if cancelled_bt:
                            frappe.log_error(
                                title="Bank Transaction Reference Held By Cancelled Row",
                                message=(
                                    f"Not booking {reference_number} again: its Bank Transaction "
                                    f"{cancelled_bt} was cancelled and still holds the unique "
                                    f"reference (bank_account={bank_account}); run the migrate patch "
                                    f"release_cancelled_bank_transaction_reference_keys_2626."
                                ),
                            )
                            return None

                        frappe.logger().error(
                            f"❌ CRITICAL: Bank Transaction create failed on a duplicate "
                            f"key for {reference_number} but cannot find existing record"
                        )
                        frappe.log_error(
                            title="Bank Transaction Race Condition Error",
                            message=(
                                f"Duplicate-key create failure for {reference_number} "
                                f"(bank_account={bank_account}) but no matching row "
                                f"found: {error_msg}"
                            ),
                        )
                        return None

                    frappe.logger().error(f"❌ Failed to create Bank Transaction: {error_msg}")
                    return None

                # Get the created document
                bank_transaction = create_result.document

                frappe.logger().info(
                    f"After create: Bank Transaction {bank_transaction.name} docstatus={bank_transaction.docstatus}"
                )

                # Attempt to submit Bank Transaction using secure operations framework
                # Framework will only submit if current user has submit permission
                # If user lacks permission, document remains in draft state
                submit_result = secure_document_operation(
                    operation="submit",
                    doc=bank_transaction,
                    justification=f"Bank Transaction submission for {reference_number}",
                    required_permissions=["Bank Transaction:submit"],
                    allow_system_user=False,  # Require actual user permission for submit
                )

                if submit_result.success:
                    frappe.logger().info(
                        f"✅ Created and submitted Bank Transaction: {bank_transaction.name} "
                        f"(ref: {reference_number}, amount: {currency} {deposit or withdrawal})"
                    )
                    return bank_transaction.name
                else:
                    # See #385: a failed submit is NOT necessarily "still a
                    # draft" -- db_update() can have already flipped docstatus
                    # to 1 before an on_submit hook raised. Report what
                    # partial_write actually found rather than assuming the
                    # cause was a missing permission (allow_system_user=False
                    # above makes that the common case, but not the only one).
                    if submit_result.partial_write:
                        frappe.logger().error(
                            f"⚠️ Bank Transaction {bank_transaction.name} (ref: {reference_number}) "
                            f"has persisted docstatus={submit_result.persisted_docstatus} despite "
                            f"a failed submit: {'; '.join(submit_result.errors)}"
                        )
                    else:
                        frappe.logger().info(
                            f"✅ Created Bank Transaction (draft): {bank_transaction.name} "
                            f"(ref: {reference_number}) - submit did not complete: "
                            f"{'; '.join(submit_result.errors) if submit_result.errors else 'user likely lacks submit permission'}"
                        )
                    return bank_transaction.name

            except (DuplicateEntryError, frappe.UniqueValidationError) as dup_error:
                # Handle race condition: another process created this Bank Transaction
                # UniqueValidationError is raised by secure_document_operation when IntegrityError occurs
                frappe.logger().info(
                    f"⏭️ Bank Transaction already created (race condition): {reference_number}"
                )

                # Query the existing Bank Transaction - it MUST exist since we got a duplicate error.
                # Scoped to bank_account/company for the same reason as the pre-insert
                # check above. Plain check, not a resubmit attempt: the row just committed
                # belongs to whichever process won the race, and may be mid-submit itself
                # (#383 review).
                existing_match = self._find_matching_bank_transaction(reference_number, bank_account, company)
                existing_bt_name = existing_match.name if existing_match else None

                if existing_bt_name:
                    frappe.logger().info(
                        f"✅ Successfully recovered from race condition - using existing BT: {existing_bt_name}"
                    )
                    return existing_bt_name
                else:
                    # This should never happen - we got a duplicate error but can't find the record
                    # This could indicate a database issue or the record was created and immediately deleted
                    frappe.logger().error(
                        f"❌ CRITICAL: Got duplicate error for {reference_number} but cannot find existing record. "
                        f"Retrying... (attempt {retry_count + 1}/{max_retries})"
                    )
                    retry_count += 1
                    if retry_count < max_retries:
                        time.sleep(0.1)  # Brief wait before retry
                        continue
                    else:
                        frappe.log_error(
                            title="Bank Transaction Race Condition Error",
                            message=f"Race condition recovery failed for {reference_number}: {dup_error}",
                        )
                        return None

            except NON_RESUMABLE_DB_ERRORS:
                # 1213: the server rolled back the WHOLE transaction, not just this insert. An
                # in-place retry of the Bank Transaction alone would "succeed" and report a booking
                # whose earlier writes (the caller's Member/Bank Account/Payment Entry) are gone, so
                # this must reach whoever owns the transaction boundary (#2983, #2700). A 1205
                # (QueryTimeoutError) re-raises too (#4343, ruling #3308): it returned None here, and the
                # caller then submitted its Payment Entry with no Bank Transaction.
                raise

            except Exception as e:
                reraise_if_job_timeout(e)  # #2235: never turn an RQ job timeout into a result
                frappe.logger().error(f"❌ Failed to create Bank Transaction: {e}")
                frappe.log_error(
                    title="Bank Transaction Creation Error",
                    message=f"Bank Transaction creation failed for reference {reference_number}: {e}",
                )
                return None

        # Should never reach here, but safety fallback
        return None

    def link_payment_entry(
        self,
        bt_name: str,
        pe_name: str,
        allocated_amount: Optional[float] = None,
    ) -> bool:
        """
        Link a Payment Entry to a Bank Transaction using ERPNext's reconciliation pattern.

        This method properly reconciles a Bank Transaction with a Payment Entry,
        following the same pattern as ERPNext's Bank Reconciliation Tool.

        The proper ERPNext pattern is:
            bt_doc.add_payment_entries([voucher])
            bt_doc.validate_duplicate_references()
            bt_doc.allocate_payment_entries()
            bt_doc.update_allocated_amount()
            bt_doc.set_status()
            bt_doc.save()

        A 1213/1205 is NOT retried and NOT turned into False: it propagates to the caller, which owns the
        transaction (#4535). Validation errors and other errors return False.

        Args:
            bt_name: Bank Transaction name
            pe_name: Payment Entry name
            allocated_amount: Optional specific amount to allocate (auto-calculated if None)

        Returns:
            True if linked successfully, False otherwise

        Example:
            creator = get_bank_transaction_creator()
            success = creator.link_payment_entry("ACC-BTN-2025-00001", "ACC-PAY-2025-00001")
            if success:
                print("Bank Transaction reconciled with Payment Entry")
        """
        # Check if already linked (idempotent) - do this outside retry loop
        existing_link = frappe.db.exists(
            "Bank Transaction Payments",
            {"parent": bt_name, "payment_entry": pe_name},
        )
        if existing_link:
            frappe.logger().debug(f"BT {bt_name} already linked to PE {pe_name}")
            return True

        def perform_link() -> Tuple[bool, str]:
            """
            Inner function to perform the actual linking.

            Returns:
                Tuple of (success, status_or_error)
            """
            bt_doc = frappe.get_doc("Bank Transaction", bt_name)

            # Use ERPNext's standard reconciliation pattern
            voucher = {
                "payment_doctype": "Payment Entry",
                "payment_name": pe_name,
            }
            bt_doc.add_payment_entries([voucher])  # Adds entry with allocated_amount=0
            bt_doc.validate_duplicate_references()
            bt_doc.allocate_payment_entries()  # Calculates actual allocation
            bt_doc.update_allocated_amount()
            bt_doc.set_status()
            # Security: True only inside authorised_follow_on_steps (#1930), else None (the normal check)
            bt_doc.save(ignore_permissions=follow_on_ignore_permissions())

            # Reload to get updated status after save hooks run
            bt_doc.reload()

            # Get actual allocated amount for logging
            actual_allocated = 0
            for pe in bt_doc.payment_entries:
                if pe.payment_entry == pe_name:
                    actual_allocated = pe.allocated_amount
                    break

            # Set clearance date on PE if not already set
            pe_doc = frappe.get_doc("Payment Entry", pe_name)
            if not pe_doc.clearance_date and bt_doc.date:
                pe_doc.db_set("clearance_date", bt_doc.date, update_modified=False)

            return (True, f"allocated: {actual_allocated}, status: {bt_doc.status}")

        try:
            # No in-place retry: a 1213 has already rolled the transaction back, so a retry runs against
            # lost state (#4535). A lock error reaches the caller, which owns the unit of work.
            success, status_info = perform_link()

            if success:
                frappe.logger().info(
                    f"✅ Linked Bank Transaction {bt_name} to Payment Entry {pe_name} ({status_info})"
                )
            return success

        except NON_RESUMABLE_DB_ERRORS:
            # #3013 / #4535: reporting a 1213/1205 as False lets the caller carry on against discarded work.
            raise

        except frappe.ValidationError as e:
            # Validation errors are non-retryable - log and fail
            frappe.logger().warning(f"Validation error linking BT {bt_name} to PE {pe_name}: {e}")
            frappe.log_error(
                title="BT-PE Link Validation Error",
                message=f"BT-PE link validation failed: BT={bt_name}, PE={pe_name}, error={e}",
            )
            return False

        except Exception as e:
            frappe.logger().warning(f"Could not link BT {bt_name} to PE {pe_name}: {e}")
            frappe.log_error(
                title="BT-PE Link Error",
                message=f"BT-PE link failed: BT={bt_name}, PE={pe_name}, error={e}",
            )
            return False


def get_bank_transaction_creator() -> BankTransactionCreator:
    """
    Factory function to get BankTransactionCreator singleton.

    Returns:
        BankTransactionCreator instance
    """
    return BankTransactionCreator()
