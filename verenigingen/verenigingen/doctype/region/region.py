# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.utils import validate_email_address
from frappe.website.website_generator import WebsiteGenerator

from verenigingen.utils.postal_code_patterns import parse_comma_separated_postal_patterns
from verenigingen.utils.security.api_security_framework import OperationType, standard_api
from verenigingen.verenigingen.doctype.chapter.validators.postal_code_validator import PostalCodeValidator


class Region(WebsiteGenerator):
    """Region document for managing geographic regions"""

    def validate(self):
        """Validate region data"""
        self.validate_required_fields()
        self.validate_region_code()
        self.validate_coordinators()
        self.validate_postal_codes()
        self.validate_contact_info()
        self.validate_membership_fee_adjustment()

    def validate_required_fields(self):
        """Validate required fields"""
        if not self.region_name:
            frappe.throw(_("Region Name is required"))

        if not self.region_code:
            frappe.throw(_("Region Code is required"))

    def validate_region_code(self):
        """Validate region code format and uniqueness"""
        if self.region_code:
            # Ensure uppercase
            self.region_code = self.region_code.upper().strip()

            # Validate format (2-5 uppercase letters/numbers)
            if not re.match(r"^[A-Z0-9]{2,5}$", self.region_code):
                frappe.throw(_("Region Code must be 2-5 uppercase letters or numbers"))

            # Check uniqueness
            existing = frappe.db.get_value(
                "Region", {"region_code": self.region_code, "name": ["!=", self.name]}
            )
            if existing:
                frappe.throw(_("Region Code {0} already exists").format(self.region_code))

    def validate_coordinators(self):
        """Validate regional coordinators"""
        if self.regional_coordinator:
            if not frappe.db.exists("Member", self.regional_coordinator):
                frappe.throw(_("Regional Coordinator {0} does not exist").format(self.regional_coordinator))

            # Check if coordinator is active
            coordinator_status = frappe.db.get_value("Member", self.regional_coordinator, "status")
            if coordinator_status != "Active":
                frappe.msgprint(_("Warning: Regional Coordinator is not active"), indicator="orange")

        if self.backup_coordinator:
            if not frappe.db.exists("Member", self.backup_coordinator):
                frappe.throw(_("Backup Coordinator {0} does not exist").format(self.backup_coordinator))

            # Ensure backup coordinator is different from main coordinator
            if self.backup_coordinator == self.regional_coordinator:
                frappe.throw(_("Backup Coordinator cannot be the same as Regional Coordinator"))

    def validate_postal_codes(self):
        """Validate postal code patterns"""
        if self.postal_code_patterns:
            try:
                patterns = self.parse_postal_code_patterns()
                # Basic validation - ensure patterns are reasonable
                for pattern in patterns:
                    if len(pattern.strip()) < 1:
                        continue
                    # Allow patterns like: 1000-1999, 2*, 3000, etc.
                    if not re.match(r"^[\d\*\-\s]+$", pattern.strip()):
                        frappe.msgprint(
                            _("Postal code pattern '{0}' may not be valid").format(pattern),
                            indicator="orange",
                        )
            except Exception:
                frappe.msgprint(_("Error parsing postal code patterns"), indicator="orange")

    def validate_contact_info(self):
        """Validate contact information"""
        if self.regional_email:
            try:
                validate_email_address(self.regional_email)
            except Exception:
                frappe.throw(_("Invalid regional email address"))

        if self.website_url:
            # Basic URL validation
            if not (self.website_url.startswith("http://") or self.website_url.startswith("https://")):
                self.website_url = "https://" + self.website_url.lstrip("/")

    def validate_membership_fee_adjustment(self):
        """Validate membership fee adjustment"""
        if self.membership_fee_adjustment is not None:
            if self.membership_fee_adjustment < 0.1 or self.membership_fee_adjustment > 2.0:
                frappe.throw(_("Membership fee adjustment must be between 0.1 and 2.0"))

    def before_save(self):
        """Before save operations"""
        self.update_route()

    def update_route(self):
        """Update web route"""
        if self.region_name:
            self.route = f"regions/{self.scrub(self.region_name)}"

    def get_context(self, context):
        """Get context for web view"""
        # Handle both dict and object contexts
        if hasattr(context, "__dict__"):
            # Object context
            context.no_cache = 1
            context.show_sidebar = True
            context.chapters = self.get_region_chapters()
            context.stats = self.get_region_statistics()
        else:
            # Dict context
            context["no_cache"] = 1
            context["show_sidebar"] = True
            context["chapters"] = self.get_region_chapters()
            context["stats"] = self.get_region_statistics()

        # Get regional coordinator info
        if self.regional_coordinator:
            if hasattr(context, "__dict__"):
                context.coordinator = frappe.get_doc("Member", self.regional_coordinator)
            else:
                context["coordinator"] = frappe.get_doc("Member", self.regional_coordinator)

        return context

    def get_region_chapters(self):
        """Get all chapters in this region"""
        try:
            chapters = frappe.get_all(
                "Chapter",
                filters={"region": self.name},
                fields=["name", "chapter_head", "published", "introduction"],
                order_by="name",
            )
            return chapters
        except Exception as e:
            frappe.log_error(f"Error getting region chapters: {str(e)}")
            return []

    def get_region_statistics(self):
        """Get regional statistics"""
        try:
            stats = {}

            # Count chapters
            stats["total_chapters"] = frappe.db.count("Chapter", {"region": self.name})
            stats["published_chapters"] = frappe.db.count("Chapter", {"region": self.name, "published": 1})

            # Count members in region
            chapter_members = frappe.db.sql(
                """
                SELECT COUNT(DISTINCT cm.member) as member_count
                FROM `tabChapter Member` cm
                INNER JOIN `tabChapter` ch ON cm.parent = ch.name
                WHERE ch.region = %s AND cm.enabled = 1
            """,
                (self.name,),
                as_dict=True,
            )

            stats["total_members"] = chapter_members[0].member_count if chapter_members else 0

            return stats
        except Exception as e:
            frappe.log_error(f"Error getting region statistics: {str(e)}")
            return {}

    def parse_postal_code_patterns(self):
        """Parse postal code patterns into list"""
        return _parse_postal_code_patterns(self.postal_code_patterns)

    def matches_postal_code(self, postal_code):
        """Check if postal code matches this region's patterns"""
        return region_postal_code_matches(self.postal_code_patterns, postal_code)


