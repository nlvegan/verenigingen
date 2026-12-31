# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

"""
BulkInvoiceGenerationService - Bulk invoice generation for membership dues.

This service handles bulk invoice generation including:
- Calculating cutoff dates based on billing period configuration
- Finding eligible schedules for invoice generation
- Parallel processing for large batches
- Chunk processing for background jobs
- Payment history updates
- Coverage gap detection and reporting

Extracted from membership_dues_schedule.py to reduce controller size
and improve testability.

Architecture:
- StatefulService base class for transaction management
- Redis-based concurrency protection
- Parallel processing for large batches (>50 schedules)
"""

import re
import sys
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.services.billing.billing_constants import MAX_LOG_ERROR_LENGTH
from verenigingen.services.infrastructure.base_service import StatefulService
from verenigingen.utils.flag_restore import restored_flags
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, atomic_status_transition
from verenigingen.utils.validation_utilities import DocumentExistenceValidator
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

if TYPE_CHECKING:
    pass


@dataclass
class BulkGenerationResult:
    """Result of bulk invoice generation operation."""

    processed: int = 0
    generated: int = 0
    errors: List[str] = field(default_factory=list)
    invoices: List[Dict] = field(default_factory=list)
    payment_history_updates: int = 0
    filtered_members: Dict[str, List[Dict]] = field(default_factory=dict)
    total_filtered: int = 0
    cutoff_date: Optional[date] = None
    coverage_gaps: List[Dict] = field(default_factory=list)
    coverage_gap_count: int = 0
    rejection_reasons: Dict = field(default_factory=dict)
    parallel_mode: bool = False
    job_count: int = 0
    total_schedules: int = 0
    message: str = ""


@dataclass
class ChunkResult:
    """Result of processing a single chunk of invoices."""

    chunk_id: int = 0
    processed: int = 0
    generated: int = 0
    errors: List[str] = field(default_factory=list)
    invoices: List[Dict] = field(default_factory=list)
    members_to_update: Set[str] = field(default_factory=set)


@dataclass
class EligibilityDetails:
    """Detailed eligibility information for invoice generation."""

    eligible_schedules: List[str] = field(default_factory=list)
    filtered_members: Dict[str, List[Dict]] = field(default_factory=dict)
    total_filtered: int = 0
    summary: Dict[str, Any] = field(default_factory=dict)


