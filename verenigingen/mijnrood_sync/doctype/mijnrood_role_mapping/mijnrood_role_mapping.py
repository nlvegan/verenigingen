from frappe.model.document import Document


class MijnRoodRoleMapping(Document):
    def validate(self):  # child-validate-ok: runs when the row is saved or inserted on its own
        """Runs when the row is saved or inserted on its own, never in the parent's save: the
        same mapping guard the parent applies, see role_profile_mapping_row_guard."""
        from verenigingen.services.member.account.role_profile_mapping_row_guard import validate_mapping_row

        validate_mapping_row(self)
