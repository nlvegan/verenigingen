"""Whether a member was ever invoiced, for the members who are not billed for the past (#4023).

ONE rule, used by the data patch and by the coverage report, so the two cannot give different answers:

* Only a submitted invoice with coverage dates is a bill. A draft is not (it may never be sent), and a
  cancelled one never was. A draft that is submitted later makes the member an invoiced member from
  then on. (The daily run still counts a draft's period as taken when it picks the next period, so
  nothing is billed twice meanwhile: see `CoverageCalculator.get_latest_coverage_end_date`.)
* On a Customer used by one member every invoice is that member's. On a Customer shared with another
  member only an invoice that names the member is proven to be theirs; an invoice naming the other
  member is the other member's, and one naming nobody is "not attributable" (see
  `unattributed_coverage`).
"""

import frappe

from verenigingen.utils.member_utils import member_solely_holds_customer


def _own_filters(member_name, customer, before, solely):
    filters = {"customer": customer, "docstatus": 1, "custom_coverage_start_date": ["is", "set"]}
    if before:
        filters["custom_coverage_start_date"] = ["<", before]
    if solely is None:
        solely = member_solely_holds_customer(member_name, customer)
    if not solely:
        filters["member"] = member_name
    return filters


def has_own_submitted_invoice(member_name, customer, before=None, solely=None) -> bool:
    """Whether the member has a submitted invoice of their own with coverage dates.

    `before`: only an invoice whose coverage starts before this date counts.
    `solely`: whether the member is the only holder of the customer, when the caller already knows
    (`member_solely_holds_customer`); it is looked up otherwise.
    """
    if not customer:
        return False
    return bool(frappe.db.exists("Sales Invoice", _own_filters(member_name, customer, before, solely)))


def own_submitted_spans(member_name, customer, before=None, solely=None):
    """[(start, end)] covered by the member's own submitted invoices (the same rule as above)."""
    if not customer:
        return []
    rows = frappe.get_all(
        "Sales Invoice",
        filters=_own_filters(member_name, customer, before, solely),
        fields=["custom_coverage_start_date", "custom_coverage_end_date"],
    )
    return [(row.custom_coverage_start_date, row.custom_coverage_end_date) for row in rows]


def unattributed_coverage(member_name, customer, before, solely=None):
    """The span covered by submitted invoices on a SHARED customer that name no member, or None.

    These are neither proven to be this member's nor to be somebody else's: the report keeps the
    member on its list, counts only the periods after this span, and tells the treasurer to check.
    """
    if solely is None:
        solely = member_solely_holds_customer(member_name, customer)
    if not customer or solely:
        return None
    row = frappe.db.sql(
        """
        SELECT MIN(custom_coverage_start_date), MAX(custom_coverage_end_date)
        FROM `tabSales Invoice`
        WHERE customer = %s AND docstatus = 1 AND IFNULL(member, '') = ''
          AND custom_coverage_start_date IS NOT NULL AND custom_coverage_start_date < %s
        """,
        (customer, before),
    )[0]
    return {"start": row[0], "end": row[1]} if row[0] and row[1] else None
