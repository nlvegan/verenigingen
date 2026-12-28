# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""CSV-shape validation + row mapping for the Procurios membership export.

Pure Python, no DB access — mirrors procurios_mandate_validator.py. Per-row
business rules (member match, dedup, active-conflict) live in the controller.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple

from frappe.utils import getdate

from verenigingen.utils.csv.data_transformers import map_payment_period_to_billing_frequency

REQUIRED_COLUMNS = ["Debiteur Id", "Type", "Ingangsdatum", "Id"]

# Every column that map_row reads, by exact name.
READ_COLUMNS = frozenset(
    [
        *REQUIRED_COLUMNS,
        "Debiteur Naam",
        "Looptijd",
        "Opgezegd",
        "Einddatum",
        "Normale prijs (type)",
        "Normale prijs (abonnement)",
    ]
)


@dataclass
class ProcuriosMembershipRow:
    row_number: int
    debiteur_id: str
    debiteur_naam: str
    procurios_type: str
    payment_period: str
    start_date: str
    dues_rate: Optional[float]
    procurios_membership_id: str
    status: str  # Active | Cancelled | Expired
    cancellation_date: Optional[str]


# "1 Maand", "per 3 maanden", "kwartaal". Without a number only the singular counts as one.
_COUNTED_PERIOD = re.compile(
    r"(?:per )?(?:(?P<count>\d+) ?(?P<unit>maand(?:en)?|kwarta(?:al|len)|ja(?:ar|ren))"
    r"|(?P<single>maand|kwartaal|jaar))"
)
_MONTHS_PER_UNIT = {"maand": 1, "kwart": 3, "jaar": 12, "jaren": 12}
# The words that get_dues_schedule_template_from_payment_period() reads.
_PERIOD_WORD_BY_MONTHS = {1: "Maandelijks", 3: "Kwartaal", 6: "Halfjaar", 12: "Jaarlijks"}
_PERIOD_REMEDY = (
    "Use '1 Maand', '3 maanden', '1 Jaar' or, for a membership type that is billed per half year, '6 maanden', "
    "with the amount for that period, and import the row again; or make this membership by hand."
)

PRICE_COLUMNS = ("Normale prijs (type)", "Normale prijs (abonnement)")
# "2,50", "2.50", "1.234,50". One mark before three digits ("1.234") is 1234 or 1.234, so it does not match.
# No shared parser fits: they read "1.234" as 1.23, drop signs, or refuse 0 (SEPAInputValidator).
_AMOUNT = re.compile(
    r"(?:€|eur)? ?([0-9]+(?:[.,][0-9]{1,2})?|[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]{1,2}"
    r"|[0-9]{1,3}(?:,[0-9]{3})+\.[0-9]{1,2}) ?(?:€|eur)?"
)


