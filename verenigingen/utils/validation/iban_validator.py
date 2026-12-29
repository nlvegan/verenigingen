import re
from typing import Optional

import frappe
from frappe import _

# IBAN country specifications
IBAN_SPECS = {
    "AD": {"length": 24, "bban_pattern": r"^\d{8}[A-Z0-9]{12}$"},
    "AT": {"length": 20, "bban_pattern": r"^\d{16}$"},
    "BE": {"length": 16, "bban_pattern": r"^\d{12}$"},
    "CH": {"length": 21, "bban_pattern": r"^\d{5}[A-Z0-9]{12}$"},
    "CZ": {"length": 24, "bban_pattern": r"^\d{20}$"},
    "DE": {"length": 22, "bban_pattern": r"^\d{18}$"},
    "DK": {"length": 18, "bban_pattern": r"^\d{14}$"},
    "ES": {"length": 24, "bban_pattern": r"^\d{20}$"},
    "FI": {"length": 18, "bban_pattern": r"^\d{14}$"},
    "FR": {"length": 27, "bban_pattern": r"^\d{10}[A-Z0-9]{11}\d{2}$"},
    "GB": {"length": 22, "bban_pattern": r"^[A-Z]{4}\d{14}$"},
    "IE": {"length": 22, "bban_pattern": r"^[A-Z]{4}\d{14}$"},
    "IT": {"length": 27, "bban_pattern": r"^[A-Z]\d{10}[A-Z0-9]{12}$"},
    "LU": {"length": 20, "bban_pattern": r"^\d{3}[A-Z0-9]{13}$"},
    "NL": {"length": 18, "bban_pattern": r"^[A-Z]{4}\d{10}$"},
    "NO": {"length": 15, "bban_pattern": r"^\d{11}$"},
    "PL": {"length": 28, "bban_pattern": r"^\d{24}$"},
    "PT": {"length": 25, "bban_pattern": r"^\d{21}$"},
    "SE": {"length": 24, "bban_pattern": r"^\d{20}$"},
}


@frappe.whitelist(methods=["POST"])
def validate_iban(iban: str) -> dict:
    """
    Comprehensive IBAN validation with mod-97 checksum
    Returns: dict with 'valid' (bool) and 'message' (str)
    """
    if not iban:
        return {"valid": False, "message": _("IBAN is required")}

    # A tab or line break means damaged input, not formatting: refuse it, because not every reader
    # of a stored IBAN strips more than spaces. Spaces, NBSP and case are formatting (#3941).
    if re.search(r"[\t\n\r\f\v]", iban):
        return {"valid": False, "message": _("IBAN contains invalid characters")}
    iban_clean = normalize_iban(iban)

    # Check for too short IBAN
    if len(iban_clean) < 4:
        return {"valid": False, "message": _("IBAN too short")}

    # Check for invalid characters
    if not re.match(r"^[A-Z0-9]+$", iban_clean):
        return {"valid": False, "message": _("IBAN contains invalid characters")}

    # Basic format check
    if not re.match(r"^[A-Z]{2}\d{2}[A-Z0-9]+$", iban_clean):
        return {"valid": False, "message": _("Invalid IBAN format")}

    # Extract country code
    country_code = iban_clean[:2]

    # Check if country is in our specifications
    if country_code in IBAN_SPECS:
        # Full validation for known countries
        expected_length = IBAN_SPECS[country_code]["length"]
        if len(iban_clean) != expected_length:
            # Country name mapping for better messages
            country_names = {
                "NL": "Dutch",
                "BE": "Belgian",
                "DE": "German",
                "FR": "French",
                "GB": "British",
                "IT": "Italian",
                "ES": "Spanish",
            }
            country_name = country_names.get(country_code, country_code)
            return {
                "valid": False,
                "message": _("{0} IBAN must be {1} characters").format(country_name, expected_length),
            }

        # Validate BBAN pattern
        bban = iban_clean[4:]
        if not re.match(IBAN_SPECS[country_code]["bban_pattern"], bban):
            return {
                "valid": False,
                "message": _("Invalid account number format for {0}").format(country_code),
            }
    else:
        # Fallback validation for unsupported countries:
        # - IBAN length must be 15-34 characters (ISO 13616 standard)
        # - MOD-97 checksum still applies universally
        if len(iban_clean) < 15 or len(iban_clean) > 34:
            return {
                "valid": False,
                "message": _("IBAN must be between 15 and 34 characters"),
            }

    # Perform mod-97 checksum validation (applies to all IBANs)
    if not validate_iban_checksum(iban_clean):
        return {
            "valid": False,
            "message": _("Invalid IBAN checksum - please verify the account number is correct"),
        }

    return {"valid": True, "message": _("Valid IBAN")}