# Utility functions


def _parse_postal_code_patterns(postal_code_patterns):
    """Parse a comma-separated postal code pattern string into a list.

    Mirrors ``Region.parse_postal_code_patterns()`` exactly (same helper,
    just callable without a loaded Document).
    """
    return parse_comma_separated_postal_patterns(postal_code_patterns)


def _postal_code_pattern_matches(postal_code, pattern):
    """Check if a normalised postal code matches a single pattern."""
    try:
        # Wildcard ranges (e.g., "1*-2*") must be tested before the bare
        # wildcard branch, which would read them as the prefix "1-2" (#3933)
        if _is_wildcard_range_pattern(pattern):
            return _wildcard_range_matches(postal_code, pattern)

        # Handle wildcard patterns (e.g., "3*" matches 3000-3999)
        if "*" in pattern:
            prefix = pattern.replace("*", "")
            return postal_code.startswith(prefix)

        # Handle range patterns (e.g., "1000-1999")
        if "-" in pattern:
            start, end = pattern.split("-", 1)
            start_num = int(start)
            end_num = int(end)
            # A numeric range matches only a numeric NL postcode (#4464, ruling on #4280)
            nl_part = _nl_numeric_part(postal_code)
            if nl_part is None:
                return False
            postal_num = int(nl_part[: len(start)])
            return start_num <= postal_num <= end_num

        # Handle exact match
        return postal_code.startswith(pattern)

    except (ValueError, IndexError):
        return False


def _nl_numeric_part(postal_code):
    """The 4 numeric digits of a valid NL postcode ("1234", "1234AB"), else None.

    Same definition as Chapter's ``PostalCodeValidator`` (its ``_NL_FULL_POSTAL_CODE``
    and ``_NL_NUMERIC_PART``), reused rather than copied (#4280, #4464). The caller has
    already stripped spaces, so "1234 AB" arrives as "1234AB".
    """
    code = postal_code.strip().upper()
    if PostalCodeValidator._NL_NUMERIC_PART.fullmatch(code):
        return code
    full = PostalCodeValidator._NL_FULL_POSTAL_CODE.match(code)
    return full.group(1) if full else None


def _is_wildcard_range_pattern(pattern):
    """True for "1*-2*": exactly one "-" and both bounds end in "*".

    Mirrors ``PostalCodeValidator._is_wildcard_range_pattern`` (that one is an
    instance method on a validator Region does not use; instantiating it here
    would also invite routing Region through Chapter's exact-match matcher,
    which is a product decision -- #3933).
    """
    if pattern.count("-") != 1:
        return False
    start, end = pattern.split("-")
    return start.strip().endswith("*") and end.strip().endswith("*")


