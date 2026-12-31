# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class MovementMember(Document):
    def validate(self):  # child-validate-ok: runs when the row is saved or inserted on its own
        """A row saved on its own keeps its movement (a movement save does not run this)."""
        from verenigingen.services.movement.movement_rights import validate_movement_row

        validate_movement_row(self)