# IBAN country codes of the SEPA scheme countries of the European Payments Council list
# "EPC409-09 EPC List of SEPA Scheme Countries", v8.0 (24 December 2025). Keys are IBAN
# prefixes: the overseas parts of FR, PT and ES share their country's prefix, and Guernsey,
# Jersey and the Isle of Man share GB. GI (Gibraltar) is a territory with its own IBAN prefix.
SEPA_IBAN_COUNTRIES = frozenset(
    # EU member states (27)
    "AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE".split()
    # EEA, not EU (3)
    + "IS LI NO".split()
    # Other scheme countries (11)
    + "CH GB MC SM VA AD AL ME MD MK RS".split()
    # Gibraltar, own IBAN prefix
    + ["GI"]
)


def sepa_country_refusal(iban: str) -> Optional[dict]:
    """None when the IBAN's country is a SEPA scheme country, else a ``validate_iban``-shaped refusal.

    Checks the country only; the caller has validated (or will validate) the IBAN itself.
    """
    country_code = normalize_iban(iban)[:2]
    if country_code in SEPA_IBAN_COUNTRIES:
        return None
    return {
        "valid": False,
        "message": _("IBAN country {0} is not a SEPA country, so it cannot be used for direct debit").format(
            country_code
        ),
    }


def validate_sepa_iban(iban: str) -> dict:
    """``validate_iban`` plus the SEPA rule: the country must be a SEPA scheme country.

    For every place a SEPA mandate or direct debit is meant (application form, mandate
    creation). ``validate_iban`` itself stays country-agnostic because stored, imported and
    credit-transfer accounts (bank statements, Ponto, e-Boekhouden) may be non-SEPA.
    """
    result = validate_iban(iban)
    if not result["valid"]:
        return result
    return sepa_country_refusal(iban) or result


