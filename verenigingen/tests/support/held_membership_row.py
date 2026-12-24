"""A second connection that holds an old Membership row for a moment while the member gets a new one (#4775)."""

import threading
import time
from contextlib import contextmanager
from unittest import mock

import frappe

from verenigingen.tests.membership.test_member_check_then_insert_4630 import _Session4630
from verenigingen.verenigingen.doctype.membership.membership import Membership


@contextmanager
def membership_row_held_during_insert(case, membership, seconds=1.2):
    """Hold the COMMITTED row `membership` from the moment a new Membership of the same member is inserted."""
    member = frappe.db.get_value("Membership", membership, "member")
    held = threading.Event()

    def hold(_session):
        frappe.db.sql("SELECT name FROM `tabMembership` WHERE name = %s FOR UPDATE", membership)
        held.set()
        time.sleep(seconds)

    holder = _Session4630(frappe.local.site, hold)
    real = Membership.before_insert

    def before_insert(doc):
        if doc.member == member and not holder.ident:
            holder.start()
            case.assertTrue(held.wait(20), repr(holder.error))
        return real(doc)

    # Mock justified: call-through spy that only times the other session; the real code runs.
    with mock.patch.object(Membership, "before_insert", before_insert):
        try:
            yield
        finally:
            if holder.ident:
                holder.join(20)
    case.assertTrue(held.is_set(), "the row was never held: the test would prove nothing")
