"""
CSV Data Transformers

Pure functions for cleaning, validating, and transforming CSV data during import.
Extracted from MijnroodCSVImport to improve testability and reusability.

All functions are stateless and have no side effects (except logging).
"""

import re
from typing import Any, Optional, Tuple

import frappe
from frappe import _
from frappe.utils import cstr, flt, getdate


def clean_value(value: str, field_type: str) -> Any:
    """
    Clean and convert values based on field type.

    Args:
        value: Raw string value from CSV
        field_type: Type of field (e.g., 'email', 'contact_number', 'birth_date')

    Returns:
        Cleaned and converted value appropriate for the field type

    Raises:
        frappe.ValidationError: If value contains dangerous content or is too long
    """
    if not value or value.strip() == "":
        return None

    value = value.strip()

    # Handle common "no data" indicators - convert to None
    if value in ["-", "N/A", "n/a", "N.A.", "n.a.", "NULL", "null", "UNKNOWN", "unknown", "?"]:
        return None

    # SECURITY: Prevent CSV injection attacks - reject dangerous content
    # Allow phone numbers with + prefix (e.g., +31), but block formula injections
    is_phone_number = field_type == "contact_number" and value.startswith("+") and value[1:2].isdigit()

    if not is_phone_number and (
        value.startswith(("=", "@", "\t", "\r"))
        or (value.startswith(("-", "+")) and not value[1:2].isdigit())
    ):
        frappe.throw(
            _(
                "Security: Field contains potentially dangerous content that could be interpreted as formula: {0}"
            ).format(value[:50])
        )

    # SECURITY: Limit field length to prevent memory issues
    if len(value) > 2000:  # Reasonable limit for most fields
        frappe.throw(_("Field value too long (max 2000 characters): {0}").format(value[:50] + "..."))

    # Date fields
    if field_type in ["birth_date", "member_since"]:
        return parse_date(value)

    # Currency fields
    elif field_type in ["dues_rate"]:
        return flt(re.sub(r"[^\d.,]", "", value).replace(",", "."))

    # Boolean fields
    elif field_type in ["privacy_accepted"]:
        return value.lower() in ["ja", "yes", "1", "true", "waar"]

    # IBAN cleaning
    elif field_type == "iban":
        return re.sub(r"\s+", "", value.upper())

    # Email cleaning
    elif field_type == "email":
        return value.lower()

    # Phone number cleaning
    elif field_type == "contact_number":
        return read_phone_cell(value)[0]

    # Country code conversion
    elif field_type == "country":
        return convert_country_code(value)

    # Membership type conversion
    elif field_type == "membership_type":
        return convert_membership_type(value)

    return cstr(value)


def convert_country_code(country_code: str) -> str:
    """
    Convert country codes to full country names.

    Args:
        country_code: Two-letter ISO country code (e.g., 'NL', 'BE')

    Returns:
        Full country name (e.g., 'Netherlands', 'Belgium')
        Returns original code if no mapping found
    """
    country_mapping = {
        "NL": "Netherlands",
        "BE": "Belgium",
        "DE": "Germany",
        "FR": "France",
        "ES": "Spain",
        "IT": "Italy",
        "SE": "Sweden",
        "NO": "Norway",
        "DK": "Denmark",
        "FI": "Finland",
        "AT": "Austria",
        "CH": "Switzerland",
        "LU": "Luxembourg",
        "GB": "United Kingdom",
        "UK": "United Kingdom",
        "US": "United States",
        "CA": "Canada",
        "AU": "Australia",
    }

    code = country_code.upper().strip()
    return country_mapping.get(code, country_code)  # Return original if not found


