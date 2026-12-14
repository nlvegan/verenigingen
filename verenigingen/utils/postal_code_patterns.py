"""Shared splitting of comma-separated postal-code pattern text (#1172).

Used by chapter (``PostalCodeValidator``) and Region. Deliberately knows nothing
about matching: the matchers differ and are not converged here. The separate
parser in ``services/chapter/optimized_chapter_lookup.py`` also accepts newlines
and ``#`` comments; that is a different language and does not use this.
"""

from typing import List, Optional


def parse_comma_separated_postal_patterns(text: Optional[str]) -> List[str]:
    """Split on ``,`` only, strip each item and drop empty ones."""
    if not text:
        return []

    return [p.strip() for p in text.split(",") if p.strip()]
