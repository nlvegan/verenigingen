# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""Billing a member and ending the membership take turns (#4996).

Both take the lock on the Member row first. That alone is not enough: MariaDB runs at REPEATABLE READ, so
whoever had to wait still reads the data of before the wait. `refuse_old_data` compares that with what is
committed now, and raises when it differs. MariaDB 11.6+ can raise by itself (1020, innodb_snapshot_isolation),
which arrives as the same QueryDeadlockError. The daily job then skips this member until the next run, and a
person is asked to try again.

Whoever holds the Member may not wait for another row (#4775): a form button holds its own row while it waits for
the Member. So everything after the Member is NOWAIT: a row that is in use raises QueryTimeoutError at once.
"""

import frappe
from frappe import _

LOCK_WAIT = 5  # seconds


def lock_member(member_name):
    """Take the lock, and be sure that this transaction reads the present end of the membership."""
    if not member_name:
        return
    frappe.db.sql(
        "SELECT name FROM `tabMember` WHERE name = %(member)s FOR UPDATE WAIT %(wait)s",
        {"member": member_name, "wait": LOCK_WAIT},
    )
    refuse_old_data(
        "Membership",
        "member",
        member_name,
        "docstatus, status, start_date, renewal_date, cancellation_date, cancellation_type",
    )
    refuse_old_data("Membership Termination Request", "member", member_name, "status, termination_date")


def refuse_old_data(doctype, column, value, fields, condition="TRUE"):
    """Lock the rows of `doctype` with this value, and raise when they are not what this transaction reads.

    `fields` and `condition` are SQL of the caller, never input of a user.
    """
    # Without the index a locking read of a small table locks every row, also those of other members.
    index = frappe.db.sql(
        f"SHOW INDEX FROM `tab{doctype}` WHERE Column_name = %s AND Seq_in_index = 1", column, as_dict=True
    )
    force = f"FORCE INDEX (`{index[0].Key_name}`)" if index else ""
    query = f"SELECT name, {fields} FROM `tab{doctype}` {force} WHERE `{column}` = %s AND {condition}"
    committed = frappe.db.sql(f"{query} FOR UPDATE NOWAIT", value)
    if sorted(committed, key=str) != sorted(frappe.db.sql(query, value), key=str):
        raise frappe.QueryDeadlockError(_("This was just changed by somebody else. Try again."))