def validate_iban_checksum(iban):
    """
    Validate IBAN using streaming mod-97 algorithm.

    Uses streaming calculation to avoid memory issues with large numeric strings.
    Instead of building a full numeric string and converting to int, we accumulate
    the remainder digit by digit, which is mathematically equivalent but uses O(1) memory.

    Args:
        iban: Cleaned IBAN string (uppercase, no spaces)

    Returns:
        True if checksum is valid (mod 97 == 1), False otherwise
    """
    # Move first 4 characters to end (ISO 13616)
    rearranged = iban[4:] + iban[:4]

    # Streaming MOD-97: accumulate remainder digit by digit
    # This avoids building a potentially huge numeric string
    remainder = 0
    for char in rearranged:
        if char.isdigit():
            remainder = (remainder * 10 + int(char)) % 97
        else:
            # Letters A-Z map to 10-35 (two digits each)
            value = ord(char) - ord("A") + 10
            # Process the two digits of the letter value
            remainder = (remainder * 10 + value // 10) % 97
            remainder = (remainder * 10 + value % 10) % 97

    return remainder == 1


def normalize_creditor_id(creditor_id: Optional[str]) -> str:
    return "".join((creditor_id or "").split()).upper()


def is_dutch_creditor_id(creditor_id: Optional[str]) -> bool:
    """NL, two check digits, a business code (ZZZ), the number. The check digits leave out the business code.

    The standard has up to 11 characters after ZZZ, but some banks give longer ones (up to 15).
    """
    creditor_id = normalize_creditor_id(creditor_id)
    if not re.fullmatch(r"NL[0-9]{2}ZZZ[A-Z0-9]{1,15}", creditor_id):
        return False
    return validate_iban_checksum(creditor_id[:4] + creditor_id[7:])


def calculate_iban_checksum(country_code, bank_code, account_number):
    """
    Calculate the correct checksum for an IBAN using streaming mod-97.

    Uses streaming calculation to avoid memory issues with large numeric strings.

    Args:
        country_code: Two-letter country code (e.g., "NL")
        bank_code: Bank identifier (e.g., "INGB")
        account_number: Account number portion

    Returns:
        Two-digit checksum as string (e.g., "91")
    """
    # Create IBAN without checksum (use 00 as placeholder)
    temp_iban = country_code + "00" + bank_code + account_number

    # Move first 4 characters to end
    rearranged = temp_iban[4:] + temp_iban[:4]

    # Streaming MOD-97: accumulate remainder digit by digit
    remainder = 0
    for char in rearranged:
        if char.isdigit():
            remainder = (remainder * 10 + int(char)) % 97
        else:
            # Letters A-Z map to 10-35 (two digits each)
            value = ord(char) - ord("A") + 10
            remainder = (remainder * 10 + value // 10) % 97
            remainder = (remainder * 10 + value % 10) % 97

    # Calculate checksum: 98 - remainder
    checksum = 98 - remainder

    return f"{checksum:02d}"


def generate_test_iban(bank_code="TEST", account_number=None):
    """
    Generate a valid test IBAN with proper MOD-97 checksum

    Args:
        bank_code: Bank code (TEST, MOCK, DEMO for testing, or real Dutch bank codes like INGB, RABO, etc.)
        account_number: Optional account number (10 digits), auto-generated if None

    Returns:
        Valid test IBAN string
    """
    # Allow real Dutch bank codes for testing, but default to TEST for unknown ones
    valid_bank_codes = [
        "TEST",
        "MOCK",
        "DEMO",  # Test banks
        "INGB",
        "ABNA",
        "RABO",
        "TRIO",
        "SNSB",
        "ASNB",
        "KNAB",
        "BUNQ",  # Real Dutch banks
    ]

    if bank_code not in valid_bank_codes:
        bank_code = "TEST"  # Default to TEST for unknown bank codes

    if not account_number:
        # Generate a simple 10-digit account number
        account_number = "0123456789"

    # Ensure account number is 10 digits
    account_number = account_number.zfill(10)[:10]

    # Calculate correct checksum
    checksum = calculate_iban_checksum("NL", bank_code, account_number)

    # Construct final IBAN
    iban = f"NL{checksum}{bank_code}{account_number}"

    return iban


def normalize_iban(iban: Optional[str]) -> str:
    """The one IBAN comparison key: all whitespace removed, upper-cased, nothing else (#3941).

    Spacing, line breaks pasted from statements, NBSP and case do not make a different
    IBAN; anything else (hyphens included) does. This normalises only; it does not
    validate (see ``validate_iban``). None / empty gives "".
    """
    return re.sub(r"\s+", "", iban or "").upper()


def normalize_bic(bic: Optional[str]) -> str:
    """The BIC counterpart of ``normalize_iban``: all whitespace removed, upper-cased (#4455).

    pain.008 types every BIC as BICFIDec2014Identifier, which admits neither. Normalises
    only; see ``validate_bic``. None / empty gives "".
    """
    return re.sub(r"\s+", "", bic or "").upper()


@frappe.whitelist(methods=["POST"])
def format_iban(iban: Optional[str]) -> Optional[str]:
    """
    Format IBAN with proper spacing (groups of 4)
    """
    if not iban:
        return None if iban is None else ""

    iban_clean = normalize_iban(iban)

    # Format in groups of 4
    formatted = " ".join([iban_clean[i : i + 4] for i in range(0, len(iban_clean), 4)])
    return formatted


# Dutch bank code (IBAN positions 5-8) -> (display name, BIC). One table for the display name
# and the BIC. The names are the spelling the app already writes into Bank records (Ponto
# ``DUTCH_BANK_CODES`` and the e-Boekhouden CoA import ``identify_bank_name_enhanced``), so a
# Bank row created from either matches what is shown next to an IBAN (#3900). A bank whose
# name is None has a known BIC but no vetted name, and gets no ``get_bank_from_iban`` answer.
NL_BANKS = {
    "INGB": ("ING Bank", "INGBNL2A"),
    "ABNA": ("ABN AMRO", "ABNANL2A"),
    "RABO": ("Rabobank", "RABONL2U"),
    "TRIO": ("Triodos Bank", "TRIONL2U"),
    "SNSB": ("SNS Bank", "SNSBNL2A"),
    "ASNB": ("ASN Bank", "ASNBNL21"),
    "KNAB": ("Knab", "KNABNL2H"),
    "BUNQ": ("bunq", "BUNQNL2A"),
    "RBRB": ("RegioBank", "RBRBNL21"),
    "REVO": ("Revolut", "REVOLT21"),
    "BITV": ("Bitonic", "BITVNL21"),
    "FVLB": ("Van Lanschot", "FVLBNL22"),
    "HAND": ("Handelsbanken", "HANDNL2A"),
    "DHBN": ("Demir-Halk Bank Nederland", "DHBNNL2R"),
    "NWAB": ("Nederlandse Waterschapsbank", "NWABNL2G"),
    "COBA": ("Commerzbank", "COBANL2X"),
    "DEUT": ("Deutsche Bank", "DEUTNL2A"),
    "FBHL": ("Credit Europe Bank", "FBHLNL2A"),
    "NNBA": ("Nationale-Nederlanden Bank", "NNBANL2G"),
    "AEGN": (None, "AEGNNL2A"),
    "ZWLB": (None, "ZWLBNL21"),
    "VOPA": (None, "VOPANL22"),
    # Mock banks for testing purposes
    "TEST": ("Test Bank (Mock)", "TESTNL2A"),
    "MOCK": ("Mock Bank for Testing", "MOCKNL2A"),
    "DEMO": ("Demo Bank for Testing", "DEMONL2A"),
}


@frappe.whitelist(methods=["POST"])
def get_bank_from_iban(iban: str) -> Optional[dict]:
    """
    Extract bank information from a VALID Dutch IBAN.
    Returns: dict with bank_code, bank_name and bic; None for an invalid IBAN (bad checksum
    included), a non-Dutch one, or a bank without a vetted name.
    """
    if not iban or not validate_iban(iban)["valid"]:
        return None

    iban_clean = normalize_iban(iban)
    if iban_clean[:2] != "NL":
        return None

    bank_code = iban_clean[4:8]
    name, bic = NL_BANKS.get(bank_code, (None, None))
    if not name:
        return None

    return {"bank_code": bank_code, "bank_name": name, "bic": bic}


@frappe.whitelist(methods=["POST"])
def derive_bic_from_iban(iban: str) -> Optional[str]:
    """
    BIC derivation from a valid IBAN (Dutch banks only)
    """
    if not iban:
        return None

    iban_clean = normalize_iban(iban)

    # Validate IBAN first
    validation = validate_iban(iban)
    if not validation["valid"]:
        return None

    if iban_clean[:2] == "NL":
        return NL_BANKS.get(iban_clean[4:8], (None, None))[1]

    # For now, only support Dutch BIC derivation
    # Belgian BIC database (commented out as tests expect None)
    # elif country_code == 'BE':
    #     bank_code = iban_clean[4:7]
    #     be_bic_codes = {
    #         '001': 'BPOTBEB1',
    #         '068': 'JVBABE22',
    #         '096': 'GKCCBEBB',
    #         '363': 'BBRUBEBB',
    #         '734': 'GEBABEBB',
    #         '050': 'ARSPBE22',
    #         '285': 'BBRUBEBB',
    #         '733': 'ABNABE22',
    #         '103': 'NICABEBB',
    #         '539': 'HBKABE22',
    #     }
    #     return be_bic_codes.get(bank_code)

    # German BIC database (commented out as tests expect None)
    # elif country_code == 'DE':
    #     bank_code = iban_clean[4:12]
    #     de_bic_codes = {
    #         '10070000': 'DEUTDEFF',
    #         '20070000': 'DEUTDEDBHAM',
    #         '50070010': 'DEUTDEFF500',
    #         '12030000': 'BYLADEM1001',
    #         '43060967': 'GENODEM1GLS',
    #         '50010517': 'INGDDEFF',
    #         '76026000': 'HYVEDEMM473',
    #         '20041133': 'COBADEFFXXX',
    #         '10010010': 'PBNKDEFFXXX',
    #         '50010060': 'PBNKDEFF',
    #         '30010700': 'BOTKDEDXXXX',
    #         '37040044': 'COBADEFFXXX',
    #         '70120400': 'DABBDEMMXXX',
    #     }
    #     return de_bic_codes.get(bank_code)

    # French BIC database (commented out as tests expect None)
    # elif country_code == 'FR':
    #     bank_code = iban_clean[4:9]
    #     fr_bic_codes = {
    #         '10011': 'PSSTFRPPPAR',
    #         '10041': 'BDFEFRPPCEE',
    #         '10051': 'CEPAFRPP',
    #         '10057': 'SOCGFRPP',
    #         '11006': 'AGRIFRPP',
    #         '12006': 'BMCEFRPP',
    #         '13606': 'CCFRFRPP',
    #         '14406': 'CMCIFRPP',
    #         '30001': 'BDFEFRPPCCT',
    #         '30002': 'CRLYFRPP',
    #         '30003': 'SOGEFRPP',
    #         '30004': 'BNPAFRPP',
    #     }
    #     return fr_bic_codes.get(bank_code)

    return None


def generate_invalid_iban(error_type="checksum"):
    """
    Generate invalid IBANs for negative testing

    Args:
        error_type: Type of invalid IBAN to generate
                   - "checksum": Wrong checksum (default)
                   - "length": Wrong length
                   - "country": Invalid country code
                   - "bank": Invalid bank code
                   - "format": Invalid format/characters

    Returns:
        Invalid IBAN string for testing validation
    """
    invalid_patterns = {
        "checksum": "NL00TEST0123456789",  # Wrong checksum (00 instead of calculated)
        "length": "NL91TEST012345678",  # Too short (17 chars instead of 18)
        "country": "XX91TEST0123456789",  # Invalid country code
        "bank": "NL91XXXX0123456789",  # Invalid bank code
        "format": "NL91TEST012345678A",  # Invalid character in account number
        "too_long": "NL91TEST01234567890",  # Too long (19 chars instead of 18)
        "no_digits": "NLAATEST0123456789",  # Letters instead of digits in checksum
        "empty": "",  # Empty IBAN
        "spaces": "NL 91 TEST 0123456789",  # Improperly formatted with spaces
    }
    return invalid_patterns.get(error_type, invalid_patterns["checksum"])


BIC_REGEX = r"^[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?$"


@frappe.whitelist(methods=["POST"])
def validate_bic(bic: str) -> dict:
    """Return {"valid": bool, "message": str, "cleaned_bic": str}.

    Strips and uppercases input before validation.
    Accepts 8-character BICs (BBBBCCLL) and 11-character BICs with branch code (BBBBCCLLBBB).
    Uses the same regex as existing SEPA utilities so callers can delegate without behaviour change.
    """
    cleaned = bic.strip().upper() if bic else ""

    if not cleaned:
        return {"valid": False, "message": _("BIC is required"), "cleaned_bic": ""}

    if not re.match(BIC_REGEX, cleaned):
        return {
            "valid": False,
            "message": _("Invalid BIC format. Expected 8 or 11 alphanumeric characters (e.g. ABNANL2A)"),
            "cleaned_bic": cleaned,
        }

    return {"valid": True, "message": _("Valid BIC"), "cleaned_bic": cleaned}


def create_mock_bank_scenario(scenario="normal"):
    """
    Create different banking scenarios for testing

    Args:
        scenario: Banking scenario to simulate
                 - "normal": Standard active bank (default)
                 - "maintenance": Bank under maintenance
                 - "timeout": Bank connection timeout
                 - "unavailable": Bank service unavailable
                 - "rate_limited": Bank API rate limited

    Returns:
        dict with scenario details for testing
    """
    scenarios = {
        "normal": {
            "bank": "TEST",
            "status": "active",
            "iban": generate_test_iban("TEST"),
            "bic": "TESTNL2A",
            "response_time": 100,  # ms
            "success_rate": 1.0,
        },
        "maintenance": {
            "bank": "MOCK",
            "status": "maintenance",
            "iban": generate_test_iban("MOCK"),
            "bic": "MOCKNL2A",
            "response_time": 5000,  # ms
            "success_rate": 0.0,
            "error_message": "Bank under scheduled maintenance",
        },
        "timeout": {
            "bank": "DEMO",
            "status": "timeout",
            "iban": generate_test_iban("DEMO"),
            "bic": "DEMONL2A",
            "response_time": 30000,  # ms
            "success_rate": 0.1,
            "error_message": "Connection timeout",
        },
        "unavailable": {
            "bank": "TEST",
            "status": "unavailable",
            "iban": generate_test_iban("TEST"),
            "bic": "TESTNL2A",
            "response_time": None,
            "success_rate": 0.0,
            "error_message": "Service temporarily unavailable",
        },
        "rate_limited": {
            "bank": "MOCK",
            "status": "rate_limited",
            "iban": generate_test_iban("MOCK"),
            "bic": "MOCKNL2A",
            "response_time": 200,
            "success_rate": 0.3,
            "error_message": "Rate limit exceeded - try again later",
        },
    }
    return scenarios.get(scenario, scenarios["normal"])
