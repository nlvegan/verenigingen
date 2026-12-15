"""
SEPA Mandate Identity Service

This service handles SEPA mandate identity generation and management.
Extracted from SEPA Mandate controller for better separation of concerns.
"""

import hashlib
import re
from typing import Optional

import frappe
from frappe import _
from frappe.utils import now_datetime

from verenigingen.utils.settings_utils import get_payments_settings
from verenigingen.utils.sql_like import escape_sql_like_wildcards
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


class SEPAMandateIdentityService:
    """Service for SEPA mandate identity generation and management"""

    def generate_mandate_id(self, mandate_doc=None, max_retries: int = 3) -> str:
        """
        THE allocator of `SEPA Mandate.mandate_id` (#4031): every writer that needs a
        new id calls this, none builds one itself. The id comes from the admin-configurable
        `sepa_mandate_naming_pattern`, and the counter is allocated under a per-family `tabSeries`
        row lock held until the caller's transaction ends (see
        `_lock_mandate_counter`), so two concurrent allocations cannot read the same counter.

        Args:
            mandate_doc: Optional mandate document for context
            max_retries: Maximum number of generation attempts (default: 3)

        Returns:
            Generated mandate ID

        Raises:
            frappe.ValidationError: If the configured ID cannot be generated (non-duplicate
                error or retries exhausted). There is no fallback to the default pattern.
        """
        last_error = None

        for attempt in range(max_retries):
            try:
                # Get the naming pattern and starting counter from settings
                settings = self._get_settings()
                naming_pattern = (
                    settings.sepa_mandate_naming_pattern
                    if settings.sepa_mandate_naming_pattern
                    else "MANDATE-.YY.-.MM.-.####"
                )
                # Handle invalid starting counter values by defaulting to 1
                starting_counter = 1
                if settings.sepa_mandate_starting_counter:
                    try:
                        starting_counter = int(settings.sepa_mandate_starting_counter)
                    except (ValueError, TypeError):
                        starting_counter = 1

                # Generate mandate_id with custom counter logic
                mandate_id = self._generate_mandate_id_with_counter(naming_pattern, starting_counter)

                # Verify uniqueness before returning (handles race condition)
                if self.ensure_mandate_uniqueness(mandate_id):
                    return mandate_id

                # ID already exists (race condition), retry
                frappe.logger().warning(
                    f"Mandate ID collision detected: {mandate_id}, retrying (attempt {attempt + 1}/{max_retries})"
                )
                continue

            except NON_RESUMABLE_DB_ERRORS:
                # 1213 rolls the whole transaction back and 1205 leaves a half-applied unit
                # of work: a second allocation would run on a fresh transaction while the
                # caller carries on without its earlier writes (#2711).
                raise

            except Exception as e:
                last_error = e
                error_str = str(e).lower()
                # Check if this is a duplicate key error (race condition at DB level)
                if "duplicate" in error_str or "unique" in error_str:
                    frappe.logger().warning(
                        f"Mandate ID duplicate key error, retrying (attempt {attempt + 1}/{max_retries})"
                    )
                    continue
                # For other errors, log and refuse
                break

        # All retries exhausted or non-recoverable error. #2627 (maintainer ruling
        # 2026-11-24): refuse rather than substitute the default pattern, because a
        # mandate id appears on pain.008 files and member documents and must be the
        # configured one. frappe.throw aborts the save, so no row is written.
        reason = str(last_error) if last_error else f"id collided on all {max_retries} attempts"
        frappe.log_error(
            title="SEPA Mandate ID Generation",
            message=f"Error in generate_mandate_id after {max_retries} attempts: {reason}",
        )
        frappe.throw(
            _(
                "Could not generate a SEPA mandate ID with the configured naming pattern. "
                "The mandate was not saved; please try again or contact an administrator."
            )
        )

    def _generate_mandate_id_with_counter(self, pattern: str, starting_counter: int) -> str:
        """
        Generate mandate_id with custom starting counter support.

        Args:
            pattern: Naming pattern with date and counter tokens
            starting_counter: Starting counter value

        Returns:
            Generated mandate ID with proper counter
        """
        # Replace date tokens
        now = now_datetime()
        result = pattern

        # Handle brace format {TOKEN}
        result = result.replace("{YYYY}", str(now.year))
        result = result.replace("{YY}", str(now.year)[-2:])
        result = result.replace("{MM}", f"{now.month:02d}")
        result = result.replace("{DD}", f"{now.day:02d}")

        # Handle complex patterns like "TEST.YYYY..MM..DD.####" with comprehensive regex
        # Pattern: .YYYY..MM..DD. should become -2024-09-18-
        result = re.sub(r"\.YYYY\.\.MM\.\.DD\.", f"-{now.year}-{now.month:02d}-{now.day:02d}-", result)
        result = re.sub(
            r"\.YY\.\.MM\.\.DD\.", f"-{str(now.year)[-2:]}-{now.month:02d}-{now.day:02d}-", result
        )

        # Handle other overlapping patterns
        result = re.sub(r"\.YYYY\.\.", f"-{now.year}-", result)
        result = re.sub(r"\.YY\.\.", f"-{str(now.year)[-2:]}-", result)
        result = re.sub(r"\.MM\.\.", f"-{now.month:02d}-", result)
        result = re.sub(r"\.DD\.\.", f"-{now.day:02d}-", result)

        # Handle remaining single-dot patterns
        result = re.sub(r"\.YYYY\.", str(now.year), result)
        result = re.sub(r"\.YY\.", str(now.year)[-2:], result)
        result = re.sub(r"\.MM\.", f"{now.month:02d}", result)
        result = re.sub(r"\.DD\.", f"{now.day:02d}", result)

        # Clean up any remaining dot-counter patterns like "-.####" to "-####"
        result = re.sub(r"-\.(#+)", r"-\1", result)

        # Find counter pattern (#### or .####)
        counter_pattern = re.search(r"(#+)", result)
        if counter_pattern:
            counter_digits = len(counter_pattern.group(1))

            # Check if we need to insert a dash before the counter
            # This handles cases like "{YYYY}{MM}{DD}####" -> "20240918-0001"
            counter_start = counter_pattern.start()
            if counter_start > 0 and result[counter_start - 1].isdigit():
                # Insert dash before counter if preceded by a digit
                result = result[:counter_start] + "-" + result[counter_start:]
                # Re-search for counter pattern after insertion
                counter_pattern = re.search(r"(#+)", result)

            prefix = result[: counter_pattern.start()]
            suffix = result[counter_pattern.end() :]
            self._lock_mandate_counter(prefix, suffix)
            highest = self._highest_allocated_counter(prefix, suffix)
            next_counter = starting_counter if highest is None else highest + 1

            # Format counter with proper padding
            counter_str = str(next_counter).zfill(counter_digits)

            # Replace counter pattern in result
            result = re.sub(r"(#+)", counter_str, result)

        return result

    def _lock_mandate_counter(self, prefix: str, suffix: str) -> None:
        """Serialise allocations of one id family until the caller's transaction ends.

        A `FOR UPDATE` read of `tabSEPA Mandate` alone does NOT serialise an EMPTY range
        (the first id of a month): gap and supremum locks do not conflict with each other,
        so both sessions read "none", return the same id, and collide at INSERT (1213 at
        REPEATABLE READ, 1062 at READ COMMITTED; measured, #4031 review). A row that always
        exists can be locked: one `tabSeries` row per id family, created with INSERT IGNORE
        and then locked FOR UPDATE. Frappe's own `getseries` is not used because its counter
        is independent of the ids already issued (it would restart at 1) and its first-use
        INSERT races; only the row-lock idea is borrowed, the counter stays the numeric max.
        """
        key = "sepa_mandate_id:" + hashlib.md5(f"{prefix}\0{suffix}".encode()).hexdigest()
        frappe.db.sql("INSERT IGNORE INTO `tabSeries` (`name`, `current`) VALUES (%s, 0)", (key,))
        frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = %s FOR UPDATE", (key,))

    def _highest_allocated_counter(self, prefix: str, suffix: str) -> Optional[int]:
        """Numeric max of the counters already used in this id family, or None.

        Runs after `_lock_mandate_counter`; `FOR UPDATE` makes the read see the latest committed
        row rather than this transaction's snapshot. Numeric, not string, order (`9999` sorts above `10000` as a string);
        LIKE wildcards in the admin's pattern are escaped (#1153).
        """
        fixed = len(prefix) + len(suffix)
        counter_sql = "SUBSTRING(mandate_id, %(start)s, CHAR_LENGTH(mandate_id) - %(fixed)s)"
        rows = frappe.db.sql(
            f"""
            SELECT MAX(CAST({counter_sql} AS UNSIGNED))
            FROM `tabSEPA Mandate`
            WHERE mandate_id LIKE %(like)s
                AND CHAR_LENGTH(mandate_id) > %(fixed)s
                AND {counter_sql} REGEXP '^[0-9]+$'
            FOR UPDATE
            """,
            {
                "start": len(prefix) + 1,
                "fixed": fixed,
                "like": escape_sql_like_wildcards(prefix) + "%" + escape_sql_like_wildcards(suffix),
            },
        )
        return int(rows[0][0]) if rows and rows[0][0] is not None else None

    def validate_mandate_reference(self, mandate_id: str) -> bool:
        """
        Validate mandate reference format and uniqueness.

        Args:
            mandate_id: Mandate ID to validate

        Returns:
            True if valid, False otherwise
        """
        if not mandate_id:
            return False

        # Check basic format (not empty, reasonable length)
        if len(mandate_id) < 3 or len(mandate_id) > 35:  # SEPA mandate ID limits
            return False

        # Check for invalid characters (SEPA allows alphanumeric and limited special chars)
        if not re.match(r"^[A-Za-z0-9\-._/]+$", mandate_id):
            return False

        return True

    def ensure_mandate_uniqueness(self, mandate_id: str, exclude_name: Optional[str] = None) -> bool:
        """
        Ensure mandate ID is unique in the system.

        Args:
            mandate_id: Mandate ID to check
            exclude_name: Optional mandate name to exclude from check

        Returns:
            True if unique, False if duplicate exists
        """
        filters = {"mandate_id": mandate_id}
        if exclude_name:
            filters["name"] = ["!=", exclude_name]

        existing = frappe.db.exists("SEPA Mandate", filters)
        return not existing

    def _get_settings(self):
        """Current Payments Settings, read fresh on every call.

        Deliberately NOT cached on this module-level singleton (#4352): per-process state is
        never invalidated when the settings are saved, and no hook can reach another worker's
        copy, so an edited naming pattern or starting counter was ignored by every process that
        had already minted an id. `generate_mandate_id` runs once per new mandate, not per row.
        """
        return get_payments_settings()


# Singleton instance for global use
sepa_mandate_identity_service = SEPAMandateIdentityService()