def clean_phone_number(phone_number: str) -> str:
    """
    Clean and normalize phone number format for validation compatibility.

    Handles Dutch-specific formatting and converts international numbers
    to national format where appropriate.

    Args:
        phone_number: Raw phone number from CSV

    Returns:
        Cleaned phone number in standardized format, or empty string if invalid

    Example:
        "+31 6 12345678" → "0612345678"
        "+31 20 1234567" → "0201234567"
        "06-1234-5678" → "0612345678"
        "0031612345678", "31612345678", "612345678" → "0612345678"
        "0049301234567" → "+49301234567"
    """
    if not phone_number:
        return ""

    # Step 1: Normalize common formats
    # A spreadsheet can write a number as a decimal: 612345678.0
    phone = re.sub(r"^([0-9]+)\.0$", r"\1", phone_number.strip())
    # "(0)" is the 0 that is not dialled after a country code
    phone = re.sub(r"[\s.()-]", "", phone.replace("(0)", ""))
    # 00 is +. A Dutch number has 9 digits after the country code.
    phone = re.sub(r"^00(?=310?[1-9][0-9]{8}$|(?!31)[1-9][0-9]{9,13}$)", "+", phone)
    phone = re.sub(r"^(?=31[1-9][0-9]{8}$)", "+", phone)
    phone = re.sub(r"^\+310(?=[1-9][0-9]{8}$)", "+31", phone)
    # Excel removes the 0 at the start of a Dutch number. Not made +31 here: MijnRood itself still has the
    # number with its 0, and the sync has to store the same.
    phone = re.sub(r"^(?=[1-9][0-9]{8}$)", "0", phone)

    # Step 2: Apply Dutch-specific normalization rules
    if phone.startswith("+316") and len(phone) == 12:  # Dutch mobile
        # Convert to national format for better compatibility
        phone = "0" + phone[3:]  # +31612345678 → 0612345678
    elif phone.startswith("+3120") or phone.startswith("+3130"):  # Dutch landline
        # Convert to national format
        phone = "0" + phone[3:]  # +31201234567 → 0201234567

    # Step 3: Validate length and format for Dutch numbers
    # What still starts with 00 has too few digits for a number with a country code
    if not re.fullmatch(r"\+?[0-9]+", phone) or phone.startswith("00"):
        phone = ""
    if phone.startswith("06") and len(phone) == 10:  # Dutch mobile
        return phone
    elif phone.startswith("0") and len(phone) >= 9 and len(phone) <= 10:  # Dutch landline
        return phone
    elif phone.startswith("+") and len(phone) >= 10 and len(phone) <= 15:  # International
        return phone
    else:
        # Invalid format - return empty string to skip this field
        frappe.logger().warning("Invalid phone number format during CSV import: %s", phone_number)
        return ""


# What people write between two phone numbers
_BETWEEN_PHONES = re.compile(r"[/;,|&\n]|\s-\s|\s(?:of|en|or|and)\s", re.IGNORECASE)


def read_phone_cell(value: str) -> Tuple[str, bool]:
    """
    Read a cell that may hold more than one phone number.

    Returns:
        (number, other_text): the first valid number as clean_phone_number() writes it, or "", and whether
        the cell holds something else than that number.
    """
    number = clean_phone_number(value)
    if number or not value:
        return number, False

    parts = [part.strip() for part in _BETWEEN_PHONES.split(value) if part.strip()]
    # Excel removes a 0 only from a cell that is one number. Nine digits next to something else can be the
    # end of a number that was split: "+49/301234567".
    numbers = ["" if re.fullmatch(r"[1-9][0-9]{8}", part) else clean_phone_number(part) for part in parts]
    number = next(filter(None, numbers), "")
    return number, any(other != number for other in numbers)


def convert_membership_type(membership_type: str) -> str:
    """
    Convert Dutch membership types to standardized values.

    Maps Mijnrood status types to internal representation:
    - 'Lid' → Standard (Active member)
    - 'Overleden' → Deceased
    - 'Opgezegd' → Terminated (Voluntarily)
    - 'Geroyeerd' → Expelled
    - 'Dubbel' → Duplicate (rejected application)

    Args:
        membership_type: Raw membership type from CSV

    Returns:
        Standardized membership type, or original value if no mapping exists
    """
    type_mapping = {
        "lid": "Standard",  # Active regular member
        "aspirant": "Aspirant",  # Candidate/provisional member
        "overleden": "Deceased",  # Deceased member
        "opgezegd": "Quit",  # Voluntarily cancelled membership
        "geroyeerd": "Expelled",  # Expelled/banned from organization
        "dubbel": "Duplicate",  # Duplicate entry (should be rejected)
        "uitgeschreven": "Quit",  # Unsubscribed/left voluntarily (legacy)
        "terminated": "Quit",
        "geschorst": "Suspended",  # Suspended (legacy)
    }

    type_value = membership_type.lower().strip() if membership_type else ""
    return type_mapping.get(type_value, membership_type)  # Return original if not found


def parse_date(date_str: str) -> Optional[str]:
    """
    Parse date string to YYYY-MM-DD format.

    Our CSV sources are European, so ambiguous DD-MM vs MM-DD dates are
    read day-first: "12-03-1965" is 12 March, not 3 December. getdate's
    fast path handles ISO (YYYY-MM-DD) directly and only applies the
    day-first heuristic to genuinely ambiguous values.

    Args:
        date_str: Date string in various possible formats

    Returns:
        Date in YYYY-MM-DD format, or None if parsing fails

    Example:
        "31-12-2023" → "2023-12-31"
        "12-03-1965" → "1965-03-12"   (day-first, European)
        "2023/12/31" → "2023-12-31"
        "12/31/2023" → "2023-12-31"   (impossible month → auto-swapped)
    """
    if not date_str:
        return None

    # parse_day_first=True disambiguates DD-MM-YYYY toward day-first.
    # NOTE: the previous implementation looped over a format list but
    # never applied the formats (it called getdate(date_str) every
    # iteration), so getdate silently defaulted to month-first and
    # misread every day<=12 European date.
    try:
        parsed = getdate(date_str, parse_day_first=True)
    except (ValueError, TypeError, frappe.ValidationError):
        return None

    return parsed.strftime("%Y-%m-%d") if parsed else None


