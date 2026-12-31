"""
CSV Data Validator

Business rule validation for CSV import data. Validates email formats, IBAN checksums,
birth dates, and other member data before import processing.

Extracted from MijnroodCSVImport to improve testability and reusability.
"""

import html
import re
from typing import Any, Dict, List, Tuple

import frappe
from frappe import _
from frappe.utils import cstr, getdate, today

from verenigingen.utils.csv.data_transformers import clean_value, read_phone_cell
from verenigingen.utils.csv.repeated_columns import differing_columns_message
from verenigingen.utils.validation.iban_validator import validate_iban as iban_validator_validate


class CSVDataValidator:
    """
    Validates CSV data against business rules before import.

    Features:
    - Field mapping from Dutch CSV headers to Member DocType fields
    - RFC-compliant email validation
    - MOD-97 IBAN checksum validation
    - Birth date reasonableness checks
    - Mollie ID format validation
    - Comprehensive error reporting with row numbers
    """

    # Field mapping from Dutch CSV headers to Member DocType fields
    FIELD_MAPPING = {
        "lidnr.": "member_id",
        "lidnr": "member_id",
        "voornaam": "first_name",
        "tussenvoegsel": "tussenvoegsel",
        "middle_name": "tussenvoegsel",  # Import middle_name as tussenvoegsel
        "achternaam": "last_name",
        "geboortedatum": "birth_date",
        "inschrijfdataum": "member_since",
        "groep": "chapter",
        "e-mailadres": "email",
        "email": "email",
        "telefoonnr.": "contact_number",
        "telefoon": "contact_number",
        "adres": "address_line1",
        "plaats": "city",
        "postcode": "postal_code",
        "landcode": "country",
        "iban": "iban",
        "contributiebedrag": "dues_rate",
        "betaalperiode": "payment_period",
        "betaald": "payment_status",
        "mollie cid": "custom_mollie_customer_id",
        "mollie sid": "custom_mollie_subscription_id",
        "privacybeleid geaccepteerd": "privacy_accepted",
        "lidmaatschapstype": "membership_type",
    }

    REQUIRED_FIELDS = ["voornaam", "achternaam"]

    # Mapped and shown in the preview, but no importer code uses them.
    UNUSED_FIELDS = frozenset({"payment_status", "privacy_accepted"})

    @classmethod
    def reads_column(cls, header: str) -> bool:
        """Whether the import uses a column with this header; same lookup as map_row_data."""
        target_field = cls.FIELD_MAPPING.get(header.lower().strip())
        return target_field is not None and target_field not in cls.UNUSED_FIELDS

    @classmethod
    def keeps_dash(cls, header: str) -> bool:
        """Whether "-" in this column is a text to refuse and not an empty cell: a member status (#4827)."""
        return cls.FIELD_MAPPING.get(header.lower().strip()) == "membership_type"

    def validate_and_map_data(self, csv_data: List[Dict]) -> Tuple[List[Dict], List[str]]:
        """
        Validate CSV data and map to Member fields.

        Args:
            csv_data: List of dictionaries from CSV parser

        Returns:
            Tuple of (mapped_data, validation_errors)
            - mapped_data: List of validated and mapped rows
            - validation_errors: List of error messages (limited to 100)

        Raises:
            None - all errors are returned in validation_errors list
        """
        if not csv_data:
            return [], ["CSV file is empty"]

        mapped_data = []
        validation_errors = []

        # Check for required headers
        csv_headers = [h.lower().strip() for h in csv_data[0].keys()]
        missing_required = [field for field in self.REQUIRED_FIELDS if field not in csv_headers]

        if missing_required:
            validation_errors.append(f"Missing required columns: {', '.join(missing_required)}")
            return [], validation_errors

        for row_num, row in enumerate(csv_data, start=2):  # Start at 2 for header row
            try:
                mapped_row = self.map_row_data(row, row_num)

                # Check for "Dubbel" membership type - skip silently without error
                # Note: clean_value() converts "Dubbel" → "Duplicate" via convert_membership_type()
                if mapped_row.get("membership_type"):
                    membership_type = str(mapped_row.get("membership_type", "")).lower().strip()
                    if membership_type in ["dubbel", "duplicate"]:
                        # Skip this row entirely - don't add to errors or data
                        continue

                row_errors = self.validate_row(mapped_row, row_num)

                if row_errors:
                    validation_errors.extend(row_errors)
                else:
                    mapped_data.append(mapped_row)

            except Exception as e:
                # The reason can quote the cell; validate_row escapes its own messages
                reason = html.escape(str(e), quote=False)
                validation_errors.append(f"Row {row_num}: Error processing row - {reason}")

        return mapped_data, validation_errors[:100]  # Limit errors to prevent overflow

    def map_row_data(self, row: Dict, row_num: int) -> Dict:
        """
        Map a single row from CSV to Member fields.

        Args:
            row: Dictionary of CSV row data
            row_num: Row number for error reporting

        Returns:
            Dictionary with mapped field names and cleaned values. When two columns fill one field,
            the first filled one is used; "column_conflicts" lists the ones that differ (#4798).
            "phone_problem" says what was left out of the phone number, without the number itself (#4831).
            "status_text" is the Lidmaatschapstype as it is in the file (#4827).
        """
        mapped = {"row_number": row_num}
        meanings: Dict[str, Dict[str, str]] = {}
        incomplete_phone = False

        for csv_field, value in row.items():
            clean_field = csv_field.lower().strip()
            if clean_field in self.FIELD_MAPPING:
                target_field = self.FIELD_MAPPING[clean_field]
                cleaned = clean_value(value, target_field)
                if mapped.get(target_field) in (None, ""):
                    mapped[target_field] = cleaned
                if target_field == "membership_type" and cstr(value).strip():
                    mapped["status_text"] = cstr(value).strip()
                if target_field == "contact_number" and cleaned is not None:
                    incomplete_phone |= not cleaned or read_phone_cell(value)[1]
                meaning = self._meaning(target_field, value, cleaned)
                if meaning:
                    meanings.setdefault(target_field, {})[csv_field] = meaning

        if incomplete_phone:
            mapped["phone_problem"] = (
                "only the first valid number was used"
                if mapped["contact_number"]
                else "could not be read, not imported"
            )

        for columns in meanings.values():
            if len(set(columns.values())) > 1:
                mapped.setdefault("column_conflicts", []).append(
                    differing_columns_message(columns, _("The file was not imported."))
                )

        return mapped

    @staticmethod
    def _meaning(target_field: str, value: Any, cleaned: Any) -> str:
        """What two columns for one field are compared on: one conflict refuses the whole file.

        Member numbers are compared as they are, because a member is looked up by the exact text.
        """
        if target_field == "contact_number":
            number, other_text = read_phone_cell(str(value or ""))
            # Of a cell with two numbers either can be the one in the other column
            return "" if other_text else re.sub(r"^\+31(?=[0-9]{9}$)", "0", number)
        if target_field == "tussenvoegsel":
            return " ".join(str(cleaned or "").split()).casefold()
        return str(cleaned or "")

    def validate_row(self, row: Dict, row_num: int) -> List[str]:
        """
        Validate a single row of mapped data with comprehensive checks.

        Args:
            row: Mapped row data
            row_num: Row number for error reporting

        Returns:
            List of validation error messages (empty if valid), as HTML: they quote the file (#4827)
        """
        errors = []

        # Required fields - be lenient, only check if they exist and are not empty
        if not row.get("first_name") or not str(row.get("first_name", "")).strip():
            errors.append(f"Row {row_num}: First name is required")
        if not row.get("last_name") or not str(row.get("last_name", "")).strip():
            errors.append(f"Row {row_num}: Last name is required")

        # Name length validation
        if row.get("first_name") and len(str(row["first_name"])) > 100:
            errors.append(f"Row {row_num}: First name too long (max 100 characters)")
        if row.get("last_name") and len(str(row["last_name"])) > 100:
            errors.append(f"Row {row_num}: Last name too long (max 100 characters)")

        # Email validation - only validate if provided
        if row.get("email"):
            email = str(row["email"]).strip()
            if email:
                if not self.validate_email(email):
                    errors.append(f"Row {row_num}: Invalid email format: {email}")
                elif len(email) > 320:  # RFC standard email length limit
                    errors.append(f"Row {row_num}: Email too long (max 320 characters): {email}")

        # IBAN validation - only validate if provided and not empty
        if row.get("iban"):
            iban = str(row["iban"]).strip()
            if iban and not self.validate_iban(iban):
                errors.append(f"Row {row_num}: Invalid IBAN format: {iban}")

        # Birth date validation - only validate if provided
        if row.get("birth_date"):
            birth_date_str = str(row["birth_date"]).strip()
            if birth_date_str:
                try:
                    birth_date = getdate(birth_date_str)
                    if birth_date > getdate(today()):
                        errors.append(f"Row {row_num}: Birth date cannot be in the future: {birth_date_str}")
                    # Check for reasonable minimum age (e.g., not over 150 years old)
                    from dateutil.relativedelta import relativedelta

                    age = relativedelta(getdate(today()), birth_date).years
                    if age > 150:
                        errors.append(
                            f"Row {row_num}: Birth date seems unrealistic (age {age}): {birth_date_str}"
                        )
                except (ValueError, TypeError, frappe.ValidationError):
                    errors.append(f"Row {row_num}: Invalid birth date format: {birth_date_str}")

        # Contact number validation
        if row.get("contact_number"):
            contact = str(row["contact_number"]).strip()
            if contact and len(contact) > 50:
                errors.append(f"Row {row_num}: Contact number too long (max 50 characters)")

        # Dues rate validation
        if row.get("dues_rate"):
            try:
                dues = float(row["dues_rate"])
                if dues < 0:
                    errors.append(f"Row {row_num}: Dues rate cannot be negative: {dues}")
                elif dues > 10000:  # Reasonable maximum
                    errors.append(f"Row {row_num}: Dues rate seems unrealistic (over €10,000): {dues}")
            except (ValueError, TypeError):
                errors.append(f"Row {row_num}: Invalid dues rate format: {row['dues_rate']}")

        # Mollie ID format validation
        if row.get("custom_mollie_customer_id"):
            mollie_cid = str(row["custom_mollie_customer_id"]).strip()
            if mollie_cid and not mollie_cid.startswith("cst_"):
                errors.append(f"Row {row_num}: Mollie Customer ID should start with 'cst_': {mollie_cid}")

        if row.get("custom_mollie_subscription_id"):
            mollie_sid = str(row["custom_mollie_subscription_id"]).strip()
            if mollie_sid and not mollie_sid.startswith("sub_"):
                errors.append(f"Row {row_num}: Mollie Subscription ID should start with 'sub_': {mollie_sid}")

        # The conflicts are HTML already
        conflicts = [f"Row {row_num}: {conflict}" for conflict in row.get("column_conflicts", [])]
        return conflicts + [html.escape(error, quote=False) for error in errors]

    def validate_email(self, email: str) -> bool:
        """
        Validate email format with comprehensive RFC-compliant checks.

        Args:
            email: Email address to validate

        Returns:
            True if valid, False otherwise

        Validation Rules:
        - Maximum 320 characters total (RFC 5321)
        - Local part maximum 64 characters
        - Domain part maximum 255 characters
        - No consecutive dots
        - Valid domain structure (at least 2 parts)
        - Each DNS label maximum 63 characters
        """
        if not email or len(email) > 320:  # RFC 5321 limit
            return False

        # Enhanced email pattern
        email_pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"

        # Basic pattern check
        if not re.match(email_pattern, email):
            return False

        # Additional validations
        local_part, domain = email.rsplit("@", 1)

        # Local part validation
        if len(local_part) > 64:  # RFC 5321 limit
            return False

        # Domain part validation
        if len(domain) > 255:  # RFC 5321 limit
            return False

        # Check for consecutive dots
        if ".." in email:
            return False

        # Check for valid domain structure
        domain_parts = domain.split(".")
        if len(domain_parts) < 2:
            return False

        for part in domain_parts:
            if not part or len(part) > 63:  # DNS label limit
                return False

        return True

    def validate_iban(self, iban: str) -> bool:
        """
        Validate IBAN using centralized validator with streaming MOD-97.

        Delegates to vereinigingen.utils.validation.iban_validator for comprehensive
        IBAN validation including country-specific length checks and streaming
        MOD-97 checksum calculation.

        Args:
            iban: IBAN number to validate

        Returns:
            True if valid IBAN with correct checksum, False otherwise

        Example:
            NL91ABNA0417164300 → True (valid Dutch IBAN)
            NL00ABNA0417164300 → False (invalid checksum)
        """
        if not iban:
            return False

        # Delegate to centralized validator which uses streaming MOD-97
        result = iban_validator_validate(iban)
        return result.get("valid", False)
