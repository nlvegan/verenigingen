# verenigingen/verenigingen/doctype/chapter/validators/postal_codevalidator.py
import re
from typing import Dict, List, Optional

import frappe

from verenigingen.utils.postal_code_patterns import parse_comma_separated_postal_patterns
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

from .base_validator import BaseValidator, ValidationResult


class PostalCodeValidator(BaseValidator):
    """Validator for postal code patterns"""

    # Default validation patterns for different countries
    COUNTRY_PATTERNS = {
        "NL": r"^[1-9][0-9]{3}$",  # Netherlands: 1000-9999
        "BE": r"^[1-9][0-9]{3}$",  # Belgium: 1000-9999
        "DE": r"^[0-9]{5}$",  # Germany: 00000-99999
        "US": r"^[0-9]{5}$",  # USA: 00000-99999
        "UK": r"^[A-Z]{1,2}[0-9][0-9A-Z]?$",  # UK: A0, A00, AA0, AA00
        "FR": r"^[0-9]{5}$",  # France: 00000-99999
    }

    def __init__(self, chapter_doc=None, default_country="NL"):
        super().__init__(chapter_doc)
        self.default_country = default_country
        self._max_patterns = None

    @property
    def max_patterns(self) -> int:
        """Lazily read the max-postal-patterns setting.

        Only ``validate_postal_codes()`` needs this; loading it eagerly in
        ``__init__`` meant every match-only use of this validator (e.g. the
        bulk postal-code matching in #845/#846) paid for a
        "Verenigingen Settings" Document load (plus its 3 child tables) it
        never uses.
        """
        if self._max_patterns is None:
            self._max_patterns = self._get_setting("max_postal_patterns", 50)
        return self._max_patterns

    @max_patterns.setter
    def max_patterns(self, value: int) -> None:
        self._max_patterns = value

    def validate_postal_codes(self, postal_codes: str) -> ValidationResult:
        """Validate postal code patterns string"""
        result = self.create_result()

        if not postal_codes:
            return result

        # Parse patterns
        patterns = self._parse_postal_codes(postal_codes)

        # Check maximum number of patterns
        if len(patterns) > self.max_patterns:
            result.add_error(
                ("Maximum {0} postal code patterns allowed, found {1}").format(
                    self.max_patterns, len(patterns)
                )
            )
            return result

        # Validate each pattern
        valid_patterns = []
        for pattern in patterns:
            pattern_result = self.validate_single_pattern(pattern)
            if pattern_result.is_valid:
                valid_patterns.append(pattern)
            else:
                result.merge(pattern_result)

        # Store valid patterns for reference
        self.context["valid_patterns"] = valid_patterns
        self.context["invalid_patterns"] = [p for p in patterns if p not in valid_patterns]

        return result

    def validate_single_pattern(self, pattern: str) -> ValidationResult:
        """Validate a single postal code pattern"""
        result = self.create_result()

        if not pattern:
            result.add_error(("Empty postal code pattern"))
            return result

        pattern = pattern.strip().upper()

        # Check pattern type and validate accordingly
        # Wildcard ranges (e.g., "1*-9*") must be checked before plain ranges
        if self._is_wildcard_range_pattern(pattern):
            wildcard_range_result = self._validate_wildcard_range_pattern(pattern)
            result.merge(wildcard_range_result)
        elif self._is_range_pattern(pattern):
            range_result = self._validate_range_pattern(pattern)
            result.merge(range_result)
        elif self._is_wildcard_pattern(pattern):
            wildcard_result = self._validate_wildcard_pattern(pattern)
            result.merge(wildcard_result)
        else:
            # Simple postal code
            simple_result = self._validate_simple_postal_code(pattern)
            result.merge(simple_result)

        return result

    def _parse_postal_codes(self, postal_codes: str) -> List[str]:
        """Parse comma-separated postal codes into list"""
        return parse_comma_separated_postal_patterns(postal_codes)

    def _is_wildcard_range_pattern(self, pattern: str) -> bool:
        """Check if pattern is a range of wildcards (e.g., 1*-9*)"""
        if "-" not in pattern or pattern.count("-") != 1:
            return False
        parts = pattern.split("-")
        return parts[0].strip().endswith("*") and parts[1].strip().endswith("*")

    def _is_range_pattern(self, pattern: str) -> bool:
        """Check if pattern is a range (e.g., 1000-1099)"""
        return "-" in pattern and pattern.count("-") == 1

    def _is_wildcard_pattern(self, pattern: str) -> bool:
        """Check if pattern contains wildcards (e.g., 10)"""
        return "*" in pattern

    def _validate_range_pattern(self, pattern: str) -> ValidationResult:
        """Validate range pattern like 1000-1099"""
        result = self.create_result()

        parts = pattern.split("-")
        if len(parts) != 2:
            result.add_error(("Invalid range pattern: {0}").format(pattern))
            return result

        start, end = parts
        start = start.strip()
        end = end.strip()

        # Validate both parts are valid postal codes
        start_result = self._validate_simple_postal_code(start)
        end_result = self._validate_simple_postal_code(end)

        if not start_result.is_valid:
            result.add_error(("Invalid start of range: {0}").format(start))

        if not end_result.is_valid:
            result.add_error(("Invalid end of range: {0}").format(end))

        if start_result.is_valid and end_result.is_valid:
            # For numeric postal codes, ensure start <= end
            if start.isdigit() and end.isdigit():
                if int(start) > int(end):
                    result.add_error(
                        ("Range start {0} cannot be greater than range end {1}").format(start, end)
                    )

        return result

    def _validate_wildcard_range_pattern(self, pattern: str) -> ValidationResult:
        """Validate wildcard range pattern like 1*-9* (all postal codes from 1xxx to 9xxx)"""
        result = self.create_result()

        parts = pattern.split("-")
        if len(parts) != 2:
            result.add_error(("Invalid wildcard range pattern: {0}").format(pattern))
            return result

        start_wildcard = parts[0].strip()
        end_wildcard = parts[1].strip()

        # Validate each side as a wildcard pattern
        start_result = self._validate_wildcard_pattern(start_wildcard)
        end_result = self._validate_wildcard_pattern(end_wildcard)

        if not start_result.is_valid:
            result.add_error(("Invalid start of wildcard range: {0}").format(start_wildcard))
            return result

        if not end_result.is_valid:
            result.add_error(("Invalid end of wildcard range: {0}").format(end_wildcard))
            return result

        # Bases must be the same length for a meaningful range
        start_base = start_wildcard[:-1]
        end_base = end_wildcard[:-1]

        if len(start_base) != len(end_base):
            result.add_error(
                ("Wildcard range bases must be the same length: {0} vs {1}").format(
                    start_wildcard, end_wildcard
                )
            )
            return result

        # For numeric bases, ensure start <= end
        if start_base.isdigit() and end_base.isdigit():
            if int(start_base) > int(end_base):
                result.add_error(
                    ("Wildcard range start {0} cannot be greater than end {1}").format(
                        start_wildcard, end_wildcard
                    )
                )

        # Propagate warnings from individual wildcard validation
        result.warnings.extend(start_result.warnings)
        result.warnings.extend(end_result.warnings)

        return result

    def _validate_wildcard_pattern(self, pattern: str) -> ValidationResult:
        """Validate wildcard pattern like 10*"""
        result = self.create_result()

        # Check for valid wildcard usage
        if pattern.count("*") > 1:
            result.add_error(("Multiple wildcards not allowed: {0}").format(pattern))
            return result

        if not pattern.endswith("*"):
            result.add_error(("Wildcard must be at the end: {0}").format(pattern))
            return result

        # Validate the base part (without *)
        base = pattern[:-1]
        if not base:
            result.add_error(("Wildcard pattern must have a base: {0}").format(pattern))
            return result

        # Base should be alphanumeric
        if not re.match(r"^[A-Z0-9]+$", base):
            result.add_error(("Invalid base for wildcard pattern: {0}").format(base))
            return result

        # Check minimum base length
        min_base_length = 2
        if len(base) < min_base_length:
            result.add_warning(("Wildcard base '{0}' is very short, may match too many codes").format(base))

        return result

    def _validate_simple_postal_code(self, postal_code: str) -> ValidationResult:
        """Validate a simple postal code"""
        result = self.create_result()

        if not postal_code:
            result.add_error(("Empty postal code"))
            return result

        # Get validation pattern for country
        pattern = self._get_country_pattern(self.default_country)

        if pattern and not re.match(pattern, postal_code):
            result.add_error(
                ("Invalid postal code format for {0}: {1}").format(self.default_country, postal_code)
            )
        elif not pattern:
            # Fallback to basic alphanumeric validation
            if not re.match(r"^[A-Z0-9]+$", postal_code):
                result.add_error(("Postal code must be alphanumeric: {0}").format(postal_code))

        return result

    def _get_country_pattern(self, country_code: str) -> str:
        """Get regex pattern for country"""
        return self.COUNTRY_PATTERNS.get(country_code.upper())

    def test_postal_code_match(self, postal_code: str, patterns: List[str]) -> bool:
        """Test if a postal code matches any of the given patterns"""
        if not postal_code or not patterns:
            return False

        candidates = self._postal_code_candidates(postal_code)

        for pattern in patterns:
            pattern = pattern.strip().upper()
            if any(self._matches_pattern(candidate, pattern) for candidate in candidates):
                return True

        return False

    # Full Dutch postal code: 4 digits, optional whitespace, 2 letters ("1099AB", "3500 ab").
    # [^\S\r\n] is any Unicode whitespace except line breaks: a double space, tab or NBSP
    # (U+00A0) counts (#3934), an embedded newline does not; "6533  DW" exists in real address data.
    _NL_FULL_POSTAL_CODE = re.compile(r"^([1-9][0-9]{3})[^\S\r\n]*([A-Z]{2})$")

    # A numeric NL postcode part: exactly 4 digits, no leading zero (COUNTRY_PATTERNS["NL"]).
    _NL_NUMERIC_PART = re.compile(r"[1-9][0-9]{3}")

    def _postal_code_candidates(self, postal_code: str) -> List[str]:
        """Forms of ``postal_code`` to test against each pattern.

        Chapter patterns are written on the 4 numeric digits ("1000-1099", "10*"),
        but callers pass the full code. Compared as strings, "1099AB" lies past the
        upper bound of "1000-1099" (#3918). A full NL code is therefore also tried
        as its 4 digits (and compacted, so an exact "1234AB" pattern still matches
        "1234 AB"). The input as given is always tried first, so a 4-digit input,
        and any non-NL or malformed code (matched as before, never raising), behave
        exactly as they did.
        """
        postal_code = postal_code.strip().upper()
        candidates = [postal_code]
        full = self._NL_FULL_POSTAL_CODE.match(postal_code)
        if full:
            candidates.extend([full.group(1) + full.group(2), full.group(1)])
        return candidates

    def _matches_pattern(self, postal_code: str, pattern: str) -> bool:
        """Check if postal code matches a specific pattern"""
        if self._is_wildcard_range_pattern(pattern):
            return self._matches_wildcard_range(postal_code, pattern)
        elif self._is_range_pattern(pattern):
            return self._matches_range(postal_code, pattern)
        elif self._is_wildcard_pattern(pattern):
            return self._matches_wildcard(postal_code, pattern)
        else:
            return postal_code == pattern

    def _matches_range(self, postal_code: str, range_pattern: str) -> bool:
        """Check if postal code matches range pattern"""
        try:
            start, end = range_pattern.split("-")
            start = start.strip()
            end = end.strip()

            # A numeric range matches only a numeric NL postcode part; anything else
            # (malformed, non-NL) never matches it, with no string fallback (#4280)
            if start.isdigit() and end.isdigit():
                if not self._NL_NUMERIC_PART.fullmatch(postal_code):
                    return False
                return int(start) <= int(postal_code) <= int(end)

            # Non-numeric (or mixed, e.g. 1000-AZ99) bounds: string comparison (less precise).
            # Mixed bounds are unreachable via save: validate_single_pattern rejects them.
            return start <= postal_code <= end
        except (ValueError, AttributeError):
            return False

    def _matches_wildcard(self, postal_code: str, wildcard_pattern: str) -> bool:
        """Check if postal code matches wildcard pattern"""
        base = wildcard_pattern[:-1]  # Remove the *
        return postal_code.startswith(base)

    def _matches_wildcard_range(self, postal_code: str, wildcard_range_pattern: str) -> bool:
        """Check if postal code matches a wildcard range pattern like 1*-9*"""
        try:
            start_wc, end_wc = wildcard_range_pattern.split("-")
            start_base = start_wc.strip()[:-1]  # Remove *
            end_base = end_wc.strip()[:-1]  # Remove *
            base_len = len(start_base)

            # Extract the prefix of the postal code at the same length as the bases
            prefix = postal_code[:base_len]
            if len(prefix) < base_len:
                return False

            # Numeric bases match only a numeric NL postcode part, never by string (#4280)
            if start_base.isdigit() and end_base.isdigit():
                if not self._NL_NUMERIC_PART.fullmatch(postal_code):
                    return False
                return int(start_base) <= int(prefix) <= int(end_base)

            # For alphanumeric, use string comparison
            return start_base <= prefix <= end_base
        except (ValueError, AttributeError):
            return False

    def get_pattern_summary(self, postal_codes: str) -> Dict:
        """Get summary of postal code patterns"""
        if not postal_codes:
            return {"total_patterns": 0, "valid_patterns": [], "invalid_patterns": [], "pattern_types": {}}

        patterns = self._parse_postal_codes(postal_codes)
        valid_patterns = []
        invalid_patterns = []
        pattern_types = {"simple": 0, "range": 0, "wildcard": 0}

        for pattern in patterns:
            result = self.validate_single_pattern(pattern)
            if result.is_valid:
                valid_patterns.append(pattern)

                # Count pattern types
                if self._is_wildcard_range_pattern(pattern):
                    pattern_types["range"] += 1
                elif self._is_range_pattern(pattern):
                    pattern_types["range"] += 1
                elif self._is_wildcard_pattern(pattern):
                    pattern_types["wildcard"] += 1
                else:
                    pattern_types["simple"] += 1
            else:
                invalid_patterns.append(pattern)

        return {
            "total_patterns": len(patterns),
            "valid_patterns": valid_patterns,
            "invalid_patterns": invalid_patterns,
            "pattern_types": pattern_types,
            "coverage_estimate": self._estimate_coverage(valid_patterns),
        }

    def _estimate_coverage(self, patterns: List[str]) -> Dict:
        """Estimate how many postal codes are covered by patterns"""
        # This is a rough estimate
        coverage = {"exact": 0, "range": 0, "wildcard": 0}

        for pattern in patterns:
            if self._is_wildcard_range_pattern(pattern):
                try:
                    start_wc, end_wc = pattern.split("-")
                    start_base = start_wc.strip()[:-1]
                    end_base = end_wc.strip()[:-1]
                    if start_base.isdigit() and end_base.isdigit():
                        base_count = int(end_base) - int(start_base) + 1
                        codes_per_base = 10 ** (4 - len(start_base))
                        coverage["range"] += base_count * codes_per_base
                    else:
                        coverage["range"] += 100  # Rough estimate
                except Exception:
                    coverage["range"] += 100
            elif self._is_range_pattern(pattern):
                try:
                    start, end = pattern.split("-")
                    if start.isdigit() and end.isdigit():
                        coverage["range"] += int(end) - int(start) + 1
                    else:
                        coverage["range"] += 10  # Rough estimate
                except Exception:
                    coverage["range"] += 10
            elif self._is_wildcard_pattern(pattern):
                base = pattern[:-1]
                # Rough estimate based on base length
                if base.isdigit():
                    coverage["wildcard"] += 10 ** (4 - len(base))  # Assume 4-digit postal codes
                else:
                    coverage["wildcard"] += 100  # Rough estimate
            else:
                coverage["exact"] += 1

        return coverage

    def suggest_optimizations(self, postal_codes: str) -> List[str]:
        """Suggest optimizations for postal code patterns"""
        suggestions = []

        if not postal_codes:
            return suggestions

        patterns = self._parse_postal_codes(postal_codes)

        # Look for consecutive postal codes that could be ranges
        numeric_patterns = [p for p in patterns if p.isdigit()]
        numeric_patterns.sort()

        ranges = []
        current_range = [numeric_patterns[0]] if numeric_patterns else []

        for i in range(1, len(numeric_patterns)):
            prev = int(numeric_patterns[i - 1])
            curr = int(numeric_patterns[i])

            if curr == prev + 1:
                # Keep the full run of consecutive codes so the 3+ threshold
                # below reflects how many codes the range would replace.
                current_range.append(numeric_patterns[i])
            else:
                if len(current_range) > 1:
                    ranges.append(current_range)
                current_range = [numeric_patterns[i]]

        if len(current_range) > 1:
            ranges.append(current_range)

        for range_patterns in ranges:
            if len(range_patterns) >= 3:  # Only suggest if 3+ consecutive codes
                suggestions.append(
                    ("Consider using range {0}-{1} instead of individual codes {2}").format(
                        range_patterns[0], range_patterns[-1], ", ".join(range_patterns)
                    )
                )

        return suggestions

    def _get_setting(self, setting_name: str, default_value):
        """Get setting from Verenigingen Settings"""
        try:
            settings = frappe.get_single("Verenigingen Settings")
            return getattr(settings, setting_name, default_value)
        except NON_RESUMABLE_DB_ERRORS:
            # 1213/1205 leave no usable transaction; falling back would let the save
            # report success on state the server discarded (#2602).
            raise
        except Exception:
            return default_value


def chapter_postal_codes_match(
    postal_codes: str, postal_code: str, validator: Optional["PostalCodeValidator"] = None
) -> bool:
    """Test a postal code against a chapter's raw ``postal_codes`` text.

    Mirrors ``Chapter.matches_postal_code()`` (which delegates to this same
    ``PostalCodeValidator``), but works directly off the ``postal_codes``
    string -- no Chapter Document needs to be loaded to answer the question.

    Bulk callers that already fetched ``postal_codes`` via ``frappe.get_all``
    (e.g. matching a postal code against every published chapter) previously
    called ``frappe.get_doc("Chapter", ...)`` per row just to reach this
    check, an N+1 query fan-out on guest-reachable endpoints (#845, #846).
    Pass a shared ``validator`` when calling this in a loop to avoid
    re-instantiating ``PostalCodeValidator`` (and its settings lookup) per row.
    """
    if not postal_codes or not postal_code:
        return False

    validator = validator or PostalCodeValidator()
    patterns = validator._parse_postal_codes(postal_codes)
    return validator.test_postal_code_match(postal_code, patterns)