# Payment Period and Membership Type Utilities


def map_payment_period_to_billing_frequency(payment_period: str) -> str:
    """
    Map Dutch payment period terms to billing frequencies.

    Args:
        payment_period: Dutch payment period string (e.g., 'Maandelijks', 'Jaarlijks')

    Returns:
        Billing frequency (Monthly, Quarterly, Semi-Annual, Annual)
        Defaults to Annual if not found

    Example:
        "Maandelijks" → "Monthly"
        "Kwartaal" → "Quarterly"
        "Jaarlijks" → "Annual"
    """
    # Payment period mapping (Dutch → English)
    payment_period_mapping = {
        "maandelijks": "Monthly",
        "monthly": "Monthly",
        "per maand": "Monthly",
        "kwartaal": "Quarterly",
        "quarterly": "Quarterly",
        "per kwartaal": "Quarterly",
        "driemaandelijks": "Quarterly",
        "halfjaar": "Semi-Annual",
        "halfjaarlijks": "Semi-Annual",
        "semi-annual": "Semi-Annual",
        "per halfjaar": "Semi-Annual",
        "jaar": "Annual",
        "jaarlijks": "Annual",
        "annual": "Annual",
        "per jaar": "Annual",
    }

    if not payment_period:
        return "Annual"

    # Normalize and lookup
    normalized = payment_period.lower().strip()
    return payment_period_mapping.get(normalized, "Annual")


def determine_membership_type_for_csv_import(row_data: dict) -> str:
    """
    Determine membership type for CSV import based on Lidmaatschapstype.

    NOTE: CSV's membership_type column (Lidmaatschapstype) maps to Member.status.
    This function determines the Verenigingen Membership Type for billing purposes
    based on whether the member is an aspirant or regular member.

    Args:
        row_data: CSV row data with membership_type field (from Lidmaatschapstype column)

    Returns:
        Membership type name

    Logic:
        1. If membership_type contains 'aspirant' → use default_aspirant_membership_type
        2. Otherwise → use default_membership_type
        3. Fail loudly if neither is configured

    Raises:
        frappe.ValidationError: If membership type cannot be determined

    Example:
        row_data = {"membership_type": "Aspirant"}
        → Returns settings.default_aspirant_membership_type
    """
    membership_type_value = row_data.get("membership_type", "") if row_data else ""

    # Known MijnRood/CSV status strings that must go through pattern-matching
    # even if a Membership Type with the same name exists. These are intermediate
    # status values, not Membership Type names.
    _KNOWN_STATUS_STRINGS = frozenset(
        {
            "lid",
            "aspirant",
            "opgezegd",
            "geroyeerd",
            "overleden",
            "geschorst",
            "dubbel",
            "uitgeschreven",
        }
    )

    # If the value is already a valid Membership Type name (e.g. from explicit
    # MijnRood mapping), return it directly — but only if it's not a known
    # status string that needs pattern-matching.
    if (
        membership_type_value
        and membership_type_value.lower().strip() not in _KNOWN_STATUS_STRINGS
        and frappe.db.exists("Membership Type", membership_type_value)
    ):
        return membership_type_value

    settings = frappe.get_single("Verenigingen Settings")

    # Check if this is an aspirant member
    is_aspirant = membership_type_value and "aspirant" in membership_type_value.lower()

    if is_aspirant:
        if settings.default_aspirant_membership_type:
            if not frappe.db.exists("Membership Type", settings.default_aspirant_membership_type):
                frappe.throw(
                    f"Default aspirant membership type '{settings.default_aspirant_membership_type}' "
                    "from settings does not exist"
                )
            return settings.default_aspirant_membership_type
        else:
            frappe.throw(
                "Member has Lidmaatschapstype 'Aspirant' but no Default Aspirant Membership Type "
                "is configured in Verenigingen Settings. Please set the 'Default Aspirant Membership Type' field."
            )

    # Regular member - use default membership type
    if settings.default_membership_type:
        if not frappe.db.exists("Membership Type", settings.default_membership_type):
            frappe.throw(
                f"Default membership type '{settings.default_membership_type}' from settings does not exist"
            )
        return settings.default_membership_type

    # NO FALLBACK - fail loudly with member context
    member_id = row_data.get("member_id", "") if row_data else ""
    frappe.throw(
        f"Cannot determine membership type for member {member_id}. "
        f"Lidmaatschapstype: '{membership_type_value}', no default membership type configured. "
        "Please set a default membership type in Verenigingen Settings."
    )