def _wildcard_range_matches(postal_code, pattern):
    """Compare the code's leading digits against both bounds ("10*-19*").

    Mirrors ``PostalCodeValidator._matches_wildcard_range``.
    """
    start_wc, end_wc = pattern.split("-")
    start_base = start_wc.strip()[:-1]
    end_base = end_wc.strip()[:-1]
    if start_base.isdigit() and end_base.isdigit():
        # Numeric bases match only a numeric NL postcode, never by string (#4464)
        nl_part = _nl_numeric_part(postal_code)
        if nl_part is None:
            return False
        prefix = nl_part[: len(start_base)]
        if len(prefix) < len(start_base):
            return False
        return int(start_base) <= int(prefix) <= int(end_base)
    prefix = postal_code[: len(start_base)]
    if len(prefix) < len(start_base):
        return False
    return start_base <= prefix <= end_base


def region_postal_code_matches(postal_code_patterns, postal_code):
    """Test a postal code against a region's raw ``postal_code_patterns`` text.

    Mirrors ``Region.matches_postal_code()`` (which delegates to this same
    function), but works directly off the ``postal_code_patterns`` string --
    no Region Document needs to be loaded to answer the question.

    ``find_region_by_postal_code()`` previously called
    ``frappe.get_doc("Region", ...)`` per row purely to reach this check,
    after already fetching ``postal_code_patterns`` in bulk via
    ``frappe.get_all`` -- the same N+1 shape #923 fixed for the chapter
    equivalents (#845, #846). See #940.
    """
    if not postal_code_patterns or not postal_code:
        return False

    patterns = _parse_postal_code_patterns(postal_code_patterns)
    postal_code = postal_code.strip().replace(" ", "")  # Normalize

    for pattern in patterns:
        pattern = pattern.strip().replace(" ", "")

        if _postal_code_pattern_matches(postal_code, pattern):
            return True

    return False


@frappe.whitelist()
@standard_api(operation_type=OperationType.UTILITY)
def get_regions_for_dropdown():
    """Get regions for dropdown selection"""
    return frappe.get_all(
        "Region",
        filters={"is_active": 1},
        fields=["name", "region_name", "region_code"],
        order_by="region_name",
    )


@frappe.whitelist()
@standard_api(operation_type=OperationType.UTILITY)
def find_region_by_postal_code(postal_code):
    """Find region that matches postal code"""
    if not postal_code:
        return None

    regions = frappe.get_all("Region", filters={"is_active": 1}, fields=["name", "postal_code_patterns"])

    for region in regions:
        if region_postal_code_matches(region.postal_code_patterns, postal_code):
            return region.name

    return None


@frappe.whitelist()
@standard_api(operation_type=OperationType.UTILITY)
def get_regional_coordinator(region_name: str):
    """Get regional coordinator for a region"""
    if not region_name:
        return None

    coordinators = frappe.db.get_value(
        "Region", region_name, ["regional_coordinator", "backup_coordinator"], as_dict=True
    )
    if not coordinators:
        return None

    # Return a plain dict, not a frappe._dict. (The @standard_api response wrapper
    # is now hardened to guard on callable(result.to_dict) rather than hasattr, so a
    # frappe._dict would serialise correctly too — but returning a plain dict here is
    # explicit and keeps the endpoint independent of that wrapper detail.)
    return dict(coordinators)


@frappe.whitelist()
@standard_api(operation_type=OperationType.UTILITY)
def validate_postal_code_patterns(patterns):
    """Validate postal code patterns"""
    try:
        if not patterns:
            return {"valid": True}

        pattern_list = [p.strip() for p in patterns.split(",")]
        errors = []

        for pattern in pattern_list:
            if not pattern:
                continue

            # Basic validation
            if not re.match(r"^[\d\*\-\s]+$", pattern):
                errors.append(f"Invalid pattern: {pattern}")

            # Range validation
            if "-" in pattern and pattern.count("-") == 1:
                try:
                    start, end = pattern.split("-")
                    start_num = int(start.strip())
                    end_num = int(end.strip())
                    if start_num >= end_num:
                        errors.append(f"Invalid range: {pattern}")
                except ValueError:
                    errors.append(f"Invalid range format: {pattern}")

        return {"valid": len(errors) == 0, "errors": errors}

    except Exception as e:
        return {"valid": False, "errors": [str(e)]}
