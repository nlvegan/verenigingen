"""
Mollie Membership Dues Payment Processor

Handles processing of Mollie payments for membership dues, including:
- Identifying dues payments vs donations by subscription_id
- Creating Payment Entries for historical dues payments
- Linking payments to members via customer_id
- Proper idempotency to prevent duplicate processing
"""

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import frappe
from frappe import _
from frappe.utils import flt, getdate, strip_html

from verenigingen.e_boekhouden.utils.invoice_helpers import ensure_fiscal_year_exists
from verenigingen.services.billing.coverage_calculator import calculate_coverage_for_payment_date
from verenigingen.services.billing.coverage_overlap_detector import check_coverage_overlap
from verenigingen.services.billing.invoice_matcher import INVOICE_AMOUNT_TOLERANCE_EUR, find_matching_invoice
from verenigingen.utils.bank_account_creation import create_party_bank_account, find_bank_account_by_iban
from verenigingen.utils.retry_utilities import execute_with_deadlock_retry
from verenigingen.utils.secure_operations import follow_on_ignore_permissions
from verenigingen.utils.settings_utils import resolve_company
from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    insert_and_submit_atomically,
    reraise_if_connection_lost,
)
from verenigingen.utils.validation.iban_validator import normalize_iban
from verenigingen.verenigingen_payments.mollie.core.client import MollieClient
from verenigingen.verenigingen_payments.mollie.domain.payment_classification import PaymentClassifier
from verenigingen.verenigingen_payments.mollie.services.unified_idempotency_manager import (
    get_unified_idempotency_manager,
)
from verenigingen.verenigingen_payments.mollie.utils.validators import validate_iban
from verenigingen.verenigingen_payments.services.bank_transaction_creator import get_bank_transaction_creator
from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config
from verenigingen.verenigingen_payments.services.payment.booking_preflight import refuse_unless_user_may_book
from verenigingen.verenigingen_payments.services.payment.payment_entry_creation_service import (
    payment_entry_service,
)
from verenigingen.verenigingen_payments.utils.bank_transaction_reference_key import SYSTEM_ISSUED_FIELDNAME
from verenigingen.verenigingen_payments.utils.mollie_idempotency_key import (
    forward_payment_staff_cancelled,
    refuse_staff_cancelled_forward_payment,
)
from verenigingen.verenigingen_payments.utils.payment_data_extractor import get_payment_data_extractor

# =============================================================================
# Constants
# =============================================================================

# Payment validation thresholds
MAX_PAYMENT_AMOUNT_WARNING = Decimal("10000")  # Log warning for payments above this amount

# Batch processing limits
BATCH_PAYMENT_LIMIT = 250  # Maximum payments to process in one batch (prevents memory exhaustion)

# Query limits for lookups
UNPAID_INVOICE_LOOKUP_LIMIT = 3  # Number of recent unpaid invoices to include in result


def _add_problem(problems: Optional[List[str]], reason: Any) -> None:
    """Add ``reason`` as plain text for a caller that wants to report it; ERPNext's messages carry HTML."""
    if problems is not None:
        problems.append(strip_html(str(reason)))


