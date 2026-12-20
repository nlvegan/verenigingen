# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
Ponto Mixed Account Audit (#2128, follow-up to #2125).

Read-only. Lists every Bank Account whose Bank Transactions

  (a) carry more than one distinct, non-empty ``custom_ponto_account_id``, or
  (b) are in a currency different from the linked GL Account's
      ``account_currency``.

The #2125 pause only sees mappings; history left by two runs of the old
retrieval code lives in the Bank Transactions, which nothing else inspects.
Cleanup is left to staff. Cancelled transactions (docstatus 2) are ignored.
"""

import frappe
from frappe import _

# The roles that manage Ponto Settings (see ponto_settings.json), minus the
# webhook-only service role.
ALLOWED_ROLES = ("System Manager", "Verenigingen Administrator")


def execute(filters=None):
    frappe.only_for(ALLOWED_ROLES)
    return get_columns(), get_data()


def get_columns():
    return [
        {
            "fieldname": "bank_account",
            "label": _("Bank Account"),
            "fieldtype": "Link",
            "options": "Bank Account",
            "width": 220,
        },
        {
            "fieldname": "gl_account",
            "label": _("GL Account"),
            "fieldtype": "Link",
            "options": "Account",
            "width": 220,
        },
        {"fieldname": "gl_currency", "label": _("GL Currency"), "fieldtype": "Data", "width": 90},
        {"fieldname": "ponto_account_count", "label": _("Ponto Accounts"), "fieldtype": "Int", "width": 100},
        {
            "fieldname": "ponto_account_ids",
            "label": _("Ponto Account IDs (count)"),
            "fieldtype": "Small Text",
            "width": 320,
        },
        {
            "fieldname": "mismatched_currency_count",
            "label": _("Mismatching Transactions"),
            "fieldtype": "Int",
            "width": 120,
        },
        {
            "fieldname": "mismatched_currencies",
            "label": _("Mismatching Currencies (count)"),
            "fieldtype": "Data",
            "width": 220,
        },
    ]


def get_data():
    groups = _transaction_groups()
    by_account = {}
    for g in groups:
        by_account.setdefault(g.bank_account, []).append(g)
    gl_currencies = _gl_currencies(by_account)

    rows = []
    for bank_account in sorted(by_account):
        gl_account, gl_currency = gl_currencies.get(bank_account, (None, None))
        ponto_ids = _sum_by(by_account[bank_account], "custom_ponto_account_id")
        foreign = {
            c: n
            for c, n in _sum_by(by_account[bank_account], "currency").items()
            if gl_currency and c != gl_currency
        }
        if len(ponto_ids) < 2 and not foreign:
            continue
        rows.append(
            {
                "bank_account": bank_account,
                "gl_account": gl_account,
                "gl_currency": gl_currency,
                "ponto_account_count": len(ponto_ids),
                "ponto_account_ids": _format_counts(ponto_ids) if len(ponto_ids) > 1 else "",
                "mismatched_currency_count": sum(foreign.values()),
                "mismatched_currencies": _format_counts(foreign),
            }
        )
    return rows


def _transaction_groups():
    return frappe.get_all(
        "Bank Transaction",
        filters={"docstatus": ["<", 2], "bank_account": ["is", "set"]},
        fields=["bank_account", "custom_ponto_account_id", "currency", {"COUNT": "name", "as": "n"}],
        group_by="bank_account, custom_ponto_account_id, currency",
        order_by=None,
    )


def _gl_currencies(by_account):
    out = {}
    for ba in frappe.get_all(
        "Bank Account", filters={"name": ["in", list(by_account)]}, fields=["name", "account"]
    ):
        currency = frappe.db.get_value("Account", ba.account, "account_currency") if ba.account else None
        out[ba.name] = (ba.account, currency)
    return out


def _sum_by(groups, key):
    """Counts per non-empty value of ``key`` (an empty id/currency is not a distinct value)."""
    totals = {}
    for g in groups:
        value = (g.get(key) or "").strip()
        if value:
            totals[value] = totals.get(value, 0) + g.n
    return totals


def _format_counts(counts):
    return ", ".join(f"{k} ({v})" for k, v in sorted(counts.items()))
