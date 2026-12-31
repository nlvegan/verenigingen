# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

"""
ProgressiveDuesService - Progressive dues calculation for income-based contributions.

This service handles progressive sliding scale dues calculations including:
- Income-based multiplier calculation
- Configuration validation
- Suggested dues calculation based on income

Extracted from membership_dues_schedule.py to reduce controller size
and improve testability.

Architecture:
- StatelessService base class for consistent logging and error handling
- Pure calculation functions with no database side effects
"""

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

import frappe
from frappe.utils import flt

from verenigingen.services.infrastructure.base_service import StatelessService

if TYPE_CHECKING:
    from frappe.model.document import Document


# What a template row that predates the min/max fields (NULL) is read as; new rows carry the field
# default, which is the same pair.
DEFAULT_MIN_PERCENTAGE = 0.5
DEFAULT_MAX_PERCENTAGE = 1.0

# Months covered by one period, per Membership Dues Schedule billing_frequency. Weekly, Daily and
# Custom are deliberately absent (#2129): the income suggestion is a monthly percentage scaled to a
# whole number of months, so a frequency with no such number gets NO suggestion rather than being
# priced as some other frequency (it used to fall back to quarterly).
FREQUENCY_MONTHS = {
    "Monthly": 1,
    "Quarterly": 3,
    "Semi-Annual": 6,
    "Annual": 12,
    "Annually": 12,
}


class UnsupportedBillingFrequency(ValueError):
    """The billing frequency has no whole-month length, so no income suggestion can be priced."""


class InvalidProgressiveConfiguration(ValueError):
    """The template itself is unusable (reference income <= lower threshold): an admin error, not input."""


# Upper bound on a monthly income the suggestion will price. Far above any real net income, low enough
# that amount = income * pct * months stays a small finite number a browser can print (a guest can send
# "1e308"; "inf" and "nan" are refused as non-finite).
MAX_MONTHLY_INCOME = 1_000_000


def _to_cents(amount: float) -> float:
    """Round a suggested amount to cents; exactly half a cent goes up (#5008).

    ``toCents`` in public/js/contribution_calculator.js must give the same amount. The rule is fixed
    instead of the site's rounding method, which the page does not know. The first rounding removes
    the float error: 2500 * 0.285 / 100 is 7.124999999999999.
    """
    return flt(round(amount, 8), 2, "Commercial Rounding")


@dataclass
class IncomeSuggestion:
    """The suggested contribution for one monthly income on one dues template (#2129)."""

    percentage: float
    amount: float
    position: float
    months: int
    billing_frequency: str


@dataclass
class ProgressiveDuesResult:
    """Result of progressive dues calculation."""

    multiplier: float
    percentage: float
    suggested_dues: float
    base_dues: float


