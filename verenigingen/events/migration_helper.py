"""
Migration helper for transitioning to event-driven payment history updates

This module provides utilities to ensure smooth transition and backwards compatibility.
"""

import frappe
from frappe import _

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import development_only_api


@frappe.whitelist()
@development_only_api()
def test_event_system():
    """Test function to verify the event system is working.

    Restricted to System Manager in developer mode only — fires fake events
    that target non-existent documents.
    """
    if not frappe.conf.get("developer_mode"):
        frappe.throw("test_event_system is only available in developer mode")

    frappe.only_for([Roles.SYSTEM_MANAGER])

    try:
        # Create a test invoice submission event
        test_event_data = {
            "invoice": "TEST-INV-001",
            "customer": "TEST-CUSTOMER",
            "posting_date": frappe.utils.today(),
            "grand_total": 100.00,
            "status": "Unpaid",
        }

        # Import here to avoid circular imports
        from verenigingen.events.invoice_events import _emit_invoice_event

        # Emit test event
        _emit_invoice_event("invoice_submitted", test_event_data)

        return {
            "status": "success",
            "message": "Test event emitted successfully. Check background jobs for processing.",
        }

    except Exception as e:
        return {"status": "error", "message": str(e)}
