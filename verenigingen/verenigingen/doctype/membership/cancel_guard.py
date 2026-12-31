"""Cancel is only for a Membership that was made by mistake and has no invoices (#5083).

A membership with invoices ends through a termination request, which keeps the document submitted.
"Cancel All" cancels the linked invoices, paid ones too, BEFORE the membership, so `before_cancel` alone
comes too late there: by then the invoices read as cancelled. `cancel_all_linked_docs` below therefore
overrides Frappe's method (hooks/whitelisted_methods.py) and refuses before anything is cancelled.
"""

import frappe
from frappe import _
from frappe.desk.form import linked_with
from frappe.utils import getdate

from verenigingen.utils.status_transition_guard import MEMBERSHIP_CANCEL_FOR_DELETION, in_server_context

_ENDED = ("Cancelled", "Expired")


def refuse_cancel_of_billed_membership(membership):
    """Throw when the Membership (a document or a row with the same fields) has an invoice."""
    if in_server_context(MEMBERSHIP_CANCEL_FOR_DELETION, membership.name) or not _has_invoices(membership):
        return
    way_out = _(
        "If it was made by mistake: first have its invoices cancelled (a draft: deleted) by somebody who may "
        "do that, for example the treasurer."
    )
    if membership.status in _ENDED:
        message = _(
            "Membership {0} has ended and has invoices, so it cannot be cancelled. "
            "Cancel is only for a membership that was made by mistake and has no invoices."
        ).format(membership.name)
    else:
        # The button's labels are translated as the Member form shows them.
        message = _(
            "Membership {0} has invoices and cannot be cancelled. To end it, open the member and use "
            "{1} > {2}. Cancel is only for a membership that was made by mistake and has no invoices."
        ).format(membership.name, _("Member Actions"), _("Terminate Membership"))
    frappe.throw(f"{message} {way_out}", title=_("Cancel not possible"))


def _has_invoices(membership):
    """Draft and submitted ones count; a cancelled invoice does not."""
    live = {"docstatus": ["<", 2]}
    if frappe.db.exists("Sales Invoice", {**live, "membership": membership.name}):
        return True

    # Invoices without the link: the ones of this membership's dues schedule, or the member's membership
    # invoices. Only from the start date on: a rejoining member keeps the Customer, and a reused dues
    # schedule keeps the invoices of the earlier membership.
    sources = []
    schedules = frappe.get_all(
        "Membership Dues Schedule", {"membership": membership.name, "is_template": 0}, pluck="name"
    )
    if schedules:
        sources.append({"membership_dues_schedule_display": ["in", schedules]})
    customer = membership.member and frappe.db.get_value("Member", membership.member, "customer")
    if customer:
        sources.append({"customer": customer, "is_membership_invoice": 1})
    for source in sources:
        rows = frappe.get_all(
            "Sales Invoice",
            {**live, **source, "membership": ["is", "not set"]},
            ["member", "membership_dues_schedule_display", "custom_coverage_start_date", "posting_date"],
        )
        if any(
            getdate(row.custom_coverage_start_date or row.posting_date) >= getdate(membership.start_date)
            and not _is_of_another_member(row, membership.member, customer)
            for row in rows
        ):
            return True
    return False


def _is_of_another_member(invoice, member, customer):
    """Whether an invoice without the link is surely somebody else's: members can share a Customer.

    The dues schedule says whose it is. `Sales Invoice.member` is fetched from `Customer.member`, so on a
    shared Customer that name can stand on anybody's invoice: it does not say it is another's.
    """
    schedule = invoice.membership_dues_schedule_display
    scheduled = schedule and frappe.db.get_value("Membership Dues Schedule", schedule, "member")
    if scheduled:
        return scheduled != member
    if not invoice.member or invoice.member == member:
        return False
    return invoice.member != frappe.db.get_value("Customer", customer, "member")


@frappe.whitelist()
def cancel_all_linked_docs(
    docs: str | list | None = None,
    ignore_doctypes_on_cancel_all: str | list[str] | None = None,
    root_doctype: str | None = None,
    root_name: str | None = None,
):
    """Frappe's "Cancel All", after every Membership in it has been checked."""
    names = [doc.get("name") for doc in frappe.parse_json(docs) or [] if doc.get("doctype") == "Membership"]
    if root_doctype == "Membership":
        names.append(root_name)
    for name in names:
        membership = frappe.db.get_value(
            "Membership", name, ["name", "member", "status", "start_date", "docstatus"], as_dict=True
        )
        if membership and membership.docstatus == 1:
            # Also keeps the answer about its invoices from a user who may not cancel it.
            frappe.has_permission("Membership", "cancel", name, throw=True)
            refuse_cancel_of_billed_membership(membership)
    return linked_with.cancel_all_linked_docs(docs, ignore_doctypes_on_cancel_all, root_doctype, root_name)
