"""Refuse a file in which it is not certain which column holds a value that is read.

- One name occurs twice (#4767, #4771): csv.DictReader and dict(zip()) keep the last of two equal
  names, and pandas gives the first one the name, so a row could be booked on another customer or
  with another amount.
- Two names fill one field (#4798): see differing_columns_message.
- A name only resembles one that is read (#4799): see refuse_resembling_columns.
- A comma in a value shifts the cells of one row (#4720, #4799): see misplaced_cell_reason.
"""

import re
from difflib import SequenceMatcher
from typing import Iterable, List, Mapping, Optional, Sequence

from frappe import _
from frappe.utils import escape_html

# What the cell after a whole amount looks like when it is the rest of that amount ('42,50',
# '1,250.00', '42,50 EUR') or the amount itself, because a comma split an earlier text ('Dues, 2025,1250').
# A year or any other text is a description.
REST_OF_AMOUNT = r"(?i)(?!20\d\d$)\d+$|\d+[.,]\d{1,2}$|\d+([.,]\d{1,2})?\s*(eur\b|euro\b|€)"


class RepeatedColumnError(ValueError):
    """The message is written for the user and names the column."""


def column_look(name: str) -> str:
    """The name as the user sees it: without case or surrounding spaces, quotes or a BOM."""
    return name.strip(" \t\u00a0\ufeff\"'").casefold()


def canonical_header(header: Sequence[str], read: Iterable[str]) -> List[str]:
    """The header in which each name that looks like one in `read` is spelled as it is there."""
    spelling = {column_look(column): column for column in read}
    return [spelling.get(column_look(name), name) for name in header]


def unknown_columns(header: Sequence[str], known: Iterable[str]) -> List[str]:
    """The names in a canonical header that the importer does not know, to show them to the user."""
    known = set(known)
    return [name.strip() for name in header if name.strip() and name not in known]


def refuse_resembling_columns(header: Sequence[str], resembling: Mapping[str, str], consequence: str) -> None:
    """Raise when a column is missing from a canonical header but another name resembles it (#4799).

    Without this the column is ignored and every row gets a default, such as the global amount.
    `resembling` gives for each column a pattern of other names for it, matched on the letters and
    digits only. A name that contains the column's own name or is a likely typo of it also counts.
    The name is not escaped in the message: the pages that use this do that when they show it.
    """
    for column, other_names in resembling.items():
        if column in header:
            continue
        wanted = re.sub(r"[\W_]", "", column)
        for name in header:
            look = re.sub(r"[\W_]", "", name.casefold())
            typo = SequenceMatcher(None, look, wanted).ratio() >= 0.8
            if typo or wanted in look or re.search(other_names, look):
                raise RepeatedColumnError(
                    _(
                        "The column '{0}' is not read, but it looks like the '{1}' column. {2} Give it "
                        "the name {1} if it is that column, or remove it, and upload the file again."
                    ).format(name.strip(), column, consequence)
                )


def differing_columns_message(columns: Iterable[str], consequence: str) -> str:
    """For one row in which two columns that fill the same field hold different values (#4798)."""
    return _(
        "The columns {0} are read as the same field but hold different values, so it is not certain "
        "which one is right. {1} Empty or remove the wrong one."
    ).format(", ".join(f"'{escape_html(column.strip())}'" for column in columns), consequence)


def misplaced_cell_reason(header: Sequence[str], fields: Sequence[str]) -> Optional[str]:
    """Why the cells of a row are not all under their own column, or None. Empty extra cells are fine."""
    if any(value.strip() for value in fields[len(header) :]):
        return _("the row has {0} fields, the header has {1}").format(len(fields), len(header))
    if any(value.strip() for name, value in zip(header, fields) if not name.strip()):
        return _("the row has a value in a column without a name")
    return None


def amount_split_reason(amount: str, next_cell: str, decimals: str) -> Optional[str]:
    """Why a whole amount and the cell after it may be one amount, such as '42,50'; or None.

    `decimals` is the pattern that the start of the next cell then matches.
    """
    if re.fullmatch(r"[+-]?\d+", amount) and re.match(decimals, next_cell):
        return _("the amount may be split by a comma: '{0},{1}'").format(amount, next_cell)
    return None


def shifted_row_message(header: Sequence[str], fields: Sequence[str]) -> Optional[str]:
    """Why a row of an uploaded payment file is refused because a comma shifted its cells, or None."""
    reason = misplaced_cell_reason(header, fields)
    if not reason and "amount" in header:
        cells = [value.strip() for value in fields[header.index("amount") :]] + ["", ""]
        reason = amount_split_reason(cells[0], cells[1], REST_OF_AMOUNT)
    if not reason:
        return None
    # Not "put the amount in quotes": the pages do not read "42,50" as an amount either.
    return _(
        "The row was refused: {0}. Write the amount with a point and two decimals, such as 25.00, and "
        "put a text with a comma in quotes"
    ).format(reason)


def refuse_repeated_columns(
    header: Sequence[str],
    read: Sequence[str],
    consequence: str,
    rows: Optional[List[Sequence[str]]] = None,
) -> None:
    """Raise RepeatedColumnError when a column in `read` occurs twice in `header`.

    Names that differ only in case or in surrounding spaces, quotes or a BOM look the same to the
    user and count as a repeat. `read` holds the names as the importer looks them up: a name that is
    not in the header is not read, so its look-alikes are not checked.

    `consequence` is a translated sentence that says what was not done. With `rows` (the data rows as
    lists), a repeat is accepted when both columns hold the same value on every row.
    """
    names = [column_look(name) for name in header]
    for column in read:
        look = column_look(column)
        positions = [i for i, name in enumerate(names) if name == look]
        if column not in header or len(positions) < 2:
            continue
        if rows is not None and all(_cells_agree(row, positions) for row in rows):
            continue
        raise RepeatedColumnError(
            _(
                "The '{0}' column occurs more than once (columns {1}), so it is not certain which "
                "value is right. {2} Remove the extra column and upload the file again."
            ).format(escape_html(column), ", ".join(str(i + 1) for i in positions), consequence)
        )


def _cells_agree(row: Sequence[str], positions: List[int]) -> bool:
    # A row that is too short has no value in its last columns.
    return len({str(row[i]).strip() if i < len(row) else "" for i in positions}) == 1