class DuesPaymentProcessor:
    """Process Mollie payments for membership dues"""

    def __init__(self):
        self.mollie_client = MollieClient()
        self.classifier = PaymentClassifier()
        self.bank_tx_creator = get_bank_transaction_creator()

    def _ensure_fiscal_year(self, payment_date: date, company: str, context: str) -> str:
        """
        Ensure a fiscal year exists for the given date, creating it if necessary.

        Uses ensure_fiscal_year_exists() which auto-creates calendar year fiscal years
        when they don't exist. This is essential for the recovery function to work
        with historical payments from years that may not have fiscal years set up.

        Args:
            payment_date: The posting date to validate
            company: Company name
            context: Description for error messages (e.g., "invoice", "Payment Entry")

        Returns:
            Fiscal year name (created if needed)

        Raises:
            Exception: If fiscal year cannot be created (permission error, etc.)
        """
        fiscal_year = ensure_fiscal_year_exists(payment_date, company)
        frappe.logger().info(
            f"Fiscal year {fiscal_year} ensured for {context} with posting_date={payment_date}"
        )
        return fiscal_year

    # TODO: Consider moving to member_utils.py as get_member_doc_with_customer()
    # if this pattern is needed elsewhere in the codebase
    def _get_member_with_customer(self, member_name: str) -> Tuple[Any, str]:
        """
        Get member document and validate customer exists.

        Centralizes the common pattern of loading a member and requiring
        a linked customer for payment/invoice operations.

        Note:
            This method throws on validation failure rather than returning None.
            Callers should wrap in try/except if graceful degradation is needed.

        Args:
            member_name: Member document name

        Returns:
            Tuple of (member_doc, customer_name)

        Raises:
            frappe.DoesNotExistError: If member does not exist
            frappe.ValidationError: If member has no linked customer
        """
        member = frappe.get_doc("Member", member_name)
        customer = member.customer

        if not customer:
            frappe.throw(f"Member {member_name} has no linked Customer record")

        return member, customer

    def identify_payment_type(self, payment: Any, alert_staff: bool = False) -> str:
        """
        Identify whether a payment is for membership dues or a donation.

        Uses the PaymentClassifier strategy pattern for classification with audit trail.

        Args:
            payment: Mollie payment object
            alert_staff: True only from a delivery/booking path (#1497 (2)); default quiet

        Returns:
            str: "dues", "donation", "order", "unknown", or "ambiguous" (a Mollie id several
            Members hold; callers that act only on "dues" or "donation" refuse it)
        """
        result = self.classifier.classify(payment, alert_staff)
        return result.payment_type

    def find_member_for_payment(self, payment, alert_staff: bool = False) -> Optional[str]:
        """
        Find the Member record associated with a Mollie payment.

        Uses the centralized MemberPaymentMatcher for consistent matching
        across all payment processing modes. Matches by:
        1. customer_id lookup (all members, regardless of status)
        2. Description parsing (Assoc-Member-XXXX-XX-XXXX pattern)

        Note: subscription_id is NOT used because subscriptions change over time
        and historical payments would have outdated subscription IDs.

        Args:
            payment: Mollie payment object
            alert_staff: True only from a delivery/booking path (#1497 (2)); default quiet

        Returns:
            str: Member name if found, None otherwise (also None when the payment's customer
            id is shared by several Members, #2576)
        """
        from verenigingen.verenigingen_payments.mollie.utils.member_payment_matcher import (
            get_member_payment_matcher,
        )

        matcher = get_member_payment_matcher()
        member = matcher.find_member_for_payment(payment, alert_staff)

        if member:
            frappe.logger().info(f"[Mollie] Found member {member['name']} for payment {payment.id}")
            return member["name"]

        frappe.logger().warning(f"[Mollie] No member found for payment {payment.id}")
        return None

    def _extract_and_save_consumer_bank_data(self, member_name: str, payment) -> None:
        """
        Extract consumer bank account data from Mollie payment and save to Member/Customer.

        This enables future payment matching by IBAN. Data is extracted from Mollie's
        payment.details for iDEAL, bank transfer, and direct debit payments.

        Args:
            member_name: Member document name
            payment: Mollie payment object with details
        """
        try:
            # Extract payment details
            details = getattr(payment, "details", None)
            if not details:
                return

            # Handle both dict and object-style access
            if hasattr(details, "get"):
                consumer_name = details.get("consumerName")
                consumer_account = details.get("consumerAccount")
            else:
                consumer_name = getattr(details, "consumerName", None) or getattr(
                    details, "consumer_name", None
                )
                consumer_account = getattr(details, "consumerAccount", None) or getattr(
                    details, "consumer_account", None
                )

            if not consumer_account:
                return

            # Validate IBAN format
            is_valid_iban = validate_iban(consumer_account)
            if not is_valid_iban:
                frappe.logger().debug(
                    f"Consumer account {consumer_account} is not a valid IBAN, skipping bank data save"
                )
                return

            # Clean IBAN
            clean_iban = normalize_iban(consumer_account)

            # Get Member document
            member = frappe.get_doc("Member", member_name)

            # Save IBAN to Member if not already set
            if not member.iban:
                member.iban = clean_iban
                # Security: IBAN update from authenticated Mollie webhook - bank data from verified payment
                member.save(ignore_permissions=True)
                frappe.logger().info(
                    f"[Mollie] Saved IBAN {clean_iban} to Member {member_name} from Mollie payment"
                )

            # Create Bank Account link for Customer (enables future MT940 matching)
            if member.customer:
                self._ensure_customer_bank_account(member.customer, clean_iban, consumer_name)

        except Exception as e:
            # Fail loudly - bank data integrity is important for future matching
            frappe.log_error(
                title="Mollie Bank Data Save Failed", message=f"Member: {member_name}, Error: {str(e)}"
            )
            raise

    def _ensure_customer_bank_account(
        self, customer: str, iban: str, account_holder_name: str = None
    ) -> None:
        """
        Ensure a Bank Account record exists linking this IBAN to the Customer.

        Args:
            customer: Customer document name
            iban: IBAN to link
            account_holder_name: Optional account holder name from payment
        """
        try:
            # Check if Bank Account already exists for this IBAN
            existing = find_bank_account_by_iban(iban)
            if existing:
                # Check if it's linked to the right customer
                existing_party = frappe.db.get_value(
                    "Bank Account", existing, ["party_type", "party"], as_dict=True
                )
                if existing_party and existing_party.get("party") == customer:
                    return  # Already correctly linked

                # Exists but linked to different party - log and skip
                frappe.logger().debug(
                    f"Bank Account for IBAN {iban} exists but linked to {existing_party}, not updating"
                )
                return

            # Create Bank Account linking IBAN to Customer
            create_party_bank_account("Customer", customer, iban, source="Mollie")

            frappe.logger().info(f"[Mollie] Created Bank Account link: IBAN {iban} -> Customer {customer}")

        except Exception as e:
            # Fail loudly - bank account linking is important for payment matching
            frappe.log_error(
                title="Bank Account Creation Failed",
                message=f"Customer: {customer}, IBAN: {iban}, Error: {str(e)}",
            )
            raise

    def _get_or_create_historical_invoice(
        self,
        member_name: str,
        payment_date: date,
        payment_amount: float,
        problems: Optional[List[str]] = None,
    ) -> Optional[str]:
        """
        Get existing invoice or create a new historical invoice for a payment.

        BILLING-FREQUENCY-AWARE COVERAGE:
        Coverage period is calculated based on the member's dues schedule billing frequency,
        not hardcoded quarterly logic. Falls back to the billing_cutoff_frequency from
        Verenigingen Settings if no dues schedule exists.

        TECHNICAL IMPLEMENTATION:
        This method bypasses the standard InvoiceGenerator service because historical imports don't have
        Membership Dues Schedules. This is acceptable for one-time data migration but should not be used
        for ongoing payment processing.

        Uses priority hierarchy for membership type:
        1. Member's current_membership_plan (if exists)
        2. Default membership type from Verenigingen Settings

        Input Validation:
        - Payment amount must be positive and reasonable (< €10,000)
        - Payment date cannot be in the future
        - Coverage dates must be logically valid

        Database Impact:
        - Reads: Member, Membership, Verenigingen Settings, Sales Invoice, Membership Dues Schedule
        - Writes: Sales Invoice (if created), Item (if dues item missing)

        Args:
            member_name: Member document name (e.g., "Assoc-Member-2024-01-0001")
            payment_date: Date the payment was made (determines coverage based on billing frequency)
            payment_amount: Amount in EUR (must be positive)
            problems: Optional list; the reason why no invoice could be created is added to it (#5016)

        Returns:
            Sales Invoice name if found/created, None if:
            - Member has no customer record
            - No membership type available
            - Invoice creation fails (logged to error log)

        Raises:
            ValueError: If payment_amount or payment_date are invalid
            frappe.ValidationError: If member or membership data is invalid

        Side Effects:
            - May create new Sales Invoice (auto-submitted)
            - May create new Item if membership dues item doesn't exist
            - Logs audit trail for historical backdating
            - Logs errors to "Historical Invoice Creation Error"

        Example:
            >>> processor = DuesPaymentProcessor(mollie_client)
            >>> invoice = processor._get_or_create_historical_invoice(
            ...     "Assoc-Member-2024-01-0001",
            ...     date(2024, 5, 15),  # Coverage depends on member's billing frequency
            ...     25.0
            ... )
            >>> # Returns invoice covering period based on billing frequency
        """
        # Input validation
        if payment_amount <= 0:
            raise ValueError(f"Payment amount must be positive, got {payment_amount}")

        if payment_amount > MAX_PAYMENT_AMOUNT_WARNING:
            frappe.logger().warning(
                f"Unusually large payment amount €{payment_amount} for member {member_name}. "
                f"Threshold: €{MAX_PAYMENT_AMOUNT_WARNING}. Proceeding but flagging for review."
            )

        # Validate payment_date is not in future. Compare against frappe's
        # site-tz today() (getdate()), NOT Python's date.today() (server/UTC tz):
        # in the late-UTC window the two differ by a day, which wrongly rejected
        # valid same-day payments (a real TZ-boundary bug, not just a test flake).
        payment_date = getdate(payment_date)
        if payment_date > getdate():
            raise ValueError(f"Payment date {payment_date} cannot be in the future")

        try:
            # Calculate coverage dates based on member's billing frequency
            coverage_start, coverage_end = calculate_coverage_for_payment_date(member_name, payment_date)

            frappe.logger().info(
                f"Looking for invoice for {member_name} covering {coverage_start} to {coverage_end}"
            )

            # Get member doc
            member = frappe.get_doc("Member", member_name)

            if not member.customer:
                frappe.logger().error(f"Member {member_name} has no customer record")
                return None

            # Check for overlapping coverage (not just exact match)
            # This prevents creating invoices that would overlap with existing coverage
            overlap_result = check_coverage_overlap(
                customer=member.customer,
                proposed_start=coverage_start,
                proposed_end=coverage_end,
                exclude_cancelled=True,
            )

            if overlap_result.has_overlap:
                if overlap_result.exact_match:
                    # Exact match found - check if it has outstanding amount
                    exact_invoice = frappe.db.get_value(
                        "Sales Invoice",
                        overlap_result.exact_match,
                        ["name", "outstanding_amount", "docstatus"],
                        as_dict=True,
                    )
                    if exact_invoice and exact_invoice.docstatus == 0:
                        # A DRAFT covers this period. It is not payable - Payment Entry
                        # refuses a reference to an unsubmitted document - and it is not
                        # "already paid" either: ERPNext computes outstanding_amount on
                        # every non-cancelled save, so a draft carries its full
                        # grand_total and would otherwise pass the test below. Creating a
                        # second invoice would duplicate the draft, so leave it to a human.
                        frappe.logger().warning(
                            f"[Mollie] Draft invoice {exact_invoice.name} covers "
                            f"{coverage_start} to {coverage_end} for member {member_name}. "
                            f"Cannot allocate to a draft and will not duplicate it - "
                            f"submit or remove the draft. Manual review required."
                        )
                        return None
                    if exact_invoice and exact_invoice.outstanding_amount > 0:
                        frappe.logger().info(
                            f"[Mollie] Found existing invoice {exact_invoice.name} for coverage period "
                            f"{coverage_start} to {coverage_end} (outstanding: {exact_invoice.outstanding_amount})"
                        )
                        return exact_invoice.name
                    else:
                        # Invoice exists but is already paid - create new one for this payment
                        # This handles cases where member paid twice or there's a billing issue
                        frappe.logger().info(
                            f"[Mollie] Invoice {overlap_result.exact_match} exists for coverage "
                            f"{coverage_start} to {coverage_end} but is already paid. "
                            f"Creating new invoice for this payment."
                        )
                        # Fall through to create new invoice
                else:
                    # Overlapping but not exact - cannot safely create invoice
                    overlapping_names = [inv["name"] for inv in overlap_result.overlapping_invoices]
                    frappe.logger().warning(
                        f"[Mollie] Coverage overlap detected for member {member_name}: "
                        f"proposed {coverage_start} to {coverage_end} overlaps with "
                        f"existing invoice(s): {', '.join(overlapping_names)}. "
                        f"Skipping invoice creation - manual review required."
                    )
                    return None  # Signal to caller that invoice wasn't created due to overlap

            # No existing invoice - need to create one
            # Determine membership type using priority hierarchy with caching
            membership_type = self._get_membership_type_cached(member)

            if not membership_type:
                frappe.logger().error(
                    f"No membership type available for invoice generation (member: {member_name})"
                )
                _add_problem(problems, _("No membership type is known for member {0}").format(member_name))
                return None

            # Create invoice directly (simpler than using InvoiceGenerator which requires a schedule)
            invoice_name = self._create_simple_invoice(
                member,
                membership_type,
                coverage_start,
                coverage_end,
                payment_amount,
                payment_date,
                problems=problems,
            )

            if invoice_name:
                frappe.logger().info(
                    f"[Mollie] Created historical invoice {invoice_name} for {member_name} "
                    f"(coverage: {coverage_start} to {coverage_end})"
                )

            return invoice_name

        except NON_RESUMABLE_DB_ERRORS:
            # A None here reads as "no invoice", and _create_payment_entry_for_dues then books the
            # payment UNALLOCATED. A lock error means the server discarded the work: the caller must
            # see it (#3001, #2983).
            raise
        except Exception as e:
            reraise_if_connection_lost(e)
            _add_problem(problems, e)
            frappe.log_error(
                title="Historical Invoice Creation Error",
                message=f"Error creating historical invoice for {member_name}: {str(e)}",
            )
            return None

    def _get_membership_type_cached(self, member_doc: Any) -> Optional[str]:
        """
        Get membership type for member with caching to optimize batch processing.

        Priority hierarchy:
        1. Member's current_membership_plan.membership_type
        2. Default from Verenigingen Settings

        Caching Strategy:
        - Caches membership plan lookups to avoid N+1 queries during batch processing
        - Caches default membership type from settings (singleton, rarely changes)
        - Cache lifetime: Duration of DuesPaymentProcessor instance (safe for batch jobs)

        Args:
            member_doc: Member document

        Returns:
            Membership type name, or None if not available
        """
        # Initialize cache on first use
        if not hasattr(self, "_membership_type_cache"):
            self._membership_type_cache = {}
            self._default_membership_type = None

        # Try member's current membership plan (cached)
        if member_doc.current_membership_plan:
            if member_doc.current_membership_plan not in self._membership_type_cache:
                # Cache miss - fetch from database
                try:
                    membership_type = frappe.db.get_value(
                        "Membership", member_doc.current_membership_plan, "membership_type", cache=True
                    )
                    if membership_type:
                        self._membership_type_cache[member_doc.current_membership_plan] = membership_type
                        frappe.logger().info(
                            f"Cached membership type {membership_type} for plan {member_doc.current_membership_plan}"
                        )
                except Exception as e:
                    frappe.logger().warning(
                        f"Failed to fetch membership type for plan {member_doc.current_membership_plan}: {e}"
                    )

            # Return from cache if available
            if member_doc.current_membership_plan in self._membership_type_cache:
                return self._membership_type_cache[member_doc.current_membership_plan]

        # Fallback to default from settings (cached)
        if self._default_membership_type is None:
            settings = frappe.get_single("Verenigingen Settings")
            # Normalise to None. An unset Link on a Single reads back as "" once the
            # field has ever been written, and only as None when the row was never
            # created — so this returned "" on some sites and None on others while
            # the signature and docstring promise Optional[str]. The one caller uses
            # `if not membership_type`, so behaviour is unchanged; what changes is
            # that the contract is now true on every site.
            self._default_membership_type = settings.default_membership_type or None
            frappe.logger().info(f"Cached default membership type: {self._default_membership_type}")

        return self._default_membership_type

    def _create_simple_invoice(
        self,
        member_doc: Any,
        membership_type: str,
        coverage_start: date,
        coverage_end: date,
        amount: float,
        payment_date: date,
        problems: Optional[List[str]] = None,
    ) -> Optional[str]:
        """
        Create a simple Sales Invoice for historical payment (mijnrood import use case).

        IMPORTANT - ONE-TIME MIGRATION CODE:
        This method creates invoices directly without going through InvoiceGenerator service.
        This is acceptable for historical data migration where Membership Dues Schedules don't exist,
        but should NOT be used for ongoing payment processing.

        Invoice Configuration:
        - Posting date: Set to actual payment date (backdated) using set_posting_time flag
        - Due date: Same as posting date (historical payments are already paid)
        - Coverage dates: Stored in custom fields for period tracking
        - Income account: From Verenigingen Settings or company default
        - Auto-submit: Yes (historical invoices should be complete)

        Audit Trail:
        - Logs historical backdating for compliance review
        - Creates audit trail entry for manual invoice creation

        Args:
            member_doc: Member document instance
            membership_type: Membership type name (e.g., "Standard Member", "Student Member")
            coverage_start: Coverage period start date
            coverage_end: Coverage period end date
            amount: Invoice amount in EUR
            payment_date: Actual payment date (used for posting_date)
            problems: Optional list; the reason of a failed creation is added to it (#5016)

        Returns:
            Sales Invoice name if successful, None if creation fails (then no invoice row is left behind)

        Raises:
            QueryDeadlockError / QueryTimeoutError (1213 / 1205) and a lost connection (2006 / 2013):
            never swallowed, never retried here.
            Any other exception is logged and None is returned for graceful degradation.

        Side Effects:
            - Creates and submits Sales Invoice
            - May create new Item if membership dues item doesn't exist
            - Logs to "Invoice Creation Failed" on error

        Note:
            This method assumes overlap checking has already been done by the caller
            (e.g., _get_or_create_historical_invoice). It does not re-validate coverage.
        """
        # Setup phase: gather configuration (not retryable - these are config errors)
        settings = frappe.get_single("Verenigingen Settings")
        from verenigingen.utils.invoice_price_list import get_selling_price_list_for_currency
        from verenigingen.utils.settings_utils import get_payments_settings

        payments_settings = get_payments_settings()

        # Ensure fiscal year exists (auto-creates if needed for recovery processing)
        self._ensure_fiscal_year(payment_date, settings.company, f"invoice for {member_doc.name}")

        # Get income account from Payments Settings (preferred) or company default
        income_account = payments_settings.dues_income_account if payments_settings else None
        if not income_account:
            company_doc = frappe.get_cached_doc("Company", settings.company)
            income_account = company_doc.default_income_account

        if not income_account:
            frappe.logger().error("No income account configured")
            _add_problem(problems, _("No income account is configured for membership dues"))
            return None

        # No retry here: after a 1213 the server has rolled the whole transaction back, so re-running
        # only this closure would write the invoice into a transaction that has lost the caller's
        # earlier work (#3001, as #2983 for bank_transaction_creator). The layer that owns the whole
        # unit decides whether to retry.
        def create_invoice():
            invoice = frappe.new_doc("Sales Invoice")
            invoice.customer = member_doc.customer
            invoice.company = settings.company
            # #3034/#2810: pin the company currency (as invoice_generator does) and a selling price list in
            # it. Left unset, the site-default currency can mismatch the company's receivable account, and
            # a default list in another currency makes erpnext fetch a live rate, refused for a non-System user.
            invoice.currency = frappe.get_cached_value("Company", settings.company, "default_currency")
            invoice.conversion_rate = 1.0
            invoice.selling_price_list = get_selling_price_list_for_currency(
                invoice.currency, member_doc.customer
            )

            # Set posting date explicitly (must be done before insert to prevent auto-setting)
            invoice.posting_date = payment_date
            invoice.set_posting_time = 1  # Enable custom posting date
            invoice.due_date = payment_date

            # Set coverage period custom fields
            invoice.custom_coverage_start_date = coverage_start
            invoice.custom_coverage_end_date = coverage_end

            # Set membership invoice flag and member link
            invoice.is_membership_invoice = 1
            invoice.member = member_doc.name

            # Audit logging for historical backdating
            frappe.logger().warning(
                f"HISTORICAL INVOICE CREATION: User {frappe.session.user} creating backdated invoice "
                f"for member {member_doc.name} ({member_doc.full_name}) with posting_date={payment_date} "
                # getdate(), not date.today(): this line audits a backdating decision
                # the method took against the site-tz today (see the future-date guard
                # above), so it must name the same day (#628).
                f"(today={getdate()}), coverage={coverage_start} to {coverage_end}, amount=€{amount}"
            )

            # Resolve chapter cost center with company fallback
            cost_center = self._resolve_chapter_cost_center(member_doc, settings.company)

            # Add item
            item_name = f"Membership Dues - {membership_type}"
            item_dict = {
                "item_code": self._get_or_create_dues_item(item_name, settings.company, income_account),
                "qty": 1,
                "rate": amount,
                "income_account": income_account,
                "description": f"Membership dues for {member_doc.full_name} ({membership_type}) - Period: {coverage_start} to {coverage_end}",
            }
            if cost_center:
                item_dict["cost_center"] = cost_center
            invoice.append("items", item_dict)

            # Skip link validation on insert: custom Link fields (member, cost_center)
            # are pre-validated above but Frappe's insert-time link check silently
            # clears them when the target DocType uses non-standard naming.
            invoice.flags.ignore_links = True
            # One unit: a submit that fails after docstatus 1 is written must leave no invoice (#5016)
            # Security: True only inside authorised_follow_on_steps (#1930), else None (the normal check)
            invoice.flags.ignore_permissions = follow_on_ignore_permissions()
            insert_and_submit_atomically(invoice)
            return invoice.name

        try:
            return create_invoice()
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_connection_lost(e)
            _add_problem(problems, e)
            frappe.logger().error(f"Failed to create simple invoice: {str(e)}")
            frappe.log_error(
                title="Sales Invoice Creation Error",
                message=f"Sales Invoice creation failed for member {member_doc.name}: {e}",
            )
            return None

    def _get_or_create_dues_item(self, item_name: str, company: str, income_account: str) -> str:
        """Get or create a membership dues item."""
        if frappe.db.exists("Item", item_name):
            return item_name

        try:
            item = frappe.new_doc("Item")
            item.item_code = item_name
            item.item_name = item_name
            item.item_group = "Services"
            item.stock_uom = "Unit"
            item.is_stock_item = 0
            # Security: True only inside authorised_follow_on_steps (#1930), else None (the normal check)
            item.insert(ignore_permissions=follow_on_ignore_permissions(), ignore_if_duplicate=True)
            return item_name
        except NON_RESUMABLE_DB_ERRORS:
            # Not an item problem: the generic name below would put a wrong item on the invoice (#3001).
            raise
        except Exception:
            # If creation fails, try to find any membership dues item
            existing_item = frappe.get_all(
                "Item", filters={"item_name": ["like", "%Membership Dues%"]}, limit=1
            )
            if existing_item:
                return existing_item[0].name
            return "Membership Dues"  # Fallback to generic name

    def _resolve_chapter_cost_center(self, member_doc: Any, company: str) -> Optional[str]:
        """
        Resolve the cost center for a member's primary chapter.

        Falls back to company default cost center if no chapter cost center is found.

        Args:
            member_doc: Member document instance
            company: Company name for fallback

        Returns:
            Cost center name, or None if neither chapter nor company has one configured
        """
        from verenigingen.services.chapter.chapter_utils import get_member_primary_chapter

        chapter = get_member_primary_chapter(member_doc.name)
        if chapter:
            cost_center = frappe.db.get_value("Chapter", chapter, "cost_center")
            if cost_center and frappe.db.exists("Cost Center", cost_center):
                return cost_center

        # Fallback to company default
        company_cost_center = frappe.db.get_value("Company", company, "cost_center")
        if company_cost_center and frappe.db.exists("Cost Center", company_cost_center):
            return company_cost_center

        return None

    def process_dues_payment(
        self,
        payment_id: str,
        payment=None,
        creation_mode: Optional[str] = None,
        invoice_name: Optional[str] = None,
        alert_staff: bool = False,
        member_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Process a membership dues payment from Mollie.

        Creates a Payment Entry or Bank Transaction for the member's dues payment.
        Uses proper idempotency checks to prevent duplicate processing.

        Args:
            payment_id: Mollie payment ID
            payment: Optional Mollie payment object (if already fetched)
            creation_mode: Optional override for document creation mode.
                         "Payment Entry" to create Payment Entry directly
                         "Bank Transaction" to create Bank Transaction for reconciliation
                         None (default) to use centralized configuration
            invoice_name: Optional pre-matched invoice name to allocate PE against
            alert_staff: True only from a delivery path (the webhook, #1497 (2)): a customer id
                several Members share raises the staff alert (#2576)

        Returns:
            dict: Processing result with status, payment_entry, member, etc.
        """
        result = {
            "payment_id": payment_id,
            "status": "pending",
            "payment_type": "unknown",
            "member": None,
            "payment_entry": None,
            "bank_transaction": None,
            "error": None,
            "skipped_reason": None,
        }

        try:
            # Fetch payment from Mollie if not provided
            if not payment:
                payment = self.mollie_client.sdk_client.payments.get(payment_id)

            result["payment_status"] = payment.status
            result["amount"] = (
                f"{payment.amount['value']} {payment.amount['currency']}" if payment.amount else "Unknown"
            )

            # Only process paid payments
            if payment.status != "paid":
                result["status"] = "skipped"
                result["skipped_reason"] = f"Payment status is '{payment.status}', not 'paid'"
                return result

            # Check idempotency using centralized service
            idempotency_check = self.bank_tx_creator.check_mollie_payment_processed(
                payment_id,
                check_payment_entry=True,  # Dual mode: check both Payment Entry and Bank Transaction
            )

            # #2698: unknown is not "not processed" -- booking now could duplicate or skip.
            # status "error" makes the webhook answer 5xx so Mollie redelivers once fixed.
            if idempotency_check.get("config_error"):
                result["status"] = "error"
                result["error"] = (
                    f"Mollie bank account config error, payment not booked: "
                    f"{idempotency_check['config_error']}"
                )
                return result

            # Detect partial processing scenarios
            has_payment_entry = bool(idempotency_check.get("payment_entry"))
            has_bank_transaction = bool(idempotency_check.get("bank_transaction"))

            # Full processing complete - both exist
            if has_payment_entry and has_bank_transaction:
                result["status"] = "already_processed"
                result["payment_entry"] = idempotency_check["payment_entry"]
                result["bank_transaction"] = idempotency_check["bank_transaction"]
                result["skipped_reason"] = "Both Payment Entry and Bank Transaction already exist"
                return result

            # A Payment Entry exists (check_already_processed reports it without the Bank
            # Transaction): the payment is booked. But the BT -> PE link is a separate step
            # that can fail after the PE is submitted (#1803), leaving the cash both booked
            # and in the reconciliation pool; a redelivery is the only retry there is.
            if has_payment_entry and not has_bank_transaction:
                result["status"] = "already_processed"
                result["payment_entry"] = idempotency_check["payment_entry"]
                result["skipped_reason"] = "Payment Entry already exists (legacy mode)"
                self._relink_unlinked_bank_transaction(payment_id, idempotency_check["payment_entry"], result)
                return result

            # Identify payment type
            if member_name and invoice_name:
                invoice_member = frappe.db.get_value("Sales Invoice", invoice_name, "member")
                if invoice_member != member_name:
                    result["status"] = "error"
                    result["error"] = f"Invoice {invoice_name} does not belong to member {member_name}"
                    return result

            payment_type = "dues" if member_name else self.identify_payment_type(payment)
            result["payment_type"] = payment_type

            if payment_type != "dues":
                result["status"] = "skipped"
                result["skipped_reason"] = f"Payment type is '{payment_type}', not membership dues"
                return result

            # Find associated member
            member_name = member_name or self.find_member_for_payment(payment, alert_staff)
            if not member_name:
                result["status"] = "error"
                result["error"] = "No member found for this payment"
                return result

            result["member"] = member_name

            # #1803: a confirmed payment is booked ALLOCATED to the member's open dues
            # invoice when exactly one is identifiable; otherwise it stays a Bank
            # Transaction for staff (never a guess between several).
            if not invoice_name:
                invoice_name = self._match_open_dues_invoice(member_name, payment)
                result["matched_invoice"] = invoice_name

            # Partial processing: Bank Transaction exists but no Payment Entry, AND there
            # is an invoice to allocate to (the caller's, or the one matched above).
            # Continue to create that Payment Entry, skipping Bank Transaction creation.
            #
            # Without an invoice, "Bank Transaction only" is the COMPLETE outcome of
            # Bank Transaction mode, so a repeat delivery of the same payment id (a
            # Mollie retry, or the re-post that announces a refund) must leave state
            # alone. Completing it used to post an UNALLOCATED Payment Entry and
            # reconcile the BT to it: cash became a customer advance and the BT left the
            # reconciliation queue (#1780). That caller falls through to the Bank
            # Transaction branch below, whose create() returns the existing row (and
            # resubmits it if it was left in draft).
            #
            # A DRAFT Bank Transaction also goes through that branch: it must be
            # submitted before a Payment Entry is linked to it.
            partial_processing = (
                has_bank_transaction
                and not has_payment_entry
                and bool(invoice_name)
                and idempotency_check.get("docstatus") != 0
            )

            if invoice_name:
                # Before the first write: a refusal after the Bank Transaction would leave it half booked
                refuse_unless_user_may_book(invoice_name)

            # Extract and save consumer bank data from Mollie payment
            # This populates Member.iban and creates Bank Account links for future matching
            self._extract_and_save_consumer_bank_data(member_name, payment)

            # Determine creation mode: use override if provided, otherwise use centralized configuration
            if creation_mode is None:
                mollie_config = get_mollie_config()
                creation_mode = mollie_config.get_dues_payment_creation_mode()

            # Initialize tracking variables
            record_name = None
            bt_name = None

            # Handle partial processing: if Bank Transaction exists, only create Payment Entry
            if partial_processing:
                frappe.logger().info(
                    f"[Mollie] Partial processing for {payment_id}: Bank Transaction {idempotency_check['bank_transaction']} "
                    f"exists but no Payment Entry. Creating Payment Entry only."
                )
                record_name = self._create_payment_entry_for_dues(
                    member_name, payment, invoice_name=invoice_name
                )
                record_type = "Payment Entry"

                if record_name:
                    existing_bt = idempotency_check["bank_transaction"]
                    result["status"] = "success"
                    result["payment_entry"] = record_name
                    result["bank_transaction"] = existing_bt  # Reference existing
                    result["record_type"] = record_type
                    result["partial_processing"] = True
                    # Reconcile the newly-created Payment Entry against the
                    # EXISTING Bank Transaction. The full-creation path reconciles
                    # BT<->PE; partial processing must do the same or the existing
                    # BT and the new PE are left unlinked.
                    result["reconciled"] = self._reconcile_bank_transaction_with_payment_entry(
                        existing_bt, record_name, payment_id=payment_id
                    )
                    result["message"] = (
                        f"Completed partial processing: Created Payment Entry {record_name} "
                        f"for existing Bank Transaction {existing_bt}"
                    )
            elif creation_mode == "Payment Entry":
                # DEPRECATED: Legacy mode causes GL entry issues when invoice not linked.
                # All payments must use Bank Transaction for proper reconciliation.
                frappe.log_error(
                    message=(
                        f"[Mollie] DEPRECATED: 'Payment Entry' creation_mode for payment {payment_id}. "
                        f"Update Mollie Settings to 'Bank Transaction'. Falling back to BT mode."
                    ),
                    title="Deprecated Payment Entry Mode",
                )
                creation_mode = "Bank Transaction"

            if creation_mode == "Bank Transaction" and not partial_processing:
                # Default mode: Create Bank Transaction for reconciliation.
                # Skipped during partial processing: a Bank Transaction already
                # exists there (the partial branch above only creates the missing
                # Payment Entry); running this block would create a duplicate BT
                # and overwrite the partial-processing success result.
                bt_name = self._create_bank_transaction_for_dues(member_name, payment)
                record_type = "Bank Transaction"

                if bt_name and frappe.db.get_value("Bank Transaction", bt_name, "docstatus") == 0:
                    # The creator's resubmit was refused or failed: a draft is not a booking.
                    # Same answer as the orchestrator (#822, "still a draft"); "error" makes the
                    # webhook answer 5xx so Mollie redelivers and a permitted caller resubmits.
                    result["status"] = "error"
                    result["bank_transaction"] = bt_name
                    result["error"] = f"Bank Transaction {bt_name} is still a draft (submit refused)"
                    return result
                elif bt_name:
                    # A draft BT the creator just resubmitted is work done, not a skip.
                    already_complete = has_bank_transaction and idempotency_check.get("docstatus") != 0
                    result["status"] = "already_processed" if already_complete else "success"
                    if already_complete:
                        result["skipped_reason"] = "Bank Transaction already exists (Bank Transaction mode)"
                    result["bank_transaction"] = bt_name
                    if not invoice_name:
                        self._signal_coverage_less_open_invoices(member_name, payment, bt_name)

                    # If an invoice is known, also create the PE and reconcile. Only against
                    # a SUBMITTED Bank Transaction: a draft one (its submit failed) is left
                    # for the retry, which resubmits it and then allocates.
                    if invoice_name and frappe.db.get_value("Bank Transaction", bt_name, "docstatus") == 1:
                        pe_name = self._create_payment_entry_for_dues(
                            member_name, payment, invoice_name=invoice_name
                        )
                        if pe_name:
                            result["payment_entry"] = pe_name
                            result["record_type"] = "Bank Transaction + Payment Entry"

                            # Link BT to PE using ERPNext's reconciliation pattern
                            result["reconciled"] = self._reconcile_bank_transaction_with_payment_entry(
                                bt_name, pe_name, payment_id=payment_id
                            )
                        else:
                            result["payment_entry"] = None
                    else:
                        result["payment_entry"] = None
                        result["record_type"] = record_type

            # Check if any record was created
            if record_name or bt_name or result.get("status") == "success":
                # Get linked Sales Invoices - check both Payment Entry references and member's unpaid invoices
                try:
                    sales_invoices = []

                    # If a Payment Entry was created, surface its allocated
                    # invoices. This covers BOTH partial processing (PE name in
                    # record_name) AND the Bank-Transaction-plus-invoice path,
                    # where the PE is created alongside the BT and its name lives
                    # in result["payment_entry"] (not record_name). Without the
                    # latter, a reconciled invoice that becomes fully paid drops
                    # out of the unpaid list below and is reported nowhere.
                    pe_for_references = record_name or result.get("payment_entry")
                    if pe_for_references:
                        pe_doc = frappe.get_doc("Payment Entry", pe_for_references)
                        for ref in pe_doc.get("references", []):
                            if ref.reference_doctype == "Sales Invoice":
                                sales_invoices.append(
                                    {
                                        "name": ref.reference_name,
                                        "allocated_amount": float(ref.allocated_amount),
                                        "linked": True,
                                    }
                                )

                    # Also show recent unpaid invoices for this member (helpful for Bank Transaction mode)
                    if member_name:
                        unpaid_invoices = frappe.get_all(
                            "Sales Invoice",
                            filters={
                                "member": member_name,
                                "docstatus": 1,
                                "status": ["in", ["Unpaid", "Overdue", "Partly Paid"]],
                            },
                            fields=["name", "posting_date", "grand_total", "outstanding_amount"],
                            order_by="posting_date desc",
                            limit=UNPAID_INVOICE_LOOKUP_LIMIT,
                        )

                        # Add unpaid invoices that aren't already in the linked list
                        linked_names = {inv["name"] for inv in sales_invoices}
                        for inv in unpaid_invoices:
                            if inv.name not in linked_names:
                                sales_invoices.append(
                                    {
                                        "name": inv.name,
                                        "amount": float(inv.grand_total),
                                        "outstanding": float(inv.outstanding_amount),
                                        "date": str(inv.posting_date),
                                        "linked": False,
                                    }
                                )

                    if sales_invoices:
                        result["sales_invoices"] = sales_invoices

                except frappe.QueryDeadlockError:
                    # 1213 only: the transaction (and the booking just written) is gone, so reporting
                    # success would be false. A 1205 keeps the booking intact; the list is
                    # informational and answering Mollie an error for a booked payment buys nothing.
                    raise
                except Exception as si_error:
                    frappe.log_error(
                        title="Sales Invoice Fetch Error",
                        message=f"Could not fetch Sales Invoice information: {si_error}",
                    )

                frappe.logger().info(
                    f"[Mollie] Successfully processed dues payment {payment_id} for member {member_name} "
                    f"(created {record_type}: {record_name})"
                )
            elif forward_payment_staff_cancelled(payment_id):
                # The writer refused (#2406): staff cancelled this payment's entry, the Error Log
                # row and the staff alert are already out. Not a failure: "error" would make the
                # webhook answer 5xx and Mollie retry a payment staff decided about, against the
                # ruling to acknowledge.
                result["status"] = "skipped"
                result["skipped_reason"] = "Payment Entry was cancelled by staff; not booked again"
            else:
                result["status"] = "error"
                result["error"] = f"Failed to create {record_type}"

        except NON_RESUMABLE_DB_ERRORS:
            # A deadlock (1213) / lock timeout (1205) is not a payment failure to report: the server
            # has already discarded the work, and execute_with_deadlock_retry (the caller in
            # batch_process_customer_payments) can only retry what it sees raised (#2983, #2700).
            raise
        except Exception as e:
            result["status"] = "error"
            result["error"] = str(e)
            frappe.log_error(
                title="Dues Payment Processing Error",
                message=f"Error processing dues payment {payment_id}: {e}",
            )

        return result

    def _match_open_dues_invoice(self, member_name: str, payment) -> Optional[str]:
        """The one open dues invoice this paid Mollie payment discharges, or None.

        Delegates to the shared invoice matcher (exact amount, coverage window, and a
        REFUSAL, logged to the Error Log, when several invoices fit equally well; #567).
        None means "leave it a Bank Transaction": the payment is booked, just not
        allocated, and staff reconcile it.
        """
        extractor = get_payment_data_extractor()
        match = find_matching_invoice(
            member_name=member_name,
            payment_date=extractor.extract_date(payment, field_name="paid_at"),
            payment_amount=extractor.extract_amount(payment),
            check_overlap=False,
        )
        return match.invoice_name

    COVERAGE_LESS_COMMENT_MARKER = "Not allocated automatically: open dues invoice without coverage dates"

    def _signal_coverage_less_open_invoices(self, member_name: str, payment, bt_name: str) -> None:
        """Make the intended "no coverage dates, no match" refusal visible (#2543).

        The matcher keys on the coverage dates, by ruling (no amount/member fallback), so an
        open dues invoice without them is never matched and the payment stays a Bank
        Transaction. Staff see an unexplained unallocated payment, so a Comment on that Bank
        Transaction (which Treasurers can read; Error Log is System-Manager-only) names the
        invoice(s). Only invoices whose amount equals the payment are named: those are the
        ones the matcher would have taken had they carried coverage dates, so the cause is
        stated, not guessed. Once per Bank Transaction: a redelivery adds nothing.
        """
        customer = frappe.db.get_value("Member", member_name, "customer")
        amount = flt(get_payment_data_extractor().extract_amount(payment))
        if not customer or not bt_name:
            return
        invoices = frappe.get_all(
            "Sales Invoice",
            filters={
                "customer": customer,
                "is_membership_invoice": 1,
                "docstatus": 1,
                "outstanding_amount": [">", 0],
                "grand_total": [
                    "between",
                    [amount - INVOICE_AMOUNT_TOLERANCE_EUR, amount + INVOICE_AMOUNT_TOLERANCE_EUR],
                ],
            },
            or_filters={
                "custom_coverage_start_date": ["is", "not set"],
                "custom_coverage_end_date": ["is", "not set"],
            },
            pluck="name",
            order_by="creation asc",
        )
        if not invoices or self._has_coverage_less_comment(bt_name):
            return
        frappe.get_doc("Bank Transaction", bt_name).add_comment(
            "Comment",
            f"{self.COVERAGE_LESS_COMMENT_MARKER}: {', '.join(invoices)} has the same amount as "
            f"this Mollie payment {getattr(payment, 'id', None)} but no coverage start/end date, "
            f"which automatic matching requires. Reconcile this transaction to the invoice by "
            f"hand, or fill in the invoice's coverage dates.",
        )

    def _has_coverage_less_comment(self, bt_name: str) -> bool:
        return bool(
            frappe.db.exists(
                "Comment",
                {
                    "reference_doctype": "Bank Transaction",
                    "reference_name": bt_name,
                    "comment_type": "Comment",
                    "content": ["like", f"%{self.COVERAGE_LESS_COMMENT_MARKER}%"],
                },
            )
        )

    def _relink_unlinked_bank_transaction(self, payment_id: str, pe_name: str, result: dict) -> None:
        """Retry a BT -> PE link that failed earlier for an already-booked payment.

        Acts only on a SUBMITTED Payment Entry and a SUBMITTED Bank Transaction of this
        payment that carry no link row between them; anything else is left alone (a
        cancelled or draft document is staff's or the retry path's business). Idempotent:
        a linked pair is not touched, so no second Payment Entry or link row appears.

        The Bank Transaction is resolved the way the creator resolves it, scoped to the
        Mollie bank account and company: ``reference_number`` is unique only per bank
        account, and an unscoped lookup can pick another account's newer row.

        Known behaviour: a Bank Transaction that staff deliberately unreconciled
        (ERPNext's ``unreconcile_transaction``) is linked again by a redelivery. Mollie
        rarely redelivers a settled payment, so the exposure is small; not changed here.
        """
        if frappe.db.get_value("Payment Entry", pe_name, "docstatus") != 1:
            return
        config = self.bank_tx_creator.get_mollie_bank_account_config()
        if config.get("error"):
            return
        bt = self.bank_tx_creator._find_matching_bank_transaction(
            payment_id, config["bank_account"], config["company"]
        )
        if not bt or bt.docstatus != 1:
            return
        bt_name = bt.name
        if frappe.db.exists("Bank Transaction Payments", {"parent": bt_name, "payment_entry": pe_name}):
            return
        result["bank_transaction"] = bt_name
        result["reconciled"] = self._reconcile_bank_transaction_with_payment_entry(
            bt_name, pe_name, payment_id=payment_id
        )

    def _reconcile_bank_transaction_with_payment_entry(
        self, bt_name: str, pe_name: str, payment_id: Optional[str] = None
    ) -> bool:
        """Link a Bank Transaction to a Payment Entry via ERPNext's reconciliation.

        Shared by the full-creation path (new BT + new PE) and partial processing
        (existing BT + new PE) so both leave the BT and PE reconciled. Returns
        True on success, False on failure. A failure is non-fatal for the webhook (the
        Payment Entry is already booked) but is written to the Error Log: the Bank
        Transaction then stays in the reconciliation pool next to booked cash, and
        frappe.logger() output is never read.
        """
        try:
            bt_doc = frappe.get_doc("Bank Transaction", bt_name)
            bt_doc.add_payment_entries([{"payment_doctype": "Payment Entry", "payment_name": pe_name}])
            bt_doc.validate_duplicate_references()
            bt_doc.allocate_payment_entries()
            bt_doc.update_allocated_amount()
            bt_doc.set_status()
            # Security: True only inside authorised_follow_on_steps (#1930), else None (the normal check)
            bt_doc.save(ignore_permissions=follow_on_ignore_permissions())
            frappe.logger().info(f"[Mollie] Reconciled BT {bt_name} with PE {pe_name}")
            return True
        except frappe.QueryDeadlockError:
            # 1213 only: the Payment Entry written just before is gone with the transaction (#2983).
            # A 1205 leaves it booked, so it keeps the logged reconciled=False answer below.
            raise
        except Exception as e:
            frappe.log_error(
                title="Mollie dues: Bank Transaction not linked to Payment Entry",
                message=(
                    f"Mollie payment {payment_id}: Payment Entry {pe_name} is booked but could not be "
                    f"linked to Bank Transaction {bt_name}; the Bank Transaction stays unreconciled "
                    f"and a redelivery will retry the link. Do not book it by hand again. Error: {e}\n\n"
                    f"{frappe.get_traceback()}"
                ),
            )
            return False

    def _create_payment_entry_for_dues(
        self,
        member_name: str,
        payment,
        invoice_name: Optional[str] = None,
        allow_invoice_creation: bool = True,
        require_invoice: bool = False,
    ) -> Optional[str]:
        """
        Create a Payment Entry for a membership dues payment from Mollie.

        Creates a payment entry, optionally allocated to a specific invoice.
        If invoice_name is provided, uses that invoice directly instead of
        doing a lookup via _get_or_create_historical_invoice.

        Args:
            member_name: Member document name
            payment: Mollie payment object
            invoice_name: Optional specific invoice to allocate to (skips lookup)
            allow_invoice_creation: If False, won't create invoices when none found.
                                   Used by orchestrator in discovery mode.
            require_invoice: If True, refuses to create an unallocated PE when NO INVOICE
                           WAS EVER IDENTIFIED. Used in recovery mode to prevent orphaned
                           PEs. Deliberately narrow: it does not cover the case where an
                           invoice was matched and a concurrent process consumed it while
                           this one was writing. That payment has already been taken, so
                           it is recorded unallocated rather than discarded - see the lost
                           race handler below.

        Returns:
            str: Payment Entry name if created, None otherwise
        """
        # Get member and validate customer exists
        member, customer = self._get_member_with_customer(member_name)

        # Get settings
        verenigingen_settings = frappe.get_single("Verenigingen Settings")

        # Extract payment data using centralized extractor
        extractor = get_payment_data_extractor()
        payment_id = extractor.extract_payment_id(payment)
        amount = extractor.extract_amount(payment)
        payment_date = extractor.extract_date(payment, field_name="paid_at")
        mode_of_payment = getattr(verenigingen_settings, "mode_of_payment", None) or "Mollie"

        # Idempotency check: ensure Payment Entry doesn't already exist for this payment
        idempotency_manager = get_unified_idempotency_manager()
        existing_pe = idempotency_manager.payment_entry_exists(payment_id)
        if existing_pe:
            frappe.logger().info(
                f"[Mollie] Payment Entry already exists for payment {payment_id}: {existing_pe}"
            )
            return existing_pe

        # Staff cancelled this payment's entry: do not book it again, staff decide (#2406).
        # None, not an exception: the webhook is acknowledged and Mollie stops retrying.
        if refuse_staff_cancelled_forward_payment(payment_id, amount, "the dues processor"):
            return None

        # Determine company - prioritize invoice's company if available
        # This prevents company/account mismatches
        company = None
        if invoice_name:
            company = frappe.db.get_value("Sales Invoice", invoice_name, "company")
        if not company:
            company = resolve_company()

        # Get currency after company is determined
        currency = extractor.extract_currency(payment, company)

        # Ensure fiscal year exists (auto-creates if needed for recovery processing)
        self._ensure_fiscal_year(payment_date, company, f"Payment Entry for {member_name}")

        # Get Mollie clearing account - must belong to same company
        mollie_config = get_mollie_config()
        mollie_clearing_account = mollie_config.get_clearing_account()

        # Validate clearing account belongs to the same company
        clearing_account_company = frappe.db.get_value("Account", mollie_clearing_account, "company")
        if clearing_account_company and clearing_account_company != company:
            # Try to find a compatible clearing account for this company. Look for
            # an account with "Mollie" in the name for this company.
            #
            # `frappe.get_all` with no `order_by` defaults to `creation DESC`, so
            # with more than one match the old code (`frappe.db.get_value`) silently
            # picked whichever account was created most recently, with no signal an
            # operator could see (#1451, the Mollie sibling of #1434's Ponto fix).
            # Refuse instead of guessing, and name the setting that resolves it - do
            # NOT fall through to the company default below either, which would
            # just be another arbitrary pick.
            #
            # `disabled: 0` excludes accounts that can never actually receive a
            # posting: ERPNext refuses to create GL entries against a disabled
            # Account at all (general_ledger.validate_disabled_accounts), so a
            # disabled `%Mollie%` account - e.g. an old clearing account left
            # behind after a re-configuration - is not a real candidate and must
            # not force a refusal that blocks the one genuinely usable match.
            compatible_accounts = frappe.get_all(
                "Account",
                filters={
                    "company": company,
                    "account_name": ["like", "%Mollie%"],
                    "is_group": 0,
                    "disabled": 0,
                },
                pluck="name",
            )
            if len(compatible_accounts) > 1:
                frappe.throw(
                    _(
                        "Multiple Mollie clearing accounts match '%Mollie%' for company {0}: {1}. "
                        "Mollie Settings.mollie_clearing_account is configured for a different "
                        "company ({2}); point it at the correct account for {0} before this "
                        "payment can be recorded."
                    ).format(company, ", ".join(compatible_accounts), clearing_account_company),
                    title=_("Ambiguous Mollie Clearing Account"),
                )
            compatible_account = compatible_accounts[0] if compatible_accounts else None
            if compatible_account:
                frappe.logger().info(
                    f"Using company-specific clearing account {compatible_account} instead of {mollie_clearing_account}"
                )
                mollie_clearing_account = compatible_account
            else:
                # Fall back to company's default bank account
                mollie_clearing_account = frappe.get_cached_value("Company", company, "default_bank_account")
                if not mollie_clearing_account:
                    frappe.throw(
                        f"No compatible Mollie clearing account found for company {company}. "
                        f"Configured account {mollie_config.get_clearing_account()} belongs to {clearing_account_company}."
                    )
                frappe.logger().warning(
                    f"Using company default bank account {mollie_clearing_account} as clearing account fallback"
                )

        # Use provided invoice_name if given, otherwise try to get or create one
        if invoice_name is None and allow_invoice_creation:
            invoice_name = self._get_or_create_historical_invoice(member_name, payment_date, amount)

        # Allocated case: delegate to PaymentEntryCreationService so this path shares
        # one payment-entry contract with ING, Ponto and the Mollie orphan path. The
        # service passes bank_account THROUGH to ERPNext (which derives paid_to and the
        # matching account currency together) and sets custom_remarks alongside the
        # remarks text, so the wording actually reaches the stored document.
        payment_entry = None
        if invoice_name:
            invoice_doc = frappe.get_doc("Sales Invoice", invoice_name)
            if invoice_doc.outstanding_amount > 0:
                allocation = min(amount, invoice_doc.outstanding_amount)
                try:
                    payment_entry = payment_entry_service.create_payment_entry_from_invoice(
                        invoice_name=invoice_name,
                        amount=Decimal(str(allocation)),
                        posting_date=payment_date,
                        reference_no=payment_id,
                        reference_date=payment_date,
                        mode_of_payment=mode_of_payment,
                        bank_account=mollie_clearing_account,
                        remarks=(
                            f"Membership dues payment via Mollie for {member.full_name} "
                            f"(awaiting settlement). Payment {payment_id}. "
                            f"Linked to invoice {invoice_name}"
                        ),
                        custom_fields={"custom_member": member_name},
                        # Record the whole payment. `allocation` still settles the
                        # invoice; any excess becomes an unallocated credit on the
                        # member's customer rather than being dropped. The Mollie
                        # clearing account must carry the full cash or it cannot
                        # reconcile against the Mollie settlement.
                        cash_received=Decimal(str(amount)),
                    )
                except Exception as e:
                    # Race: the invoice was paid by another process between the
                    # outstanding check above and the insert. The service submits
                    # internally, so this must wrap the whole call, not just an insert.
                    #
                    # This fallback does NOT honour require_invoice, and that is now a
                    # DECIDED distinction rather than the inconsistency it looks like.
                    # require_invoice gates INVENTING a payment for which no invoice was
                    # ever identified - the no-invoice path below, which returns None and
                    # asks for manual intervention. It does not gate this case, where an
                    # invoice WAS matched and a concurrent process consumed it in flight.
                    # The cash has already been taken; refusing to record it does not
                    # un-take it, it only removes the ledger's evidence that it arrived.
                    # So the payment is recorded unallocated against the customer, where
                    # Payment Reconciliation can apply it to whatever the member still
                    # owes.
                    #
                    # Detection is by STATE, not by error message. Both errors ERPNext
                    # raises here are wrapped in _(), so the English substring test this
                    # used to perform stopped matching under a Dutch site language and
                    # dropped a payment that had already been taken. Both messages mean
                    # the same thing - the invoice can no longer absorb this allocation -
                    # and the database answers that in any language.
                    from verenigingen.verenigingen_payments.utils.payment_allocation import (
                        invoice_cannot_absorb,
                        submitted_without_ledger_rows,
                    )

                    # ERPNext reads the open amount from the ledger, so it calls an invoice without ledger
                    # rows "already fully paid". Say what is wrong and what to do instead (#5016).
                    if isinstance(e, frappe.ValidationError) and submitted_without_ledger_rows(invoice_name):
                        raise frappe.ValidationError(
                            _(
                                "Sales Invoice {0} is submitted but has no ledger entries, so no payment can be "
                                "booked on it. Solve the cause (see the Error Log), then let an administrator "
                                "run repair_invoices_missing_gl_entries for this invoice (dry_run off) and "
                                "start the recovery again."
                            ).format(invoice_name)
                        ) from e

                    # Tested against `allocation`, NOT `amount`. The predicate is
                    # `outstanding < figure`, so handing it the full cash makes every
                    # overpayment satisfy it whether or not a race occurred - and any
                    # ValidationError raised for an unrelated reason (frozen account,
                    # closed period, the service's currency guard) would then be
                    # misread as a lost race and silently become an unallocated PE.
                    # `allocation` is what this attempt actually tried to book.
                    if isinstance(e, frappe.ValidationError) and invoice_cannot_absorb(
                        invoice_name, allocation
                    ):
                        frappe.logger().warning(
                            f"[Mollie] Invoice {invoice_name} was paid by another process during PE "
                            f"creation, creating unallocated PE instead. Original error: {e}"
                        )
                        payment_entry = self._create_unallocated_payment_entry(
                            customer=customer,
                            company=company,
                            clearing_account=mollie_clearing_account,
                            amount=amount,
                            payment_id=payment_id,
                            payment_date=payment_date,
                            mode_of_payment=mode_of_payment,
                            member_name=member_name,
                            remarks=(
                                f"Membership dues payment via Mollie for {member.full_name} "
                                f"(awaiting settlement). Payment {payment_id}. Invoice "
                                f"{invoice_name} was paid during processing. Manual "
                                f"reconciliation may be required."
                            ),
                        )
                    else:
                        raise
            else:
                frappe.logger().warning(
                    f"Invoice {invoice_name} has no outstanding amount ({invoice_doc.outstanding_amount}), "
                    f"creating unallocated PE"
                )
                invoice_name = None  # Fall through to unallocated PE creation

        # Fallback: Create unallocated PE if no valid invoice
        if payment_entry is None:
            # In recovery mode (require_invoice=True), don't create orphaned PEs
            if require_invoice:
                frappe.logger().warning(
                    f"[Mollie] Cannot create Payment Entry for {member_name}: no valid invoice available. "
                    f"Payment {payment_id} requires manual intervention to create/match invoice first."
                )
                return None

            payment_entry = self._create_unallocated_payment_entry(
                customer=customer,
                company=company,
                clearing_account=mollie_clearing_account,
                amount=amount,
                payment_id=payment_id,
                payment_date=payment_date,
                mode_of_payment=mode_of_payment,
                member_name=member_name,
                remarks=(
                    f"Membership dues payment via Mollie for {member.full_name} (awaiting settlement). "
                    f"Payment {payment_id}. Manual reconciliation may be required."
                ),
            )

        frappe.logger().info(
            f"[Mollie] Created Payment Entry {payment_entry.name} for member {member_name} "
            f"(amount: {currency} {amount}, payment: {payment_id})"
        )

        return payment_entry.name

    def _create_unallocated_payment_entry(
        self,
        *,
        customer: str,
        company: str,
        clearing_account: str,
        amount,
        payment_id: str,
        payment_date,
        mode_of_payment: str,
        member_name: str,
        remarks: str,
    ):
        """Build, insert and submit a Payment Entry with no invoice allocation.

        PaymentEntryCreationService deliberately cannot serve this: its contract is
        create_payment_entry_from_invoice, and there is no invoice here. Keeping the
        unallocated construction local rather than widening that service keeps the
        service's contract honest.

        This is one helper because the no-invoice path and the race-condition handler
        in _create_payment_entry_for_dues built the SAME document from the same receivable-account fallback, in two
        copies that had to be kept in step by hand.

        custom_remarks is set alongside remarks: Payment Entry.validate() calls
        set_remarks(), which rebuilds the field and returns early only when
        custom_remarks is truthy. Both copies assigned remarks alone, so the wording -
        including "Manual reconciliation may be required", the one signal telling an
        operator this entry needs attention - never reached the stored document.
        """
        payment_entry = frappe.get_doc(
            {
                "doctype": "Payment Entry",
                "payment_type": "Receive",
                "party_type": "Customer",
                "party": customer,
                "company": company,
                "paid_from": self._resolve_receivable_account(company),
                "paid_to": clearing_account,
                "paid_amount": amount,
                "received_amount": amount,
                "reference_no": payment_id,
                "reference_date": payment_date,
                "posting_date": payment_date,
                "mode_of_payment": mode_of_payment,
                "remarks": remarks,
                "custom_remarks": 1,
                "custom_member": member_name,
            }
        )
        # One unit: a failed submit must not leave a draft or a half-posted row holding
        # this payment's reference and idempotency key (#2406).
        # Security: True only inside authorised_follow_on_steps (#1930), else None (the normal check)
        payment_entry.flags.ignore_permissions = follow_on_ignore_permissions()
        insert_and_submit_atomically(payment_entry)
        return payment_entry

    @staticmethod
    def _resolve_receivable_account(company: str) -> str:
        """Receivable account for an unallocated dues PE.

        dues_payments_receivable_account lives on Verenigingen Payments Settings and
        falls back to the company default.
        """
        from verenigingen.utils.settings_utils import get_payments_settings

        customer_account = getattr(get_payments_settings(), "dues_payments_receivable_account", None)
        if not customer_account:
            customer_account = frappe.get_cached_value("Company", company, "default_receivable_account")
        if not customer_account:
            frappe.throw(_("Missing customer receivable account for company {0}").format(company))
        return customer_account

    def _create_bank_transaction_for_dues(self, member_name: str, payment) -> Optional[str]:
        """
        Create a Bank Transaction for a membership dues payment from Mollie.

        This creates an unreconciled bank transaction that can later be matched
        to Sales Invoices via the Bank Reconciliation Tool.

        Args:
            member_name: Member document name
            payment: Mollie payment object

        Returns:
            str: Bank Transaction name if created, None otherwise
        """
        # Get member and validate customer exists
        member, customer = self._get_member_with_customer(member_name)

        # Get bank account configuration using centralized helper
        config = self.bank_tx_creator.get_mollie_bank_account_config()

        if config.get("error"):
            frappe.throw(config["error"])

        bank_account = config["bank_account"]
        company = config["company"]

        # Extract payment data from Mollie
        payment_id = payment.id
        payment_description = getattr(payment, "description", None)

        # Build description with member context (start with payment description for title_field visibility)
        if payment_description:
            additional_description = f"{payment_id} | Member: {member.full_name}"
        else:
            additional_description = f"Mollie dues payment | {payment_id} | Member: {member.full_name}"

        # Use centralized PaymentDataExtractor for consistent extraction
        extractor = get_payment_data_extractor()
        payment_date = extractor.extract_date(payment, field_name="paid_at")
        amount = extractor.extract_amount(payment)
        currency = extractor.extract_currency(payment, company)

        # Build full description
        if payment_description:
            description = f"{payment_description} | {additional_description}"
        else:
            description = additional_description

        # Use centralized create() method with party fields and member link
        bank_transaction_name = self.bank_tx_creator.create(
            date=payment_date,
            bank_account=bank_account,
            company=company,
            deposit=amount,
            withdrawal=0.0,
            currency=currency,
            reference_number=payment_id,
            transaction_id=payment_id,
            description=description,
            party_type="Customer",
            party=customer,
            custom_member=member_name,
            # A Mollie payment id is issued by Mollie, unique by construction (#1349).
            **{SYSTEM_ISSUED_FIELDNAME: 1},
        )

        if bank_transaction_name:
            frappe.logger().info(
                f"[Mollie] Created Bank Transaction {bank_transaction_name} for member {member_name} "
                f"(amount: {currency} {amount}, payment: {payment_id}, status: Unreconciled)"
            )

        return bank_transaction_name

    def batch_process_customer_payments(
        self,
        customer_id: str,
        limit: int = BATCH_PAYMENT_LIMIT,
        only_unpaid: bool = False,
        create_payment_entry: bool = False,
    ) -> Dict[str, Any]:
        """
        Retrieve and process all payments for a Mollie customer.

        This is the main method for batch processing historical dues payments.

        Args:
            customer_id: Mollie customer ID
            limit: Maximum number of payments to retrieve
            only_unpaid: If True, only process payments not yet in Payment Entry
            create_payment_entry: If True, creates both Bank Transaction + Payment Entry (complete audit trail).
                                 If False, creates only Bank Transaction (for manual reconciliation later).

        Returns:
            dict: {
                "customer_id": str,
                "total_retrieved": int,
                "processed": int,
                "skipped": int,
                "errors": int,
                "results": List[dict]
            }
        """
        # Enforce maximum limit to prevent memory exhaustion
        if limit > BATCH_PAYMENT_LIMIT:
            raise ValueError(
                f"Limit cannot exceed {BATCH_PAYMENT_LIMIT}. "
                f"Requested: {limit}. Please use smaller batches to prevent memory issues."
            )

        batch_result = {
            "customer_id": customer_id,
            "total_retrieved": 0,
            "processed": 0,
            "skipped": 0,
            "errors": 0,
            "results": [],
        }

        try:
            # Retrieve all payments for customer
            customer_obj = self.mollie_client.sdk_client.customers.get(customer_id)
            payments = customer_obj.payments.list(limit=limit)

            batch_result["total_retrieved"] = len(payments)

            for payment in payments:
                # Process each payment with deadlock retry using centralized utility
                result = None

                def process_single_payment():
                    """Inner function for deadlock retry wrapper."""
                    nonlocal result
                    # Strategy 1: Bank Transaction only (default)
                    result = self.process_dues_payment(payment.id, payment, creation_mode="Bank Transaction")

                    # Strategy 2: If create_payment_entry requested, also create PE and link them
                    # IMPORTANT: PE creation is INSIDE the retry loop to handle deadlocks
                    # process_dues_payment already linked an allocated Payment Entry when it
                    # matched an invoice (#1803); linking a second row would double-count it.
                    if (
                        create_payment_entry
                        and result.get("status") == "success"
                        and result.get("bank_transaction")
                        and not result.get("payment_entry")
                    ):
                        member_name = result.get("member")
                        if member_name:
                            pe_name = self._create_payment_entry_for_dues(member_name, payment)
                            bt_name = result.get("bank_transaction")
                            bt_doc = frappe.get_doc("Bank Transaction", bt_name)
                            bt_doc.append(
                                "payment_entries",
                                {
                                    "payment_document": "Payment Entry",
                                    "payment_entry": pe_name,
                                    "allocated_amount": abs(bt_doc.unallocated_amount),
                                },
                            )
                            bt_doc.save()
                            result["payment_entry"] = pe_name
                            result["pe_creation_mode"] = "linked_to_bank_transaction"

                    return result

                try:
                    execute_with_deadlock_retry(
                        process_single_payment,
                        operation_name=f"process payment {payment.id}",
                        log_errors=False,  # We handle error logging below
                    )
                except Exception as e:
                    # Non-deadlock error or deadlock retries exhausted
                    result = {"payment_id": payment.id, "status": "error", "error": str(e)}
                    frappe.log_error(
                        title="Mollie Payment Processing Error",
                        message=f"Error processing {payment.id}: {e}",
                    )

                if result:
                    batch_result["results"].append(result)

                    if result["status"] == "success":
                        batch_result["processed"] += 1
                    elif result["status"] == "skipped" or result["status"] == "already_processed":
                        batch_result["skipped"] += 1
                    elif result["status"] == "error":
                        batch_result["errors"] += 1

            frappe.logger().info(
                f"[Mollie] Batch processing complete for customer {customer_id}: "
                f"{batch_result['processed']} processed, {batch_result['skipped']} skipped, {batch_result['errors']} errors"
            )

        except Exception as e:
            batch_result["error"] = str(e)
            frappe.log_error(
                title="Mollie Batch Processing Error",
                message=f"Error batch processing payments for customer {customer_id}: {e}",
            )

        return batch_result