class BulkInvoiceGenerationService(StatefulService):
    """
    Service for bulk generation of membership dues invoices.

    Handles:
    - Cutoff date calculation based on billing period settings
    - Eligible schedule identification with comprehensive filtering
    - Parallel processing for large batches
    - Chunk processing for background jobs
    - Payment history batch updates
    - Coverage gap detection and reporting

    Concurrency Protection:
    - Uses centralized advisory_lock helper (verenigingen.utils.db_advisory_lock)
    - Redis backend for distributed locking across workers (uses redis.lock.Lock)
    - Falls back to database advisory lock if Redis unavailable
    - Aborts with error if lock acquisition fails (prevents duplicate generation)

    Example:
        service = get_bulk_invoice_generation_service()
        result = service.generate_invoices(test_mode=False)
        print(f"Generated {result.generated} invoices")
    """

    # Lock name for bulk invoice generation (used by advisory_lock helper)
    LOCK_NAME = "verenigingen_bulk_invoice_generation"

    def __init__(self):
        super().__init__(service_name="BulkInvoiceGenerationService")

    def calculate_cutoff_date(self) -> date:
        """
        Calculate the cutoff date for invoice generation based on Verenigingen Settings.

        The cutoff date determines through which date invoices should provide coverage.
        Based on billing_cutoff_frequency setting: Monthly, Quarterly, or Yearly.

        Returns:
            date: The cutoff date through which invoices should provide coverage
        """
        settings = frappe.get_single("Verenigingen Settings")
        cutoff_frequency = getattr(settings, "billing_cutoff_frequency", "Monthly")

        today_date = getdate(today())

        if cutoff_frequency == "Monthly":
            return self._calculate_monthly_cutoff(today_date)
        elif cutoff_frequency == "Quarterly":
            return self._calculate_quarterly_cutoff(today_date, settings)
        elif cutoff_frequency == "Yearly":
            return self._calculate_yearly_cutoff(today_date, settings)

        # Fallback to end of current month
        return self._calculate_monthly_cutoff(today_date)

    def _calculate_monthly_cutoff(self, today_date: date) -> date:
        """Calculate end of current month."""
        if today_date.month == 12:
            next_month = today_date.replace(year=today_date.year + 1, month=1, day=1)
        else:
            next_month = today_date.replace(month=today_date.month + 1, day=1)
        return add_days(next_month, -1)

    def _calculate_quarterly_cutoff(self, today_date: date, settings) -> date:
        """Calculate end of current quarter based on book year."""
        book_year_start_month = getattr(settings, "book_year_start_month", 1)

        # Calculate which quarter we're in based on book year
        months_since_book_start = (today_date.month - book_year_start_month) % 12
        current_quarter = (months_since_book_start // 3) + 1

        # Calculate end of current quarter
        quarter_end_month = ((current_quarter * 3 - 1) + book_year_start_month - 1) % 12 + 1

        if quarter_end_month >= today_date.month:
            quarter_end_year = today_date.year
        else:
            quarter_end_year = today_date.year + 1

        # Get last day of quarter end month
        if quarter_end_month == 12:
            next_month = quarter_end_year + 1, 1
        else:
            next_month = quarter_end_year, quarter_end_month + 1

        quarter_end = today_date.replace(year=next_month[0], month=next_month[1], day=1)
        return add_days(quarter_end, -1)

    def _calculate_yearly_cutoff(self, today_date: date, settings) -> date:
        """Calculate end of current book year."""
        book_year_end_month = getattr(settings, "book_year_end_month", 12)
        book_year_end_day = getattr(settings, "book_year_end_day", 31)
        book_year_start_month = getattr(settings, "book_year_start_month", 1)

        if today_date.month >= book_year_start_month:
            book_year = today_date.year
        else:
            book_year = today_date.year - 1

        # Calculate book year end date
        # For fiscal years that span two calendar years (e.g., April-March),
        # the end year is the year after the book year started.
        # For standard calendar years (Jan-Dec), the end year is the same as book_year.
        if book_year_end_month < book_year_start_month:
            # Fiscal year spans two calendar years (e.g., April 2025 - March 2026)
            end_year = book_year + 1
        else:
            # Standard calendar year or fiscal year within same calendar year
            end_year = book_year

        try:
            return today_date.replace(year=end_year, month=book_year_end_month, day=book_year_end_day)
        except ValueError:
            # Invalid day (e.g., Feb 31) - use last day of month
            if book_year_end_month == 12:
                next_month = end_year + 1, 1
            else:
                next_month = end_year, book_year_end_month + 1
            last_day_of_month = today_date.replace(year=next_month[0], month=next_month[1], day=1)
            return add_days(last_day_of_month, -1)

    def get_eligible_schedules(
        self,
        cutoff_date: Optional[date] = None,
        test_mode: bool = False,
        include_details: bool = False,
    ) -> EligibilityDetails:
        """
        Find schedules eligible for invoice generation.

        Applies comprehensive filtering:
        - Active status
        - Auto-generate enabled
        - Valid member status
        - Test mode matching
        - Coverage gap analysis
        - Business logic validation

        Args:
            cutoff_date: Target date for coverage (defaults to calculated cutoff)
            test_mode: Whether to filter for test mode schedules only
            include_details: Whether to return detailed filtering information

        Returns:
            EligibilityDetails with eligible schedules and filtering breakdown
        """
        if not cutoff_date:
            cutoff_date = self.calculate_cutoff_date()

        # Initialize tracking structures
        eligible_schedules = []
        filtered_members = {
            "ineligible_status": [],
            "test_mode_mismatch": [],
            "gap_reset": [],
            "business_logic": [],
            "no_customer": [],
            "duplicate_coverage": [],
            "too_early": [],
            "already_covered": [],
        }

        # Get all active schedules with member status filtering at SQL level
        all_schedules = frappe.db.sql(
            """
            SELECT
                mds.name,
                mds.next_invoice_date,
                mds.test_mode,
                m.name as member_id,
                m.first_name,
                m.last_name,
                m.status as member_status,
                m.customer
            FROM `tabMembership Dues Schedule` mds
            INNER JOIN `tabMember` m ON m.name = mds.member
            WHERE mds.status = 'Active'
            AND mds.auto_generate = 1
            AND mds.is_template = 0
            AND mds.member IS NOT NULL
            AND m.name IS NOT NULL
            ORDER BY m.last_name, m.first_name
            """,
            as_dict=True,
        )

        # Filter by member status
        # NOTE: must match the canonical ineligible list used by EligibilityChecker
        # and billing_date_service ("Banned" is the real schema status; there is no
        # "Expelled" Member status, and "Quit" was previously duplicated).
        # NOTE: must match the canonical ineligible list used by EligibilityChecker
        # and billing_date_service ("Banned" is the real schema status; there is no
        # "Expelled" Member status, and "Quit" was previously duplicated).
        ineligible_statuses = ["Quit", "Banned", "Deceased"]
        eligible_for_processing = []

        for schedule_data in all_schedules:
            member_name = f"{schedule_data.first_name} {schedule_data.last_name}"

            if schedule_data.member_status in ineligible_statuses:
                filtered_members["ineligible_status"].append(
                    {
                        "member_id": schedule_data.member_id,
                        "member_name": member_name,
                        "reason": f"Member status: {schedule_data.member_status}",
                        "schedule": schedule_data.name,
                    }
                )
            else:
                eligible_for_processing.append(schedule_data)

        # Filter by test mode
        test_mode_eligible = []
        for schedule_data in eligible_for_processing:
            if test_mode and not schedule_data.test_mode:
                filtered_members["test_mode_mismatch"].append(
                    {
                        "member_id": schedule_data.member_id,
                        "member_name": f"{schedule_data.first_name} {schedule_data.last_name}",
                        "reason": "Test mode requested but schedule is not in test mode",
                        "schedule": schedule_data.name,
                    }
                )
            elif not test_mode and schedule_data.test_mode:
                filtered_members["test_mode_mismatch"].append(
                    {
                        "member_id": schedule_data.member_id,
                        "member_name": f"{schedule_data.first_name} {schedule_data.last_name}",
                        "reason": "Production mode requested but schedule is in test mode",
                        "schedule": schedule_data.name,
                    }
                )
            else:
                test_mode_eligible.append(schedule_data)

        # Business logic validation for each schedule
        for schedule_data in test_mode_eligible:
            try:
                schedule = frappe.get_doc("Membership Dues Schedule", schedule_data.name)
                member_name = f"{schedule_data.first_name} {schedule_data.last_name}"

                # Check if schedule needs invoice for cutoff period
                if not schedule.should_generate_for_cutoff_period(cutoff_date):
                    filtered_members["already_covered"].append(
                        {
                            "member_id": schedule_data.member_id,
                            "member_name": member_name,
                            "reason": f"Already has coverage through {cutoff_date}",
                            "schedule": schedule_data.name,
                        }
                    )
                    continue

                # The cutoff was checked: a draft's period counts as taken (#4023)
                schedule.flags.step_over_drafts = True

                # Run comprehensive eligibility checks
                can_generate_result = schedule.can_generate_invoice()

                if isinstance(can_generate_result, tuple):
                    can_generate, reason = can_generate_result
                    gap_reset = False
                else:
                    can_generate = can_generate_result.get("can_generate", False)
                    reason = can_generate_result.get("reason", "Unknown")
                    gap_reset = can_generate_result.get("gap_reset", False)

                if can_generate:
                    eligible_schedules.append(schedule_data.name)
                else:
                    member_info = {
                        "member_id": schedule_data.member_id,
                        "member_name": member_name,
                        "reason": reason,
                        "schedule": schedule_data.name,
                    }

                    # Smart categorization based on reason text
                    if gap_reset or "gap reset" in reason.lower():
                        filtered_members["gap_reset"].append(member_info)
                    elif "customer" in reason.lower():
                        filtered_members["no_customer"].append(member_info)
                    elif "overlap" in reason.lower() or "duplicate" in reason.lower():
                        filtered_members["duplicate_coverage"].append(member_info)
                    elif "too early" in reason.lower():
                        filtered_members["too_early"].append(member_info)
                    else:
                        filtered_members["business_logic"].append(member_info)

            except NON_RESUMABLE_DB_ERRORS:
                # #4598 (maintainer, 2026-12-22): this loop commits nothing per item, so a 1213 has
                # already thrown away the run's earlier work and a rollback here would add nothing.
                # Abort the run; recording it as one schedule's "business_logic" reason is wrong.
                raise
            except Exception as e:
                reraise_if_job_timeout(e)  # #2235: never turn an RQ job timeout into a result
                filtered_members["business_logic"].append(
                    {
                        "member_id": schedule_data.member_id,
                        "member_name": f"{schedule_data.first_name} {schedule_data.last_name}",
                        "reason": f"Error during validation: {str(e)}",
                        "schedule": schedule_data.name,
                    }
                )
                frappe.log_error(
                    f"Error validating schedule {schedule_data.name}: {str(e)}",
                    "Schedule Eligibility Check Error",
                )

        total_filtered = sum(len(filtered_members[cat]) for cat in filtered_members)

        return EligibilityDetails(
            eligible_schedules=eligible_schedules,
            filtered_members=filtered_members,
            total_filtered=total_filtered,
            summary={
                "total_schedules_checked": len(all_schedules),
                "eligible_count": len(eligible_schedules),
                "filtered_count": total_filtered,
                "filter_breakdown": {
                    category: len(members) for category, members in filtered_members.items()
                },
            },
        )

    def generate_invoices(self, test_mode: bool = False) -> BulkGenerationResult:
        """
        Generate membership dues invoices in bulk.

        Main entry point for bulk invoice generation. Handles:
        - Concurrency protection via advisory locks (Redis preferred, database fallback)
        - Accounting configuration validation
        - Parallel vs sequential processing decision
        - Payment history updates
        - Coverage gap detection

        Args:
            test_mode: Whether to run in test mode

        Returns:
            BulkGenerationResult with generation statistics and details
        """
        from verenigingen.utils.db_advisory_lock import (
            AdvisoryLockError,
            _is_redis_available,
            advisory_lock_with_backend,
        )

        result = BulkGenerationResult()

        # Get lock timeout from settings
        lock_timeout = frappe.db.get_single_value("Verenigingen Settings", "bulk_generation_timeout") or 3600

        # Determine backend: prefer Redis for distributed locking, fallback to database
        backend = "redis" if _is_redis_available() else "database"
        if backend == "database":
            self.logger.info("Redis unavailable, using database advisory lock")

        try:
            # Try to acquire lock with graceful handling
            with advisory_lock_with_backend(
                self.LOCK_NAME,
                timeout=0,  # Non-blocking: return immediately if lock unavailable
                backend=backend,
                ttl=lock_timeout,
                raise_on_timeout=False,
            ) as lock_acquired:
                if not lock_acquired:
                    result.errors.append("Another invoice generation process is already running")
                    return result

                return self._execute_invoice_generation(test_mode, result)

        except AdvisoryLockError as e:
            # Lock system error - do NOT proceed without protection to prevent duplicates
            self.logger.error(f"Lock system error: {str(e)}. Aborting to prevent duplicate generation.")
            result.errors.append(f"Lock system error: {str(e)}. Please retry or contact support.")
            return result

    def _execute_invoice_generation(
        self, test_mode: bool, result: BulkGenerationResult
    ) -> BulkGenerationResult:
        """
        Execute the actual invoice generation logic.

        Extracted to support both locked and unlocked execution paths.

        Args:
            test_mode: Whether to run in test mode
            result: BulkGenerationResult to populate

        Returns:
            BulkGenerationResult with generation statistics and details
        """
        # #2577: hand back the caller's value (or absence), not an unconditional delete
        with restored_flags("bulk_invoice_generation"):
            # Validate accounting configuration
            self._validate_accounting_configuration()

            # Set bulk processing flag
            frappe.flags.bulk_invoice_generation = True

            # Calculate cutoff date
            cutoff_date = self.calculate_cutoff_date()
            result.cutoff_date = cutoff_date

            # Get eligible schedules
            eligibility_result = self.get_eligible_schedules(
                cutoff_date=cutoff_date,
                test_mode=test_mode,
                include_details=True,
            )

            schedules = eligibility_result.eligible_schedules
            result.filtered_members = eligibility_result.filtered_members
            result.total_filtered = eligibility_result.total_filtered
            result.total_schedules = len(schedules)

            # Log filtering summary
            self.logger.info(
                f"Dues invoice generation: Checked {eligibility_result.summary['total_schedules_checked']} schedules, "
                f"found {len(schedules)} eligible, filtered {eligibility_result.total_filtered}"
            )

            # Decide between parallel and sequential processing
            total_schedules = len(schedules)
            use_parallel = total_schedules > 50 and not test_mode

            if use_parallel:
                return self._process_parallel(schedules, cutoff_date, test_mode, result)
            else:
                return self._process_sequential(schedules, cutoff_date, test_mode, result)

    def _validate_accounting_configuration(self):
        """Validate that accounting is properly configured before generating invoices."""
        from verenigingen.utils.settings_utils import resolve_company

        company = resolve_company()

        missing_configs = []
        company_doc = frappe.get_cached_doc("Company", company)

        configured_accounts = (
            ("round_off_account", "Round Off Account"),
            ("default_receivable_account", "Default Receivable Account"),
            ("default_income_account", "Default Income Account"),
        )
        for fieldname, label in configured_accounts:
            account = company_doc.get(fieldname)
            if not account:
                missing_configs.append(f"{company}: Missing {label}")
            elif not frappe.db.exists("Account", account):
                # Fail closed (#462 ruling): a dangling pointer must not pass the pre-flight and
                # fail later, or book nothing, once invoices are being generated.
                missing_configs.append(
                    frappe._("{0}: {1} '{2}' does not exist").format(company, label, account)
                )

        if missing_configs:
            error_msg = (
                "Cannot generate invoices: Accounting configuration incomplete.\n\n"
                + "Missing configurations:\n"
                + "\n".join(f"  - {config}" for config in missing_configs)
            )
            frappe.throw(error_msg, title="Accounting Configuration Required")

    def _process_parallel(
        self,
        schedules: List[str],
        cutoff_date: date,
        test_mode: bool,
        result: BulkGenerationResult,
    ) -> BulkGenerationResult:
        """Process schedules in parallel using background jobs."""
        total_schedules = len(schedules)
        num_workers = min(8, max(4, total_schedules // 100))
        chunk_size = (total_schedules + num_workers - 1) // num_workers

        self.logger.info(
            f"Using parallel processing: {total_schedules} schedules split into {num_workers} chunks"
        )

        # Split schedules into chunks
        chunks = []
        for i in range(0, total_schedules, chunk_size):
            chunks.append(schedules[i : i + chunk_size])

        # Enqueue background jobs
        job_ids = []
        failed_chunks = []
        for idx, chunk in enumerate(chunks, 1):
            try:
                job = frappe.enqueue(
                    "verenigingen.services.billing.bulk_invoice_generation_service.process_invoice_chunk",
                    queue="long",
                    timeout=1800,
                    now=False,
                    schedule_names=chunk,
                    chunk_id=idx,
                    total_chunks=len(chunks),
                    cutoff_date=cutoff_date,
                    test_mode=test_mode,
                )
                job_ids.append(job)
            except Exception as e:
                frappe.log_error(
                    f"Failed to enqueue invoice chunk {idx}/{len(chunks)}: {str(e)}",
                    "Bulk Invoice Enqueue Failed",
                )
                failed_chunks.append(idx)

        result.parallel_mode = True
        result.job_count = len(job_ids)
        result.message = f"Processing {total_schedules} invoices in {len(chunks)} parallel jobs."
        return result

    def _process_sequential(
        self,
        schedules: List[str],
        cutoff_date: date,
        test_mode: bool,
        result: BulkGenerationResult,
    ) -> BulkGenerationResult:
        """Process schedules sequentially."""
        self.logger.info(f"Using sequential processing for {len(schedules)} schedules")

        history_updated_members = set()
        successful_invoices = []

        for schedule_name in schedules:
            invoice_data = None
            try:
                schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)

                # Re-check the cutoff at execution time - see the same guard in
                # process_invoice_chunk. Cheap here (the doc is already fetched) and it
                # keeps the two processing modes behaving identically.
                if not schedule.should_generate_for_cutoff_period(cutoff_date):
                    continue

                result.processed += 1
                schedule.flags.step_over_drafts = True  # the cutoff was checked above (#4023)

                try:
                    # One savepoint per schedule (#4074, as #4017 does in invoice_management):
                    # this loop commits per schedule, so a failure after the draft insert
                    # must roll that draft back before the next commit can persist it.
                    with atomic_status_transition("bulk_dues_invoice"):
                        invoice = schedule.generate_invoice()
                    if invoice:
                        result.generated += 1
                        invoice_data = {
                            "schedule": schedule_name,
                            "member": schedule.member_name,
                            "member_id": schedule.member,
                            # Store the invoice NAME (string) as the canonical id used
                            # by bulk_update_payment_history -> _get_invoice_with_retry.
                            # Previously this stored the SalesInvoice doc object, which
                            # made frappe.get_doc("Sales Invoice", <doc>) fail and the
                            # payment-history/coverage entry was silently dropped.
                            "invoice": invoice.name,
                            # Keep the doc object too for coverage-gap detection, which
                            # needs the in-memory custom_coverage_end_date field.
                            "invoice_doc": invoice,
                        }
                        result.invoices.append(invoice_data)
                        successful_invoices.append(invoice_data)

                        schedule._clear_retry_tracking()
                    else:
                        error_msg = f"Schedule {schedule_name} returned None from generate_invoice()"
                        frappe.log_error(error_msg, "Invoice Generation Failed")
                        result.errors.append(error_msg)

                except NON_RESUMABLE_DB_ERRORS:
                    # 1213/1205: the transaction is gone or half-applied; handled below, once, for
                    # every step of the schedule (#4074, ruling #4598 2026-12-22).
                    raise

                except frappe.ValidationError as ve:
                    recovery_result = schedule._handle_invoice_generation_failure(str(ve))
                    error_msg = self._format_validation_error(schedule_name, ve, recovery_result)
                    result.errors.append(error_msg)

                except Exception as ge:
                    reraise_if_job_timeout(ge)  # #2235: never turn an RQ job timeout into a result
                    recovery_result = schedule._handle_invoice_generation_failure(str(ge))
                    error_msg = (
                        f"Schedule {schedule_name} unexpected error "
                        f"(retry {recovery_result['retry_count']}/3): {str(ge)[:100]}"
                    )
                    frappe.log_error(error_msg, "Invoice Generation Unexpected Error")
                    result.errors.append(f"ERROR: {error_msg}")

            except NON_RESUMABLE_DB_ERRORS as lock_error:
                # Maintainer ruling 2026-12-22 (#4598, as #4147/#4432): skip this schedule, roll
                # back, log, carry on. Replaces #4074's stop-the-run; the loop commits per schedule,
                # so the rollback discards only this schedule's uncommitted work.
                self._skip_schedule_after_lock_error(
                    schedule_name, lock_error, result, successful_invoices, invoice_data
                )
                continue

            except Exception as e:
                reraise_if_job_timeout(e)  # #2235: never turn an RQ job timeout into a result
                clean_error = self._clean_error_message(str(e))
                error_msg = f"Error processing {schedule_name}: {clean_error}"
                frappe.log_error(error_msg, "Membership Dues Generation")
                result.errors.append(error_msg)

            # #2446 item 3: the history entry belongs to the same unit as its invoice. The
            # invoice hook skips it under bulk_invoice_generation, so this is its only writer,
            # and run after the loop a job timeout lost it for every already-committed invoice.
            if invoice_data and invoice_data["member_id"]:
                try:
                    self._update_history_for_schedule(invoice_data, history_updated_members, result)
                except NON_RESUMABLE_DB_ERRORS as lock_error:
                    # The invoice is still uncommitted here, so it goes with the rollback (#4598).
                    self._skip_schedule_after_lock_error(
                        schedule_name, lock_error, result, successful_invoices, invoice_data
                    )
                    continue

            _commit_schedule_progress()

        # Commit changes
        frappe.db.commit()

        # Detect coverage gaps
        result.coverage_gaps, result.coverage_gap_count = self._detect_coverage_gaps(
            successful_invoices, cutoff_date
        )

        # Log blocked members summary
        self._log_blocked_members_summary()

        # Add rejection reasons
        if hasattr(frappe.local, "generation_rejections"):
            result.rejection_reasons = frappe.local.generation_rejections

        return result

    def _skip_schedule_after_lock_error(
        self, schedule_name, lock_error, result, successful_invoices, invoice_data
    ):
        """Roll back the schedule a 1213/1205 hit, log it AFTER the rollback, count it failed (#4598).

        The rollback comes first because the Error Log insert is itself a write on the transaction the
        error broke. A savepoint would not do: a 1213 destroys savepoints. ``invoice_data`` is set only
        when the fault came after the invoice was booked into the result (the history step): that
        invoice went with the rollback, so it is taken back out of the counts."""
        frappe.db.rollback()
        if invoice_data:
            result.generated -= 1
            result.invoices.remove(invoice_data)
            successful_invoices.remove(invoice_data)
        error_msg = f"Schedule {schedule_name} skipped after a database lock error: {str(lock_error)[:100]}"
        frappe.log_error(title="Invoice Generation Lock Error", message=error_msg)
        result.errors.append(f"ERROR: {error_msg}")

    def _update_history_for_schedule(self, invoice_data: Dict, updated_members: Set[str], result) -> None:
        """Write one schedule's payment history; count each member once, as the post-loop call did."""
        member_id = invoice_data["member_id"]
        try:
            updated = self.bulk_update_payment_history({member_id}, [invoice_data])
            if updated and member_id not in updated_members:
                updated_members.add(member_id)
                result.payment_history_updates += updated
        except NON_RESUMABLE_DB_ERRORS:
            # 1213/1205 after the invoice committed: the transaction is dead or half-applied.
            # Logging it and returning would let _commit_schedule_progress commit over it and
            # the loop run the next schedule (#4095, as #4074 does for generate_invoice).
            raise
        except Exception as e:
            reraise_if_job_timeout(e)  # #2235: never turn an RQ job timeout into a result
            error_msg = f"Error in bulk payment history update: {str(e)[:100]}"
            frappe.log_error(title="Bulk Payment History Update Error", message=error_msg)
            result.errors.append(error_msg)

    def _format_validation_error(self, schedule_name: str, error: Exception, recovery_result: Dict) -> str:
        """Format validation error message based on recovery action."""
        if recovery_result["action_taken"] == "date_advanced":
            return (
                f"ADVANCED: Schedule {schedule_name} validation failed, dates advanced: "
                f"{str(error)[:100]}. Retry count: {recovery_result['retry_count']}"
            )
        elif recovery_result["action_taken"] == "retry_tracked":
            return (
                f"RETRY {recovery_result['retry_count']}: Schedule {schedule_name} "
                f"validation failed (retry {recovery_result['retry_count']}/3): {str(error)[:100]}"
            )
        elif recovery_result["action_taken"] == "skipped":
            return (
                f"MANUAL REVIEW: Schedule {schedule_name} flagged for manual review "
                f"after {recovery_result['retry_count']} failures: {str(error)[:100]}"
            )
        return f"ERROR: {schedule_name}: {str(error)[:100]}"

    def _clean_error_message(self, error: str) -> str:
        """Clean error message to prevent HTML formatting cascade."""
        clean_error = re.sub(r"<[^<]+?>", "", error)  # Remove HTML tags
        clean_error = re.sub(r"Error Log [a-zA-Z0-9]+:", "", clean_error)
        return clean_error.strip()[:80]

    def _detect_coverage_gaps(self, successful_invoices: List[Dict], cutoff_date: date) -> tuple:
        """Detect members with coverage gaps after generation."""
        coverage_gaps = []

        for invoice_data in successful_invoices:
            try:
                # Prefer the in-memory doc object (invoice_doc); fall back to the
                # name-keyed "invoice" for callers that only provide the string.
                invoice = invoice_data.get("invoice_doc") or invoice_data["invoice"]
                if hasattr(invoice, "custom_coverage_end_date") and invoice.custom_coverage_end_date:
                    if invoice.custom_coverage_end_date < cutoff_date:
                        gap_days = (cutoff_date - invoice.custom_coverage_end_date).days
                        coverage_gaps.append(
                            {
                                "member": invoice_data["member_id"],
                                "schedule": invoice_data["schedule"],
                                "invoice": invoice.name,
                                "coverage_end": invoice.custom_coverage_end_date,
                                "cutoff_date": cutoff_date,
                                "gap_days": gap_days,
                            }
                        )
            except Exception as e:
                reraise_if_job_timeout(e)  # #2235: never turn an RQ job timeout into a result
                frappe.log_error(f"Error checking coverage gap: {str(e)}", "Coverage Gap Detection")

        if coverage_gaps:
            gap_count = len(coverage_gaps)
            max_gap_days = max(gap["gap_days"] for gap in coverage_gaps)
            frappe.log_error(
                f"Coverage Gap Alert: {gap_count} members still have coverage gaps.\n"
                f"Maximum gap: {max_gap_days} days",
                "Coverage Gaps After Bulk Generation",
            )

        return coverage_gaps, len(coverage_gaps)

    def _log_blocked_members_summary(self):
        """Generate aggregated report for members blocked from invoice generation."""
        if not hasattr(frappe.local, "blocked_members") or not frappe.local.blocked_members:
            return

        total_blocked = sum(len(members) for members in frappe.local.blocked_members.values())

        summary_lines = [
            f"Daily Invoice Generation - Blocked Members Summary ({total_blocked} members blocked)",
            "=" * 80,
        ]

        for status, members in frappe.local.blocked_members.items():
            summary_lines.append(f"\n{status.upper()} STATUS: {len(members)} members")
            for member_info in members[:10]:
                member_name = member_info.get("member_name", member_info["member"])
                summary_lines.append(f"  - {member_info['member']} ({member_name})")

            if len(members) > 10:
                summary_lines.append(f"  ... and {len(members) - 10} more {status} members")

        frappe.log_error("\n".join(summary_lines), "Daily Blocked Members Summary")
        frappe.local.blocked_members = {}

    def bulk_update_payment_history(self, member_names: Set[str], successful_invoices: List[Dict]) -> int:
        """
        Efficiently update payment history for multiple members after bulk invoice generation.

        Args:
            member_names: Set of member names that need payment history updates
            successful_invoices: List of invoice data dictionaries

        Returns:
            Number of members successfully updated
        """
        updated_count = 0

        for member_name in member_names:
            wrote_for_member = False
            try:
                if not DocumentExistenceValidator.check_document_exists("Member", member_name):
                    frappe.log_error(
                        f"Member {member_name} not found during bulk payment history update",
                        "Bulk Payment History Update",
                    )
                    continue

                member_invoices = [inv for inv in successful_invoices if inv.get("member_id") == member_name]

                if member_invoices:
                    member_doc = frappe.get_doc("Member", member_name)

                    for inv_data in member_invoices:
                        try:
                            from verenigingen.utils.member_financial_history_manager import (
                                get_payment_history_manager,
                            )

                            manager = get_payment_history_manager(member_doc)

                            def build_invoice_entry():
                                invoice = member_doc._get_invoice_with_retry(inv_data["invoice"])
                                if invoice and invoice.customer == member_doc.customer:
                                    return member_doc._build_payment_history_entry(invoice)
                                return None

                            manager.add_or_update_entry(inv_data["invoice"], build_invoice_entry, "invoice")
                        except NON_RESUMABLE_DB_ERRORS:
                            raise  # 1213/1205: not a per-invoice problem (#4095)
                        except Exception as inv_error:
                            reraise_if_job_timeout(inv_error)  # #2235: a job timeout must propagate
                            frappe.log_error(
                                f"Failed to add invoice {inv_data['invoice']} to payment history: {str(inv_error)}",
                                "Individual Invoice Payment History Update",
                            )

                    wrote_for_member = True

            except NON_RESUMABLE_DB_ERRORS:
                raise  # see the per-invoice handler above (#4095)
            except Exception as e:
                reraise_if_job_timeout(e)  # #2235: never turn an RQ job timeout into a result
                frappe.log_error(
                    f"Error updating payment history for member {member_name}: {str(e)}",
                    "Bulk Payment History Member Update",
                )

            if not wrote_for_member:
                continue

            # Per MEMBER, and the reason is locks, not durability (#411).
            #
            # add_or_update_entry locks the row it is about to rewrite -- a Member
            # row on this path -- on each call, and a row lock is held until the
            # transaction ends. The history manager's own commit used to release it
            # immediately; now that the manager correctly leaves the transaction
            # alone, committing once at the END of this loop would accumulate an
            # X-lock on every member in the batch and hold them all for the whole
            # run. (_get_invoice_with_retry no longer sleeps: a not-yet-visible
            # invoice enqueues a retry job.) A concurrent writer to
            # one of those members would wait and then take a 1205, which does NOT
            # roll back and leaves the victim running against a broken transaction.
            #
            # OUTSIDE the per-member handler above, deliberately. A commit that
            # raises is not a per-member problem: it is a deadlock (1213) or a lost
            # connection (2006), and in both the whole transaction is already gone.
            # Logging it and moving to the next member would let every later member
            # "succeed" against a discarded transaction -- the exact shape #408 was
            # filed about. Let it propagate and end the run.
            #
            # This is a scheduled job, not hook context, so committing here is ours
            # to do -- and it bounds the lock to one member.
            frappe.db.commit()
            updated_count += 1

        return updated_count

    def get_parallel_status(self) -> Dict:
        """
        Check the status of parallel invoice generation background jobs.

        Returns:
            Status information about queued and running jobs
        """
        from frappe.utils.background_jobs import get_jobs

        # get_jobs() returns a defaultdict keyed by SITE whose values are LISTS
        # of method strings (the default key="method"), i.e. {site: [method, ...]}.
        # It is NOT {job_id: {method: ...}}, so we must iterate the per-site lists
        # (calling .get() on a list element raised AttributeError previously).
        jobs = get_jobs(site=frappe.local.site, queue="long")

        invoice_jobs = []
        for site, methods in jobs.items():
            for method in methods:
                if "process_invoice_chunk" in str(method):
                    invoice_jobs.append({"site": site, "method": method})

        return {
            "total_jobs": len(invoice_jobs),
            "jobs": invoice_jobs,
            "message": f"Found {len(invoice_jobs)} invoice generation jobs in queue",
        }


def get_bulk_invoice_generation_service() -> BulkInvoiceGenerationService:
    """Get singleton instance of BulkInvoiceGenerationService."""
    return BulkInvoiceGenerationService()


# Module-level function for background job processing
def process_invoice_chunk(
    schedule_names: List[str],
    chunk_id: int,
    total_chunks: int,
    cutoff_date: date,
    test_mode: bool = False,
) -> ChunkResult:
    """
    Worker function to process a chunk of invoices in parallel.

    This function is called by background jobs for parallel processing.

    Args:
        schedule_names: List of schedule names to process in this chunk
        chunk_id: Identifier for this chunk (for logging)
        total_chunks: Total number of chunks being processed
        cutoff_date: Cutoff date for invoice generation
        test_mode: Whether to run in test mode

    Returns:
        ChunkResult with processed invoices, errors, and members to update
    """
    frappe.set_user("Administrator")

    result = ChunkResult(chunk_id=chunk_id)
    result.members_to_update = set()

    frappe.logger().info(f"Chunk {chunk_id}/{total_chunks}: Processing {len(schedule_names)} schedules")

    for schedule_name in schedule_names:
        try:
            schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)

            # Re-check the cutoff at EXECUTION time, not just in the eligibility
            # snapshot. Chunks are enqueued and the generation lock is released before
            # they run, so two overlapping runs (the scheduler plus an admin-triggered
            # run, which does not deduplicate its job) both see the same uncovered
            # schedules and both generate. Until eligibility also dropped
            # check_schedule_timing, that guard caught the stale snapshot at execution
            # time; nothing else does, because the duplicate detector probes the
            # sequential next period, which by construction never overlaps.
            if not schedule.should_generate_for_cutoff_period(cutoff_date):
                continue

            result.processed += 1
            schedule.flags.step_over_drafts = True  # the cutoff was checked above (#4023)

            try:
                # One savepoint per schedule (#4074): see _process_sequential.
                with atomic_status_transition("bulk_dues_invoice"):
                    invoice = schedule.generate_invoice()
                if invoice:
                    result.generated += 1
                    # NOTE: ChunkResult.invoices is hook-only metadata for this
                    # parallel worker; payment history is updated by the invoice's
                    # own on-submit hook, NOT via bulk_update_payment_history. Do
                    # NOT feed this dict to bulk_update_payment_history: it stores
                    # the SalesInvoice doc object under "invoice", and that path
                    # expects the invoice NAME (string) — see _process_sequential,
                    # which stores invoice.name + invoice_doc for that reason.
                    invoice_data = {
                        "schedule": schedule_name,
                        "member": schedule.member_name,
                        "member_id": schedule.member,
                        "invoice": invoice,
                    }
                    result.invoices.append(invoice_data)

                    if schedule.member:
                        result.members_to_update.add(schedule.member)

                    schedule._clear_retry_tracking()
                else:
                    error_msg = f"Schedule {schedule_name} returned None from generate_invoice()"
                    frappe.log_error(title=f"Chunk {chunk_id} Invoice Gen Failed", message=error_msg)
                    result.errors.append(error_msg)

            except NON_RESUMABLE_DB_ERRORS:
                raise  # 1213/1205: handled once, below, for every step of the schedule (#4598)

            except frappe.ValidationError as ve:
                recovery_result = schedule._handle_invoice_generation_failure(str(ve))
                error_msg = (
                    f"Schedule {schedule_name} validation failed "
                    f"(retry {recovery_result['retry_count']}/3): {str(ve)[:MAX_LOG_ERROR_LENGTH]}"
                )
                _safe_log_error(f"Chunk {chunk_id} Validation", schedule_name, ve)
                result.errors.append(error_msg)

            except Exception as e:
                reraise_if_job_timeout(e)  # #2235: never turn an RQ job timeout into a result
                error_msg = f"Unexpected error for {schedule_name}: {str(e)[:MAX_LOG_ERROR_LENGTH]}"
                _safe_log_error(f"Chunk {chunk_id} Error", schedule_name, e)
                result.errors.append(error_msg)

        except NON_RESUMABLE_DB_ERRORS as lock_error:
            # Maintainer ruling 2026-12-22 (#4598, as #4147/#4432): skip this schedule, roll back,
            # log, carry on. Replaces #4074's stop-the-chunk; the loop commits per schedule.
            _skip_chunk_schedule_after_lock_error(schedule_name, lock_error, result, chunk_id)
            continue

        except Exception as outer_e:
            reraise_if_job_timeout(outer_e)  # #2235: never turn an RQ job timeout into a result
            error_msg = f"Error loading schedule {schedule_name}: {str(outer_e)[:MAX_LOG_ERROR_LENGTH]}"
            _safe_log_error(f"Chunk {chunk_id} Load Error", schedule_name, outer_e)
            result.errors.append(error_msg)

        _commit_schedule_progress()

    frappe.db.commit()

    frappe.logger().info(
        f"Chunk {chunk_id}/{total_chunks} complete: {result.generated}/{result.processed} invoices generated"
    )

    return result


def _skip_chunk_schedule_after_lock_error(schedule_name, lock_error, result, chunk_id):
    """Roll back the schedule a 1213/1205 hit, log it AFTER the rollback, count it failed (#4598).

    Mirrors ``BulkInvoiceGenerationService._skip_schedule_after_lock_error``. ``result.invoices`` is only
    extended once ``generate_invoice`` returned, and the call after that (``_clear_retry_tracking``) can
    also fault, so the schedule's own entry is taken back out of the counts."""
    frappe.db.rollback()
    for invoice_data in [i for i in result.invoices if i["schedule"] == schedule_name]:
        result.invoices.remove(invoice_data)
        result.generated -= 1
    error_msg = f"Schedule {schedule_name} skipped after a database lock error: {str(lock_error)[:100]}"
    frappe.log_error(title=f"Chunk {chunk_id} Lock Error", message=error_msg)
    result.errors.append(error_msg)


def _commit_schedule_progress():
    """Commit what the schedule just processed (invoice and retry tracking) (#2359).

    Frappe's ``execute_job`` rolls back everything uncommitted when a job fails. Since #2235
    an RQ job timeout propagates, so a loop that commits only at its end loses every
    invoice built before the timeout, on every run, once a chunk outlasts the job timeout.
    Committing per schedule bounds the loss to the schedule in flight.

    Deliberately NOT in a ``finally``: on a timeout the in-flight schedule's half-built
    state must roll back, so the commit is reached only when the schedule's handlers have
    returned. Deliberately no retry tracking is written for the schedule a timeout lands
    on: the timeout fires wherever the clock happens to run out, so that schedule is
    usually innocent, and counting it would push it toward manual review. Progress is kept
    instead, so the next run resumes after the committed schedules.
    """
    frappe.db.commit()


def _safe_log_error(title: str, schedule_name: str, error: Exception):
    """Safely log an error with fallbacks."""
    try:
        frappe.log_error(
            title=title,
            message=f"Schedule: {schedule_name}\n\n{str(error)}\n\n{frappe.get_traceback()}",
        )
    except frappe.QueryDeadlockError:
        # #4598 (rule #4329): a 1213 rolled back the whole transaction. Falling back to the file
        # logger would let the loop run on and _commit_schedule_progress commit over the loss. A 1205
        # undoes only this Error Log insert, so it keeps the fallback below.
        raise
    except Exception:
        try:
            frappe.logger().error(f"{title} for {schedule_name}: {str(error)}")
        except Exception:
            print(f"CRITICAL: All logging failed for {schedule_name}", file=sys.stderr)
