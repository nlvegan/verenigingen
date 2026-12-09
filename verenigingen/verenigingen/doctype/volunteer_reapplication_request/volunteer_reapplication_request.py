# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt
from frappe.model.document import Document


class VolunteerReapplicationRequest(Document):
    """A dormant volunteer's re-application, parked until the link mailed to the volunteer's stored
    address is followed (#3067). Single use: following the link deletes the row."""
