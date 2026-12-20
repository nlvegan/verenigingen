"""Shared splitting of comma-separated postal-code pattern text (#1172).

Used by chapter (``PostalCodeValidator``) and Region. Deliberately knows nothing
about matching: the matchers differ and are not converged here. The one thing
both matchers must agree on is what counts as a numeric NL postcode
(``nl_numeric_part``, #4553). The separate
parser in ``services/chapter/optimized_chapter_lookup.py`` also accepts newlines
and ``#`` comments; that is a different language and does not use this.
"""

import re
from typing import List, Optional

# Full Dutch postal code: 4 digits, optional whitespace, 2 letters ("1099AB", "3500 ab").
# [^\S\r\n] is any Unicode whitespace except line breaks: a double space, tab or NBSP
# (U+00A0) counts (#3934), an embedded newline does not; "6533  DW" exists in real address data.
NL_FULL_POSTAL_CODE = re.compile(r"^([1-9][0-9]{3})[^\S\r\n]*([A-Z]{2})$")

# A numeric NL postcode part: exactly 4 digits, no leading zero.
NL_NUMERIC_PART = re.compile(r"[1-9][0-9]{3}")


def parse_comma_separated_postal_patterns(text: Optional[str]) -> List[str]:
    """Split on ``,`` only, strip each item and drop empty ones."""
    if not text:
        return []

    return [p.strip() for p in text.split(",") if p.strip()]


def nl_numeric_part(postal_code: Optional[str]) -> Optional[str]:
    """The 4 numeric digits of a valid NL postcode ("1234", "1234AB", "1234 ab"), else None.

    Used by Chapter and Region so a numeric range matches the same inputs in both
    (#4553). A space inside the digits ("12 34AB") is not a postcode.
    """
    if not postal_code:
        return None
    code = postal_code.strip().upper()
    if NL_NUMERIC_PART.fullmatch(code):
        return code
    full = NL_FULL_POSTAL_CODE.match(code)
    return full.group(1) if full else None


def nl_postal_code_candidates(postal_code: str) -> List[str]:
    """Forms of ``postal_code`` to test against a text pattern (exact, prefix, ``N*``).

    The input (stripped, upper-cased) always comes first. A full NL code is also tried
    compacted ("1234 AB" -> "1234AB") and as its 4 digits. A space INSIDE the digits
    ("12 34AB") yields no extra forms, so it matches no digit pattern (#4553).
    """
    postal_code = postal_code.strip().upper()
    candidates = [postal_code]
    full = NL_FULL_POSTAL_CODE.match(postal_code)
    if full:
        candidates.extend([full.group(1) + full.group(2), full.group(1)])
    return candidates
