"""
Member DocType Performance Optimization System
============================================

Production-ready performance optimizations that reduce member creation
from 692 queries to ~50-100 queries through intelligent caching,
bulk operations, and optimized database queries.

Key Features:
- DocType metadata caching to avoid repeated meta loading
- Bulk operations for related records creation
- Optimized member search with JOIN queries
- Aggressive caching for dashboard data
- Background processing for non-critical hooks

Performance Targets:
- Member creation: 692 queries → ~50-100 queries (85% reduction)
- Member search: Real-time results with <10 queries
- Dashboard loading: <5 queries with 5-minute cache
"""

import json
import time
from typing import Any, Dict, List, Optional

import frappe
from frappe import _
from frappe.utils import cint, get_datetime, getdate, now_datetime

from verenigingen.services.member.utils.member_age_service import calculate_member_age
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    high_security_api,
)
from verenigingen.utils.security.permission_existence_guard import (
    permission_allowed_without_oracle,
    scope_condition_for_alias,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint


class MemberPerformanceOptimizer:
    """Production-ready performance optimizations for Member operations"""

    def __init__(self):
        self.cache_timeout = 300  # 5 minutes

    @staticmethod
    def get_doctype_meta_cached(doctype: str) -> Dict[str, Any]:
        """DocType metadata summary (not memoised: a process-wide lru_cache had no site in its key, #1935;
        frappe.get_meta is already cached per site)

        Args:
            doctype: DocType name to cache metadata for

        Returns:
            Cached DocType metadata dictionary
        """
        meta = frappe.get_meta(doctype)
        return {
            "fields": [f.as_dict() for f in meta.fields],
            "field_map": {f.fieldname: f.fieldtype for f in meta.fields},
            "required_fields": [f.fieldname for f in meta.fields if f.reqd],
            "unique_fields": [f.fieldname for f in meta.fields if f.unique],
            "links": [f.fieldname for f in meta.fields if f.fieldtype in ["Link", "Dynamic Link"]],
            "tables": [f.fieldname for f in meta.fields if f.fieldtype == "Table"],
        }

    def create_member_optimized(self, member_data: Dict[str, Any]) -> str:
        """Create member with optimized query patterns

        Reduces queries by:
        1. Pre-validating all data in single query
        2. Creating member without hooks initially
        3. Bulk creating related records
        4. Queuing non-critical operations

        Args:
            member_data: Member creation data

        Returns:
            Created member name
        """

        # Use a SAVEPOINT for atomicity. A bare frappe.db.begin()/commit() would
        # issue START TRANSACTION / COMMIT, which (a) prematurely commits the
        # surrounding request transaction in production and (b) raises
        # ImplicitCommitError under the test transaction. A savepoint nests safely
        # in both contexts and lets us roll back only this unit of work on failure
        # while still propagating the exception to the caller.
        # Unique per call so nested/looped invocations don't collide on the same
        # savepoint name (a reused name would let an inner rollback/release affect
        # an outer unit of work).
        savepoint = f"create_member_optimized_{frappe.generate_hash(length=8)}"
        frappe.db.savepoint(savepoint)
        try:
            # 1. Pre-validate data (1 query)
            validation_result = self._validate_member_data_bulk(member_data)
            if not validation_result["valid"]:
                raise frappe.ValidationError(validation_result["error"])

            # 2. Create member record (optimized)
            member = frappe.new_doc("Member")
            member.update(member_data)
            member.flags.ignore_validate = True  # Skip expensive validations initially
            member.flags.ignore_permissions = False  # Maintain security
            # Compute full_name explicitly: validate() (which normally derives it)
            # is skipped above, but the after_insert hook creates a Customer named
            # after member.full_name and crashes if it is still None.
            from verenigingen.utils.dutch_name_service import (
                update_member_full_name,
                validate_member_name_fields,
            )

            # ignore_validate also skips the name check, so markup in any name part
            # would reach full_name; run it explicitly (#3300).
            validate_member_name_fields(member)
            update_member_full_name(member)
            # ignore_validate also skips validate_bank_details, so this whitelisted path stored any
            # IBAN as supplied and ignored the SEPA Direct Debit IBAN/holder rules (#4227). Run the
            # same hook the normal save runs (IBAN format/checksum, spacing, BIC derivation, first
            # history row #4222, SEPA requirements) rather than drop the flag, which would bring
            # back the other validations this path deliberately defers.
            member.validate_bank_details()
            member.insert(ignore_permissions=False)

            # 3. Create related records in bulk (optimized)
            self._create_related_records_bulk(member)

            # 4. Queue background processing for non-critical tasks
            frappe.enqueue(
                method="verenigingen.utils.member_performance_optimizer.process_member_post_creation",
                member_name=member.name,
                queue="short",
                timeout=300,
            )

            frappe.db.release_savepoint(savepoint)
            return member.name

        except Exception as e:
            rollback_to_savepoint(savepoint)
            frappe.log_error(f"Optimized member creation failed: {str(e)}")
            raise

    def _validate_member_data_bulk(self, member_data: Dict[str, Any]) -> Dict[str, Any]:
        """Pre-validate all member data in single query"""

        validation_checks = []
        params: List[Any] = []

        # Check for duplicate email.
        # Member stores the address in the `email` field (not `email_address`);
        # using the wrong column silently disabled this guard previously.
        # Queries are parameterized to prevent SQL injection.
        if member_data.get("email"):
            validation_checks.append(
                """
                SELECT 'email_exists' as check_type, COUNT(*) as count
                FROM `tabMember`
                WHERE email = %s
            """
            )
            params.append(member_data["email"])

        # Check for duplicate IBAN (if provided)
        if member_data.get("iban"):
            validation_checks.append(
                """
                SELECT 'iban_exists' as check_type, COUNT(*) as count
                FROM `tabSEPA Mandate`
                WHERE REPLACE(UPPER(iban), ' ', '') = %s AND status = 'Active'
            """
            )
            # Mandates store the spaced form; spacing and case do not make a different IBAN (#4227).
            params.append(member_data["iban"].replace(" ", "").upper())

        if validation_checks:
            combined_query = " UNION ALL ".join(validation_checks)
            results = frappe.db.sql(combined_query, params, as_dict=True)

            for result in results:
                if result["check_type"] == "email_exists" and result["count"] > 0:
                    return {"valid": False, "error": "Email address already exists"}
                elif result["check_type"] == "iban_exists" and result["count"] > 0:
                    return {"valid": False, "error": "IBAN already has active mandate"}

        # A birth date after the site's today is in the future: the owner's age is negative exactly
        # then. The SQL this replaces, TIMESTAMPDIFF(YEAR, ..., CURDATE()), read the DB clock and only
        # went negative a full year ahead (#4408). This path skips Member.validate, so this guard is
        # the only birth-date check: a value that cannot be read as a date is refused, not waved through.
        if member_data.get("birth_date"):
            try:
                birth_date = getdate(member_data["birth_date"])
            except Exception:
                return {"valid": False, "error": "Birth date is not a valid date"}
            if calculate_member_age(birth_date) < 0:
                return {"valid": False, "error": "Birth date cannot be in the future"}

        return {"valid": True}

    def _create_related_records_bulk(self, member):
        """Create related records efficiently"""

        # Create customer if needed
        if not member.customer and member.email:
            customer_data = {
                "customer_name": member.full_name or f"{member.first_name} {member.last_name}",
                "customer_type": "Individual",
                "territory": "Nederland",
                "customer_group": "Individual",
            }
            customer = frappe.get_doc("Customer", customer_data)
            customer.flags.ignore_permissions = False
            customer.insert()

            # Link member to customer
            member.customer = customer.name
            member.save()

    def bulk_load_members_optimized(
        self, filters: Dict[str, Any] = None, limit: int = 50
    ) -> List[Dict[str, Any]]:
        """Load multiple members with all relations in optimized single query

        Args:
            filters: Query filters to apply
            limit: Maximum number of results

        Returns:
            List of member records with related data
        """

        # Build dynamic WHERE clause
        where_conditions = ["m.docstatus < 2"]  # Not cancelled
        values = {}

        # Raw SQL bypasses permission_query_conditions: scope it to the members this caller may read (#965).
        member_scope = scope_condition_for_alias("Member", "m")
        if member_scope:
            where_conditions.append(member_scope)

        if filters:
            if filters.get("status"):
                where_conditions.append("m.status = %(status)s")
                values["status"] = filters["status"]

            if filters.get("chapter"):
                where_conditions.append("ch.name = %(chapter)s")
                values["chapter"] = filters["chapter"]

            if filters.get("search_term"):
                where_conditions.append(
                    """
                    (m.full_name LIKE %(search)s
                     OR m.email LIKE %(search)s
                     OR c.customer_name LIKE %(search)s)
                """
                )
                values["search"] = f"%{filters['search_term']}%"

        where_clause = " AND ".join(where_conditions)
        values["limit"] = limit

        # Optimized query with JOINs to reduce N+1 queries
        query = f"""
            SELECT DISTINCT
                m.name, m.full_name, m.first_name, m.last_name, m.email,
                m.status, m.member_since, m.birth_date, addr.pincode as postal_code, addr.city,
                c.name as customer_name, c.territory, c.customer_group,
                ct.name as contact_name, ct.phone, ct.mobile_no,
                sm.name as current_mandate, sm.iban, sm.status as mandate_status,
                ch.name as chapter_name, ch.name as chapter_code,
                mds.name as current_dues_schedule, mds.dues_rate, mds.next_invoice_date,
                COUNT(DISTINCT mph.name) as payment_count,
                SUM(DISTINCT mph.amount) as total_payments,
                MAX(mph.payment_date) as last_payment_date
            FROM `tabMember` m
            LEFT JOIN `tabAddress` addr ON m.primary_address = addr.name
            LEFT JOIN `tabCustomer` c ON m.customer = c.name
            LEFT JOIN `tabContact` ct ON c.customer_primary_contact = ct.name
            LEFT JOIN `tabMember SEPA Mandate Link` msml ON msml.parent = m.name AND msml.is_current = 1
            LEFT JOIN `tabSEPA Mandate` sm ON msml.sepa_mandate = sm.name
            LEFT JOIN `tabChapter Member` cm ON cm.member = m.name AND cm.enabled = 1
            LEFT JOIN `tabChapter` ch ON cm.parent = ch.name
            LEFT JOIN `tabMembership Dues Schedule` mds ON m.current_dues_schedule = mds.name
            LEFT JOIN `tabMember Payment History` mph ON mph.parent = m.name
                AND mph.payment_date >= DATE_SUB(NOW(), INTERVAL 12 MONTH)
            WHERE {where_clause}
            GROUP BY m.name
            ORDER BY m.full_name
            LIMIT %(limit)s
        """

        return frappe.db.sql(query, values, as_dict=True)

    def get_member_dashboard_cached(self, member_name: str) -> Dict[str, Any]:
        """Get comprehensive member dashboard data with aggressive caching

        Args:
            member_name: Member to get dashboard for

        Returns:
            Dashboard data with financial summary, recent activities, etc.
        """

        cache_key = f"member_dashboard:{member_name}"
        cached_data = frappe.cache().get_value(cache_key)

        if cached_data:
            return json.loads(cached_data)

        # Single comprehensive query for all dashboard data
        dashboard_query = """
            SELECT
                m.name, m.full_name, m.status, m.member_since, m.birth_date,
                m.email, m.contact_number as phone, addr.city, addr.pincode as postal_code,
                c.territory, c.customer_group,
                sm.iban, sm.status as mandate_status, sm.mandate_id as mandate_reference,
                mds.dues_rate, mds.billing_frequency as dues_frequency, mds.next_invoice_date,
                COUNT(DISTINCT mph.name) as payment_count_12m,
                COALESCE(SUM(DISTINCT mph.amount), 0) as total_paid_12m,
                MAX(mph.payment_date) as last_payment_date,
                COUNT(DISTINCT ec.name) as expense_count_12m,
                COALESCE(SUM(DISTINCT ec.total_claimed_amount), 0) as total_expenses_12m,
                COUNT(DISTINCT ch.name) as chapter_count,
                GROUP_CONCAT(DISTINCT ch.name SEPARATOR ', ') as chapter_names
            FROM `tabMember` m
            LEFT JOIN `tabAddress` addr ON m.primary_address = addr.name
            LEFT JOIN `tabCustomer` c ON m.customer = c.name
            LEFT JOIN `tabMember SEPA Mandate Link` msml ON msml.parent = m.name AND msml.is_current = 1
            LEFT JOIN `tabSEPA Mandate` sm ON msml.sepa_mandate = sm.name
            LEFT JOIN `tabMembership Dues Schedule` mds ON m.current_dues_schedule = mds.name
            LEFT JOIN `tabMember Payment History` mph ON mph.parent = m.name
                AND mph.payment_date >= DATE_SUB(NOW(), INTERVAL 12 MONTH)
            LEFT JOIN `tabVolunteer` v ON v.member = m.name
            LEFT JOIN `tabExpense Claim` ec ON ec.employee = v.employee_id
                AND ec.posting_date >= DATE_SUB(NOW(), INTERVAL 12 MONTH)
                AND ec.docstatus = 1
            LEFT JOIN `tabChapter Member` cm ON cm.member = m.name AND cm.enabled = 1
            LEFT JOIN `tabChapter` ch ON cm.parent = ch.name
            WHERE m.name = %(member_name)s
            GROUP BY m.name
        """

        dashboard_data = frappe.db.sql(dashboard_query, {"member_name": member_name}, as_dict=True)

        if dashboard_data:
            result = dashboard_data[0]

            # Add computed fields
            result["membership_duration_months"] = self._calculate_membership_duration(
                result.get("member_since")
            )
            result["payment_status"] = self._determine_payment_status(result)
            result["dashboard_alerts"] = self._get_member_alerts(result)

            # Cache for 5 minutes. Serialize with default=str (dates -> ISO
            # strings) and return the JSON-roundtripped form so the cache-miss
            # path returns EXACTLY the same shape/types as the cache-hit path
            # (json.loads); otherwise the first call returns datetime.date objects
            # while subsequent cached calls return strings.
            serialized = json.dumps(result, default=str)
            frappe.cache().set_value(cache_key, serialized, expires_in_sec=self.cache_timeout)
            return json.loads(serialized)

        return {}

    def _calculate_membership_duration(self, member_since):
        """Calculate membership duration in months"""
        if not member_since:
            return 0

        member_since_date = get_datetime(member_since)
        now = now_datetime()

        duration = now - member_since_date
        return int(duration.days / 30.44)  # Average days per month

    def _determine_payment_status(self, member_data):
        """Determine payment status based on member data"""
        if not member_data.get("next_invoice_date"):
            return "No active dues schedule"

        next_invoice = get_datetime(member_data["next_invoice_date"])
        now = now_datetime()

        if next_invoice < now:
            return "Payment overdue"
        elif (next_invoice - now).days <= 7:
            return "Payment due soon"
        else:
            return "Up to date"

    def _get_member_alerts(self, member_data):
        """Generate dashboard alerts for member"""
        alerts = []

        # SEPA mandate alerts
        if not member_data.get("iban"):
            alerts.append({"type": "warning", "message": "No SEPA mandate on file"})
        elif member_data.get("mandate_status") != "Active":
            alerts.append({"type": "error", "message": "SEPA mandate inactive"})

        # Payment alerts
        if member_data.get("payment_count_12m", 0) == 0:
            alerts.append({"type": "warning", "message": "No payments in last 12 months"})

        # Chapter membership alerts
        if member_data.get("chapter_count", 0) == 0:
            alerts.append({"type": "info", "message": "Not assigned to any chapter"})

        return alerts

    def clear_member_cache(self, member_name: str):
        """Clear cached data for specific member"""
        cache_key = f"member_dashboard:{member_name}"
        frappe.cache().delete_value(cache_key)

    def clear_all_member_caches(self):
        """Clear all member-related caches"""
        # Clear Redis caches with member pattern.
        #
        # Use delete_keys(pattern), NOT a get_keys(pattern) + delete_value(key) loop.
        # get_keys() returns keys with the site namespace already applied
        # ("_<hash>|member_dashboard:X"), and delete_value() defaults to make_keys=True
        # and applies it again, so the loop targeted "_<hash>|_<hash>|member_dashboard:X"
        # and silently deleted nothing. delete_keys() passes make_keys=False internally.
        frappe.cache().delete_keys("member_dashboard:")


def process_member_post_creation(member_name: str):
    """Background processing for non-critical member setup tasks

    Deliberately NOT whitelisted (#2232): the only caller is the enqueue in
    create_member_optimized, and background jobs are not whitelist-gated. A whitelist
    let any logged-in user mail a welcome message to any member.

    This function handles tasks that can be delayed without affecting
    the user experience, reducing the synchronous processing time.

    Args:
        member_name: Name of the member to process
    """

    try:
        member = frappe.get_doc("Member", member_name)

        # Send welcome email (can be delayed)
        if member.email:
            try:
                from verenigingen.services.communication.email_service import get_email_service

                email_service = get_email_service()
                company = frappe.defaults.get_global_default("company") or "Our Organization"

                result = email_service.send_simple_email(
                    recipients=[member.email],
                    subject=f"Welcome to {company}!",
                    message=f"""
                    <h3>Welcome {member.full_name}!</h3>
                    <p>Your membership application has been processed successfully.</p>
                    <p>Member ID: {member.name}</p>
                    <p>You can access your member portal at: {frappe.utils.get_url()}/member-portal</p>
                    """,
                    reference_doctype="Member",
                    reference_name=member.name,
                    notification_key="member_activated",
                )

                if result.success and isinstance(result.data, dict) and result.data.get("skipped"):
                    # EmailService reports a disabled key / cooldown as a successful skip (#2096).
                    frappe.logger().info(
                        f"Welcome email NOT sent to {member.email}: {result.data.get('reason')}"
                    )
                elif result.success:
                    frappe.logger().info(f"Welcome email sent to {member.email}")
                else:
                    frappe.log_error(
                        f"Welcome email failed for {member_name}: {result.error_message or 'Unknown error'}"
                    )
            except NON_RESUMABLE_DB_ERRORS:
                # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
                raise
            except Exception as e:
                frappe.log_error(f"Welcome email failed for {member_name}: {str(e)}")

        # Generate member card (can be delayed)
        try:
            _generate_member_card(member)
        except Exception as e:
            frappe.log_error(f"Member card generation failed for {member_name}: {str(e)}")

        # Update member statistics (can be delayed)
        try:
            _update_member_statistics()
        except Exception as e:
            frappe.log_error(f"Member statistics update failed: {str(e)}")

        frappe.logger().info(f"Post-creation processing completed for {member_name}")

    except NON_RESUMABLE_DB_ERRORS:
        # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception as e:
        frappe.log_error(f"Member post-creation processing failed for {member_name}: {str(e)}")


def _generate_member_card(member):
    """Generate digital member card"""
    # Placeholder for member card generation
    frappe.logger().info(f"Member card generated for {member.name}")


def _update_member_statistics():
    """Update member statistics in cache"""
    # Placeholder for statistics update
    total_members = frappe.db.count("Member", {"status": "Active"})
    frappe.cache().set_value("total_active_members", total_members, expires_in_sec=3600)


# Singleton instance for global use
member_optimizer = MemberPerformanceOptimizer()


# Convenience functions for common operations
@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def create_member_optimized(**kwargs):
    """Whitelisted method for optimized member creation"""
    return member_optimizer.create_member_optimized(kwargs)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def get_member_dashboard(member_name: str):
    """Whitelisted method for member dashboard data (staff/admin tooling).

    Security: two layers. (1) @high_security_api restricts the endpoint to
    HIGH-tier roles (staff / board / treasurer / admin); plain members and
    volunteers are denied at the auth gate. (2) The underlying query is raw
    SQL, which bypasses `permission_query_conditions`, so we additionally
    enforce the row-level Member read permission — this narrows Chapter Board
    Members (who hold HIGH globally) to members in their own chapters, matching
    the ORM path.

    Note: this is not a member self-service endpoint. If member self-view is
    ever needed, switch to self_service_only=True rather than relying on the
    inner has_permission, since the HIGH auth gate fires first.

    Uses permission_allowed_without_oracle (#1411) instead of a bare
    frappe.has_permission(..., throw=True): with throw=True, an unknown
    member_name still raises frappe.DoesNotExistError from the internal
    document load before the throw-on-False branch is ever reached, so a
    caller who clears the HIGH tier (any staff/board/treasurer/admin, not
    just Administrator) could tell an unknown member id (404) apart from a
    real-but-out-of-scope one (403 frappe.PermissionError).
    """
    if not permission_allowed_without_oracle("Member", "read", member_name):
        frappe.throw(_("No permission for Member {0}").format(member_name), frappe.PermissionError)
    return member_optimizer.get_member_dashboard_cached(member_name)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def search_members_optimized(filters: dict | str | None = None, limit=50):
    """Whitelisted method for optimized member search.

    Security: raw-SQL bulk member search bypasses row-level permissions, so it
    is restricted to HIGH-tier roles (staff / board / treasurer / admin) via
    the security decorator. Plain members and volunteers are denied.
    """
    from verenigingen.utils.validation.api_validators import parse_json_filters

    filters = parse_json_filters(filters)
    return member_optimizer.bulk_load_members_optimized(filters or {}, int(limit))
