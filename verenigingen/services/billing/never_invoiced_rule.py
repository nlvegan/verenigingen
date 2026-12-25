"""Whether a member was ever invoiced, for the members who are not billed for the past (#4023).

ONE rule, used by the data patch and by the coverage report, so the two cannot give different answers:

* Only a submitted invoice with coverage dates is a bill. A draft is not (it may never be sent), and a
  cancelled one never was. A draft that is submitted later makes the member an invoiced member from
  then on, and nothing is billed twice meanwhile: the catch-up refuses a period that overlaps a draft.
* On a Customer used by one member every invoice is that member's. On a Customer shared with another
  member only an invoice that names the member is proven to be theirs; an invoice naming the other
  member is the other member's, and one naming nobody is "not attributable" (see
  `unattributed_coverage`).
"""

import frappe

from verenigingen.utils.member_utils import member_solely_holds_customer


def has_own_submitted_invoice(member_name, customer, before=None) -> bool:
    """Whether the member has a submitted invoice of their own with coverage dates.

    `before`: only an invoice whose coverage starts before this date counts.
    """
    if not customer:
        return False
    filters = {"customer": customer, "docstatus": 1, "custom_coverage_start_date": ["is", "set"]}
    if before:
        filters["custom_coverage_start_date"] = ["<", before]
    if not member_solely_holds_customer(member_name, customer):
        filters["member"] = member_name
    return bool(frappe.db.exists("Sales Invoice", filters))


def unattributed_coverage(member_name, customer, before):
    """The span covered by submitted invoices on a SHARED customer that name no member, or None.

    These are neither proven to be this member's nor to be somebody else's: the report keeps the
    member on its list, counts only the periods after this span, and tells the treasurer to check.
    """
    if not customer or member_solely_holds_customer(member_name, customer):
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