def get_dues_schedule_template_from_payment_period(row_data: dict) -> str:
    """
    Get the dues schedule template based on payment period from CSV.

    Maps the Dutch payment period (Betaalperiode) to the corresponding
    dues schedule template configured in Verenigingen Settings.

    Args:
        row_data: CSV row data with payment_period field (from Betaalperiode column)

    Returns:
        Dues schedule template name

    Raises:
        frappe.ValidationError: If template cannot be determined or doesn't exist

    Example:
        row_data = {"payment_period": "Maandelijks"}
        → Returns settings.csv_monthly_dues_schedule
    """
    settings = frappe.get_single("Verenigingen Settings")
    payment_period = row_data.get("payment_period", "") if row_data else ""

    if not payment_period:
        frappe.throw(
            "Payment period (Betaalperiode) is required for CSV import. "
            "Please ensure the CSV has a valid Betaalperiode column."
        )

    payment_period_lower = payment_period.lower().strip()

    # Map payment period to dues schedule template
    if payment_period_lower in ["maandelijks", "monthly", "per maand"]:
        template_name = settings.csv_monthly_dues_schedule
        if not template_name:
            frappe.throw(
                "Payment period is 'Maandelijks' but no CSV Monthly Dues Schedule is configured "
                "in Verenigingen Settings. Please set the 'CSV Monthly Dues Schedule' field."
            )
    elif payment_period_lower in ["kwartaal", "quarterly", "per kwartaal", "driemaandelijks"]:
        template_name = settings.csv_quarterly_dues_schedule
        if not template_name:
            frappe.throw(
                "Payment period is 'Kwartaal' but no CSV Quarterly Dues Schedule is configured "
                "in Verenigingen Settings. Please set the 'CSV Quarterly Dues Schedule' field."
            )
    elif payment_period_lower in ["halfjaar", "halfjaarlijks", "semi-annual", "per halfjaar"]:
        frappe.throw(
            f"Payment period '{payment_period}' maps to Semi-Annual billing, "
            "but there is no CSV Semi-Annual Dues Schedule setting. "
            "Please add this field to Verenigingen Settings or change the payment period."
        )
    elif payment_period_lower in ["jaar", "jaarlijks", "annual", "per jaar"]:
        template_name = settings.csv_annual_dues_schedule
        if not template_name:
            frappe.throw(
                "Payment period is 'Jaarlijks' but no CSV Annual Dues Schedule is configured "
                "in Verenigingen Settings. Please set the 'CSV Annual Dues Schedule' field."
            )
    else:
        frappe.throw(
            f"Unknown payment period '{payment_period}'. Valid values are: "
            "Maandelijks, Kwartaal, Jaarlijks (or English equivalents)."
        )

    # Validate template exists and is actually a template
    if not frappe.db.exists("Membership Dues Schedule", template_name):
        frappe.throw(
            f"Dues schedule template '{template_name}' does not exist. "
            "Please create it or update Verenigingen Settings."
        )

    template_doc = frappe.get_doc("Membership Dues Schedule", template_name)
    if not template_doc.is_template:
        frappe.throw(
            f"Dues schedule '{template_name}' is not marked as a template. "
            "Please check 'Is Template' on the Membership Dues Schedule or select a different one."
        )

    return template_name


def determine_membership_type_from_payment_period(row_data: dict) -> str:
    """
    DEPRECATED: Use determine_membership_type_for_csv_import() instead.

    This function is kept for backwards compatibility but now delegates to
    the new function that uses Lidmaatschapstype instead of payment period.
    """
    frappe.logger().warning(
        "determine_membership_type_from_payment_period() is deprecated. "
        "Use determine_membership_type_for_csv_import() instead."
    )
    return determine_membership_type_for_csv_import(row_data)


def calculate_next_invoice_date(start_date, billing_frequency: str) -> str:
    """
    Calculate next invoice date based on start date and billing frequency.

    Args:
        start_date: Starting date for calculation (date object or string)
        billing_frequency: Monthly, Quarterly, Semi-Annual, or Annual

    Returns:
        Next invoice date in YYYY-MM-DD format

    Example:
        calculate_next_invoice_date(date(2024, 1, 1), "Monthly")
        → "2024-02-01"
    """
    from datetime import date

    from dateutil.relativedelta import relativedelta

    # Convert to date object if string
    if isinstance(start_date, str):
        start_date = getdate(start_date)

    if billing_frequency == "Monthly":
        next_date = start_date + relativedelta(months=1)
    elif billing_frequency == "Quarterly":
        next_date = start_date + relativedelta(months=3)
    elif billing_frequency == "Semi-Annual":
        next_date = start_date + relativedelta(months=6)
    elif billing_frequency == "Annual":
        next_date = start_date + relativedelta(months=12)
    else:
        # Default to annual
        next_date = start_date + relativedelta(months=12)

    return next_date.strftime("%Y-%m-%d")
