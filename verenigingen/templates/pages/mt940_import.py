import frappe
from frappe import _

from verenigingen.verenigingen_payments.utils.mt940_import import require_import_permission


def get_context(context):
    """Get context for MT940 import page"""

    require_import_permission()

    context.title = _("Import MT940 Bank Statement")

    # Get company from Verenigingen Settings
    settings = frappe.get_single("Verenigingen Settings")
    if not settings.company:
        frappe.throw(_("Company not configured in Verenigingen Settings"))
    company = settings.company

    bank_accounts = frappe.get_all(
        "Bank Account",
        filters={"company": company},
        fields=["name", "account_name", "bank", "bank_account_no", "iban"],
        order_by="account_name",
    )

    context.bank_accounts = bank_accounts
    context.company = company

    return context