class ProcuriosMembershipValidator:
    def __init__(self, today: Optional[date] = None):
        # Default to frappe's site-tz today, not Python's date.today() (server/process
        # tz): in the late-UTC window the two name different calendar days, which flips
        # a membership ending today between Expired and Active, and stamps a
        # cancellation date a day off (#628). Callers may still inject one.
        self._today = today or getdate()

    def check_required_columns(self, headers: List[str]) -> List[str]:
        present = set(headers)
        return [c for c in REQUIRED_COLUMNS if c not in present]

    def extract_membership_types(self, csv_data: List[Dict]) -> List[str]:
        seen = {(row.get("Type") or "").strip() for row in csv_data if None not in row}
        return sorted(t for t in seen if t)

    def validate_and_map(self, csv_data: List[Dict]) -> Tuple[List[ProcuriosMembershipRow], List[str]]:
        mapped: List[ProcuriosMembershipRow] = []
        errors: List[str] = []
        for idx, row in enumerate(csv_data, start=2):  # +1 header, 1-indexed
            try:
                mapped.append(self.map_row(row, idx))
            except ValueError as e:
                errors.append(str(e))
        return mapped, errors

    def map_row(self, row: Dict, row_num: int) -> ProcuriosMembershipRow:
        # The parser keeps the cells after the last header under None. An amount of 2,50 without quotes in a
        # comma-separated file is two cells: 2.00 would be billed, and the Id would be 50 (#4934).
        if None in row:
            raise ValueError(
                f"Row {row_num}: more cells than the header has columns, so the values may be in the wrong "
                'column. Put quotes around a value with a comma in it, for example "2,50", or save the file '
                "with semicolons and choose that delimiter, or remove the separator at the end of the row; "
                "then import the row again."
            )
        for col in REQUIRED_COLUMNS:
            if not (row.get(col) or "").strip():
                raise ValueError(f"Row {row_num}: required column '{col}' is empty")

        start_date = self._parse_date(row["Ingangsdatum"], row_num, "Ingangsdatum")
        opgezegd = (row.get("Opgezegd") or "").strip()
        einddatum = (row.get("Einddatum") or "").strip()

        status, cancellation_date = self._determine_status(opgezegd, einddatum)

        return ProcuriosMembershipRow(
            row_number=row_num,
            debiteur_id=row["Debiteur Id"].strip(),
            debiteur_naam=(row.get("Debiteur Naam") or "").strip(),
            procurios_type=row["Type"].strip(),
            # Only an active membership is billed; history is imported whatever its period and amount were.
            payment_period=(
                self._map_payment_period(row.get("Looptijd"), row_num) if status == "Active" else ""
            ),
            start_date=start_date,
            dues_rate=self._parse_rate(row, row_num) if status == "Active" else None,
            procurios_membership_id=row["Id"].strip(),
            status=status,
            cancellation_date=cancellation_date,
        )

    # ---- helpers ----

    def _determine_status(self, opgezegd: str, einddatum: str) -> Tuple[str, Optional[str]]:
        if opgezegd:
            cancelled = self._try_parse(opgezegd) or self._try_parse(einddatum) or self._today.isoformat()
            return "Cancelled", cancelled
        if einddatum:
            end = self._try_parse(einddatum)
            if end and date.fromisoformat(end) < self._today:
                return "Expired", end
        return "Active", None

    def _map_payment_period(self, looptijd: Optional[str], row_num: int) -> str:
        """The payment period as a word that the shared import code knows; an unsure one is a row error (#4934)."""
        shown = (looptijd or "").strip()
        if not shown:
            raise ValueError(
                f"Row {row_num}: column 'Looptijd' (payment period) is empty, so it is not known how often "
                f"the amount is due. {_PERIOD_REMEDY}"
            )
        text = " ".join(shown.lower().split())
        counted = _COUNTED_PERIOD.fullmatch(text)
        if counted:
            unit = counted["unit"] or counted["single"]
            word = _PERIOD_WORD_BY_MONTHS.get(int(counted["count"] or 1) * _MONTHS_PER_UNIT[unit[:5]])
        else:
            word = text.replace("half jaar", "halfjaar")
        if not word or not map_payment_period_to_billing_frequency(word, unknown=None):
            raise ValueError(
                f"Row {row_num}: payment period '{shown[:50]}' in column 'Looptijd' cannot be imported. "
                f"{_PERIOD_REMEDY}"
            )
        return word

    def _parse_rate(self, row: Dict, row_num: int) -> float:
        """The amount that this member pays; an unsure one is a row error, never the standard amount (#4934)."""
        found = {}
        for col in PRICE_COLUMNS:
            shown = (row.get(col) or "").strip()
            if not shown:
                continue
            match = _AMOUNT.fullmatch(" ".join(shown.lower().split()))
            if not match:
                raise ValueError(
                    f"Row {row_num}: amount '{shown[:50]}' in column '{col}' cannot be read with certainty. "
                    "Write it as 2,50 or 1234,50 and import the row again; or make this membership by hand."
                )
            # Only the last mark is the decimal one.
            number = re.sub(r"[.,](?=.*[.,])", "", match[1]).replace(",", ".")
            found[col] = (shown, float(number))
        if not found:
            raise ValueError(
                f"Row {row_num}: the file has no amount ('{PRICE_COLUMNS[0]}' and '{PRICE_COLUMNS[1]}' are "
                "empty). Fill in what this member pays per period and import the row again; or make this "
                "membership by hand."
            )
        if len({amount for _shown, amount in found.values()}) > 1:
            texts = " and ".join(f"'{shown[:50]}' in '{col}'" for col, (shown, _amount) in found.items())
            raise ValueError(
                f"Row {row_num}: the file has two different amounts: {texts}. Put what this member pays per "
                "period in both columns and import the row again; or make this membership by hand."
            )
        return next(iter(found.values()))[1]

    def _parse_date(self, value: str, row_num: int, field: str) -> str:
        try:
            return datetime.strptime(value.strip(), "%Y-%m-%d").date().isoformat()
        except (ValueError, AttributeError) as e:
            raise ValueError(f"Row {row_num}: invalid {field} '{value}': {e}") from e

    def _try_parse(self, value: str) -> Optional[str]:
        try:
            return datetime.strptime(value.strip(), "%Y-%m-%d").date().isoformat()
        except (ValueError, AttributeError):
            return None