class ProgressiveDuesService(StatelessService):
    """
    Service for calculating progressive dues based on income.

    Implements a linear sliding scale formula where members pay
    proportionally based on their income relative to a reference point.

    Formula:
        multiplier = (income - lower_threshold) / (reference_income - lower_threshold)
        suggested_dues = base_dues * multiplier

    Example:
        service = get_progressive_dues_service()
        result = service.calculate_progressive_dues(
            schedule_doc, monthly_income=2500
        )
        print(f"Suggested dues: €{result.suggested_dues}")
    """

    def __init__(self):
        super().__init__(service_name="ProgressiveDuesService")

    def calculate_progressive_dues(
        self,
        schedule_doc: "Document",
        monthly_income: float,
        base_dues: Optional[float] = None,
    ) -> ProgressiveDuesResult:
        """
        Calculate suggested dues based on progressive sliding scale formula.

        The formula uses a linear scale between a lower threshold (0% multiplier)
        and a reference income (100% multiplier). Incomes above the reference
        result in multipliers above 1.0.

        Args:
            schedule_doc: The dues schedule document with progressive configuration
            monthly_income: Applicant's monthly net income
            base_dues: The standard dues rate (100% reference). If None, uses suggested_amount.

        Returns:
            ProgressiveDuesResult with multiplier, percentage, and calculated dues
        """
        reference_income = getattr(schedule_doc, "progressive_reference_income", None) or 0
        lower_threshold = getattr(schedule_doc, "progressive_lower_threshold", None) or 0

        if base_dues is None:
            base_dues = schedule_doc.suggested_amount or 0

        # Handle invalid configuration
        if reference_income <= lower_threshold:
            self.logger.warning(
                f"Invalid progressive configuration for {schedule_doc.name}: "
                f"reference_income ({reference_income}) <= lower_threshold ({lower_threshold})"
            )
            return ProgressiveDuesResult(
                multiplier=1.0,
                percentage=100,
                suggested_dues=base_dues,
                base_dues=base_dues,
            )

        # Calculate multiplier using linear sliding scale
        range_amount = reference_income - lower_threshold
        multiplier = (monthly_income - lower_threshold) / range_amount

        # Floor at 0 (no negative dues), no ceiling (higher earners pay more)
        multiplier = max(0, multiplier)

        suggested_dues = _to_cents(base_dues * multiplier)

        return ProgressiveDuesResult(
            multiplier=round(multiplier, 4),
            percentage=round(multiplier * 100, 1),
            suggested_dues=suggested_dues,
            base_dues=base_dues,
        )

    def calculate_income_suggestion(
        self,
        schedule_doc: "Document",
        monthly_income: float,
        billing_frequency: Optional[str] = None,
    ) -> IncomeSuggestion:
        """The ONE server rule for an income-based suggestion (#2129).

        Progressive: the percentage of monthly income runs linearly from
        ``progressive_min_percentage`` (income at or below the lower threshold) to
        ``progressive_max_percentage`` (income at or above the reference income). Percentage mode
        uses ``income_percentage`` flat. The monthly amount is scaled by the months in the period.

        Args:
            schedule_doc: the dues template
            monthly_income: applicant's monthly net income (must be > 0)
            billing_frequency: defaults to the template's own billing_frequency

        Raises:
            UnsupportedBillingFrequency: Weekly/Daily/Custom/unknown frequency
            ValueError: non-positive income or an unusable progressive configuration
        """
        income = float(monthly_income or 0)
        if not math.isfinite(income) or income <= 0 or income > MAX_MONTHLY_INCOME:
            raise ValueError(f"monthly income must be between 0 and {MAX_MONTHLY_INCOME}")

        frequency = billing_frequency or schedule_doc.billing_frequency
        months = FREQUENCY_MONTHS.get(frequency)
        if not months:
            raise UnsupportedBillingFrequency(f"No income suggestion for billing frequency {frequency!r}")

        if (getattr(schedule_doc, "income_calculation_type", None) or "Percentage") == "Progressive":
            percentage, position = self._progressive_percentage(schedule_doc, income)
        else:
            percentage, position = float(getattr(schedule_doc, "income_percentage", 0) or 0), 0.0

        return IncomeSuggestion(
            percentage=percentage,
            amount=_to_cents(income * percentage / 100 * months),
            position=position,
            months=months,
            billing_frequency=frequency,
        )

    def _progressive_percentage(self, schedule_doc: "Document", income: float) -> tuple:
        reference_income = float(getattr(schedule_doc, "progressive_reference_income", 0) or 0)
        lower_threshold = float(getattr(schedule_doc, "progressive_lower_threshold", 0) or 0)
        if reference_income <= lower_threshold:
            raise InvalidProgressiveConfiguration(
                "progressive reference income must exceed the lower threshold"
            )

        # `is None`, not `or`: 0 is a legitimate minimum. A NULL means the row predates the fields.
        low = getattr(schedule_doc, "progressive_min_percentage", None)
        high = getattr(schedule_doc, "progressive_max_percentage", None)
        low = DEFAULT_MIN_PERCENTAGE if low is None else float(low)
        high = DEFAULT_MAX_PERCENTAGE if high is None else float(high)

        ratio = (income - lower_threshold) / (reference_income - lower_threshold)
        clamped = min(1.0, max(0.0, ratio))
        return low + clamped * (high - low), round(clamped * 100, 2)

    def validate_progressive_configuration(self, schedule_doc: "Document") -> None:
        """
        Validate progressive contribution mode settings.

        Ensures that templates have complete progressive configuration
        with valid reference income and lower threshold values.

        Args:
            schedule_doc: The dues schedule document to validate

        Raises:
            frappe.ValidationError: If configuration is invalid
        """
        if schedule_doc.contribution_mode != "Income-Based":
            return

        # Only validate progressive fields when income_calculation_type is "Progressive"
        # Percentage mode doesn't use reference_income or lower_threshold
        income_calc_type = getattr(schedule_doc, "income_calculation_type", "Percentage")
        if income_calc_type != "Progressive":
            return

        reference_income = getattr(schedule_doc, "progressive_reference_income", None)
        lower_threshold = getattr(schedule_doc, "progressive_lower_threshold", None)

        # Templates must have complete progressive configuration
        if schedule_doc.is_template:
            if not reference_income or reference_income <= 0:
                frappe.throw(
                    "Progressive mode requires a Reference Income (median) to be set. "
                    "This is the national median income used as the 100% reference point."
                )

            if lower_threshold is None or lower_threshold < 0:
                frappe.throw(
                    "Progressive mode requires a Lower Income Threshold to be set. "
                    "This is the income level below which minimum dues apply."
                )

            if lower_threshold >= reference_income:
                frappe.throw(
                    f"Lower Income Threshold (€{lower_threshold:,.2f}) must be less than "
                    f"Reference Income (€{reference_income:,.2f})"
                )

            low = getattr(schedule_doc, "progressive_min_percentage", None)
            high = getattr(schedule_doc, "progressive_max_percentage", None)
            low = DEFAULT_MIN_PERCENTAGE if low is None else low
            high = DEFAULT_MAX_PERCENTAGE if high is None else high
            if low < 0 or low > high:
                frappe.throw(
                    f"Minimum percentage ({low}%) must be between 0 and the maximum percentage ({high}%)"
                )

    def get_income_bracket_description(
        self,
        schedule_doc: "Document",
        monthly_income: float,
    ) -> str:
        """
        Get a human-readable description of the income bracket.

        Useful for displaying to users during the contribution selection process.

        Args:
            schedule_doc: The dues schedule document with progressive configuration
            monthly_income: Applicant's monthly net income

        Returns:
            Description string (e.g., "Below minimum threshold", "At reference income")
        """
        reference_income = getattr(schedule_doc, "progressive_reference_income", None) or 0
        lower_threshold = getattr(schedule_doc, "progressive_lower_threshold", None) or 0

        if monthly_income <= lower_threshold:
            return "Below minimum threshold - minimum dues apply"
        elif monthly_income < reference_income * 0.75:
            return "Below average income - reduced dues"
        elif monthly_income <= reference_income * 1.25:
            return "Around average income - standard dues"
        else:
            return "Above average income - solidarity contribution"

    def calculate_dues_for_income_range(
        self,
        schedule_doc: "Document",
        income_min: float,
        income_max: float,
        steps: int = 10,
    ) -> list:
        """
        Calculate dues for a range of income values.

        Useful for generating tables or charts showing the sliding scale.

        Args:
            schedule_doc: The dues schedule document with progressive configuration
            income_min: Minimum income to calculate for
            income_max: Maximum income to calculate for
            steps: Number of data points to generate

        Returns:
            List of dicts with income, multiplier, and dues
        """
        results = []
        step_size = (income_max - income_min) / (steps - 1) if steps > 1 else 0

        for i in range(steps):
            income = income_min + (step_size * i)
            calc_result = self.calculate_progressive_dues(schedule_doc, income)
            results.append(
                {
                    "income": round(income, 2),
                    "multiplier": calc_result.multiplier,
                    "percentage": calc_result.percentage,
                    "suggested_dues": calc_result.suggested_dues,
                }
            )

        return results


def get_progressive_dues_service() -> ProgressiveDuesService:
    """Get singleton instance of ProgressiveDuesService."""
    return ProgressiveDuesService()
