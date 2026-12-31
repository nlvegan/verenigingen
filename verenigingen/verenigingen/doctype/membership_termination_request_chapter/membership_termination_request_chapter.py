from frappe.model.document import Document


class MembershipTerminationRequestChapter(Document):
    """Child table (istable: 1) of Membership Termination Request.member_chapters: one row per
    chapter the member belonged to when the request was made. Written by the request itself at
    insert (set_member_chapters) and never after; see executed_request_read_scope for its reader."""
