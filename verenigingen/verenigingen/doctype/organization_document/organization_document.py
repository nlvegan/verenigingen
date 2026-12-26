# Copyright (c) 2025, Veganisme.org and contributors
# For license information, please see license.txt

"""
Organization Document DocType

Unified document storage for Chapters, Teams, and Movements.
Replaces the need for separate child tables per organization type.

Permission Model:
- Chapter documents: Only board members can create/edit
- Team documents: All team members can create/edit
- Movement documents: All active movement members can create/edit

File Organization:
Documents are stored in hierarchical paths:
/documents/{org_type}s/{org_name}/{category}/{year}/{filename}
"""

import os

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate, today

from verenigingen.utils.jinja_safe_url import safe_url
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


class OrganizationDocument(Document):
    """Organization Document for Chapters, Teams, and Movements"""

    # Allowed file extensions for document uploads
    ALLOWED_EXTENSIONS = {
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".jpg",
        ".jpeg",
        ".png",
        ".txt",
        ".odt",
        ".ods",
    }

    def validate(self):
        """Validate document before save"""
        self._validate_organization_reference()
        self._validate_file_url_scheme()
        self._validate_file_extension()
        self._normalize_applies_on_precision()
        self._populate_metadata_fields()
        self._validate_upload_permission()
        self._validate_document_file_access()

    def before_save(self):
        """Actions before saving"""
        self._organize_file_storage()

    def _validate_organization_reference(self):
        """Ensure exactly one organization reference is set based on type"""
        org_type = self.organization_type

        if org_type == "Chapter":
            if not self.chapter:
                frappe.throw(_("Chapter is required when Organization Type is Chapter"))
            # Clear other refs
            self.team = None
            self.movement = None
        elif org_type == "Team":
            if not self.team:
                frappe.throw(_("Team is required when Organization Type is Team"))
            self.chapter = None
            self.movement = None
        elif org_type == "Movement":
            if not self.movement:
                frappe.throw(_("Movement is required when Organization Type is Movement"))
            self.chapter = None
            self.team = None
        else:
            frappe.throw(_("Invalid Organization Type"))

    def _validate_file_url_scheme(self):
        """Refuse a script-scheme URL (#3380): the board pages bind document_file into an href.

        Uses the #2884 allowlist, so /files/... and /private/files/... pass unchanged.
        """
        if self.document_file and not safe_url(self.document_file):
            frappe.throw(_("Document File must be an uploaded file or an http(s) link."))

    def _validate_file_extension(self):
        """Validate that the uploaded file has an allowed extension"""
        if not self.document_file:
            return

        file_ext = os.path.splitext(self.document_file.lower())[1]
        if file_ext and file_ext not in self.ALLOWED_EXTENSIONS:
            allowed_list = ", ".join(sorted(self.ALLOWED_EXTENSIONS))
            frappe.throw(
                _("File type '{0}' is not allowed. Accepted types: {1}").format(file_ext, allowed_list)
            )

    def _normalize_applies_on_precision(self):
        """Snap applies_on to match applies_on_precision.

        Month → day = 1; Year → month = 1, day = 1. Day → no change.
        Mirrors the JS form handlers so REST/API callers can't bypass.
        Skipped when applies_on is unset.
        """
        if not self.applies_on:
            return

        d = getdate(self.applies_on)
        precision = self.applies_on_precision or "Day"

        if precision == "Month" and d.day != 1:
            self.applies_on = d.replace(day=1)
        elif precision == "Year" and (d.month != 1 or d.day != 1):
            self.applies_on = d.replace(month=1, day=1)

    # Fields the server owns: who uploaded, when, the content hash and the MijnRood source folder.
    SERVER_OWNED_FIELDS = ("uploaded_by", "upload_date", "file_hash", "source_folder_id")

    def _populate_metadata_fields(self):
        """Set the server-owned metadata on insert and keep it unchanged afterwards.

        A caller cannot choose these values. The server flows that legitimately own them (the portal
        upload and the MijnRood document import) set ``flags.server_metadata`` on the document, which
        a request cannot do.
        """
        trusted = bool(self.flags.server_metadata)
        if self.is_new():
            if not trusted:
                self.uploaded_by = frappe.session.user
                self.upload_date = today()
                self.file_hash = None
                self.source_folder_id = 0
            else:
                self.upload_date = self.upload_date or today()
                self.uploaded_by = self.uploaded_by or frappe.session.user
            return

        if trusted:
            return
        before = self.get_doc_before_save()
        for fieldname in self.SERVER_OWNED_FIELDS:
            self.set(fieldname, before.get(fieldname))

    def _organizations_to_authorise(self):
        """(type, name) pairs the caller must be allowed to upload to: where the document is going
        and, for a saved document, where it is now."""
        pairs = [self._organization_of(self)]
        if not self.is_new():
            pairs.append(self._organization_of(self.get_doc_before_save()))
        return list(dict.fromkeys(pairs))

    @staticmethod
    def _organization_of(doc):
        field = {"Chapter": "chapter", "Team": "team", "Movement": "movement"}.get(doc.organization_type)
        return (doc.organization_type, doc.get(field) if field else None)

    def _validate_upload_permission(self):
        """
        The session user must pass DocumentPortalService.can_upload_to (the portal's own rule:
        administrators, active board member, active team member, active movement member) for the
        organization the document is saved to AND, for a saved document, the one it had before.
        """
        from verenigingen.services.document.document_portal_service import get_document_portal_service

        service = get_document_portal_service()
        for organization_type, organization_name in self._organizations_to_authorise():
            if not service.can_upload_to(frappe.session.user, organization_type, organization_name):
                self._throw_not_entitled(organization_type, organization_name)

    @staticmethod
    def _throw_not_entitled(organization_type, organization_name):
        if organization_type == "Chapter":
            frappe.throw(
                _("You must be an active board member of {0} to upload documents").format(organization_name)
            )
        elif organization_type == "Team":
            frappe.throw(
                _("You must be an active member of team {0} to upload documents").format(organization_name)
            )
        frappe.throw(
            _("You must be an active member of movement {0} to upload documents").format(organization_name)
        )

    def _validate_document_file_access(self):
        """A stored file may be attached only if the caller uploaded it or may already read it.

        Saving the document links the file to it, and the file then follows the document's read
        permission, so a file the caller cannot read must not be nameable here. An http(s) link
        names no stored file (the desk uploader offers web links). Unchanged values are not re-checked.
        """
        value = self.document_file
        if not value or value.lower().startswith(("http://", "https://")):
            return
        if not self.is_new() and value == self.get_doc_before_save().document_file:
            return
        user = frappe.session.user
        if user == "Administrator":
            return
        for file_name in frappe.get_all("File", filters={"file_url": value}, pluck="name"):
            if frappe.has_permission("File", "read", doc=file_name, user=user):
                return
        frappe.throw(_("Document File must be a file you uploaded or may read."))

    def _organize_file_storage(self):
        """
        Organize file into hierarchical storage structure.

        Path: /documents/{org_type}s/{org_name}/{category}/{year}/{filename}
        """
        if not self.document_file:
            return

        # Skip if already in organized structure
        if (
            "/documents/" in self.document_file
            and f"/{self.organization_type.lower()}s/" in self.document_file
        ):
            return

        try:
            from verenigingen.utils.file_storage import organize_organization_document

            org_name = self._get_organization_name()
            year = self._extract_year_from_document_name()

            new_file_url = organize_organization_document(
                file_url=self.document_file,
                organization_type=self.organization_type,
                organization_name=org_name,
                category=self.document_type or "Other",
                year=year,
            )

            if new_file_url and new_file_url != self.document_file:
                self.document_file = new_file_url

        except Exception as e:
            # Log but don't block save - file remains in original location
            frappe.log_error(
                f"Failed to organize document file: {str(e)}",
                "Organization Document File Organization Error",
            )

    def _get_organization_name(self) -> str:
        """Get the organization name based on type"""
        if self.organization_type == "Chapter":
            return self.chapter
        elif self.organization_type == "Team":
            return self.team
        elif self.organization_type == "Movement":
            return self.movement
        return "unknown"

    def _extract_year_from_document_name(self) -> str:
        """Extract year from document name, or return 'Other' if not found.

        Delegates to shared date_extraction utility for comprehensive
        pattern matching (ISO, European, Dutch month names, etc.).
        """
        from verenigingen.utils.date_extraction import extract_year_from_text

        return extract_year_from_text(self.document_name or "", default="Other")

    def get_organization_display_name(self) -> str:
        """Get a human-readable organization name for display"""
        org_name = self._get_organization_name()
        return f"{self.organization_type}: {org_name}"


READ_PERMISSION_TYPES = ("read", "select", "print", "email", "export", "report")
ORGANIZATION_FIELDS = {"Chapter": "chapter", "Team": "team", "Movement": "movement"}


def has_permission(doc, ptype=None, user=None):
    """Reading follows the portal's viewing rule (``DocumentPortalService.viewing_scope``).

    Only denies: write, create and delete stay with the DocType permissions and the upload rule.
    A document without an organization belongs to nobody, so only the users who see every
    organization may read it.
    """
    if ptype not in READ_PERMISSION_TYPES or not doc.get("organization_type"):
        return True

    from verenigingen.services.document.document_portal_service import get_document_portal_service

    service = get_document_portal_service()
    user = user or frappe.session.user
    field = ORGANIZATION_FIELDS.get(doc.get("organization_type"))
    organization_name = doc.get(field) if field else None
    if not organization_name:
        return service.viewing_scope(user) is None
    return service.can_view_organization_documents(user, doc.organization_type, organization_name)


def has_file_permission(doc, ptype=None, user=None):
    """File ``has_permission`` hook: a private File row whose url an Organization Document uses follows that
    document's viewing rule, whatever the row is attached to.

    A portal upload leaves a second row for the same url on the Chapter, Team or Movement, and Frappe serves a
    file when any row with its url is readable. Only denies, like every controller hook: the uploader, public
    files, files no document uses and administrators are left to Frappe's own check, and a url used by several
    documents is readable when one of them is. When the lookup itself fails the row is refused.
    """
    user = user or frappe.session.user
    if (
        ptype not in READ_PERMISSION_TYPES
        or user == "Administrator"
        or not doc.get("is_private")
        or not doc.get("file_url")
        or doc.get("owner") == user
    ):
        return True
    try:
        documents = frappe.get_all(
            "Organization Document",
            filters={"document_file": doc.get("file_url")},
            fields=["organization_type", "chapter", "team", "movement"],
        )
        return not documents or any(_may_read_document_row(row, user) for row in documents)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception:  # swallow-ok: caller-checks (False refuses the row: fail closed)
        frappe.log_error(
            title="Organization Document file permission check failed",
            message=frappe.get_traceback(),
        )
        return False


def _may_read_document_row(row, user):
    """The Organization Document ``has_permission`` rule for one lookup row (no organization type: nobody's)."""
    if not row.organization_type:
        from verenigingen.services.document.document_portal_service import get_document_portal_service

        return get_document_portal_service().viewing_scope(user) is None
    return has_permission(row, "read", user)


def _scope_clause(scope, table):
    """SQL for "the document belongs to an organization in ``scope``" on ``table`` (never empty)."""
    clauses = []
    for organization_type, field in ORGANIZATION_FIELDS.items():
        names = sorted(scope[organization_type])
        if names:
            values = ", ".join(frappe.db.escape(name) for name in names)
            clauses.append(
                f"({table}.`organization_type` = {frappe.db.escape(organization_type)}"
                f" AND {table}.`{field}` IN ({values}))"
            )
    return f"({' OR '.join(clauses)})" if clauses else "1=0"


def get_permission_query_conditions(user=None, doctype=None):
    """List queries show only the documents of organizations the user may view (same scope as above)."""
    from verenigingen.services.document.document_portal_service import get_document_portal_service

    scope = get_document_portal_service().viewing_scope(user or frappe.session.user)
    if scope is None:
        return ""
    return _scope_clause(scope, "`tabOrganization Document`")


def get_file_permission_query_conditions(user=None, doctype=None):
    """File rows of Organization Documents follow that document's viewing rule.

    That covers the row attached to the document and the row a portal upload leaves on the organization
    itself (Chapter, Team or Movement) under the same url. Every other File row, and a user's own uploads,
    are untouched. Without this the File list showed the name, URL and parent of files of documents the
    user may not read.
    """
    user = user or frappe.session.user
    if not (
        frappe.db.exists("File", {"attached_to_doctype": "Organization Document"})
        or frappe.db.exists("Organization Document")
    ):
        return ""

    from verenigingen.services.document.document_portal_service import get_document_portal_service

    scope = get_document_portal_service().viewing_scope(user)
    if scope is None:
        return ""
    organization_types = ", ".join(frappe.db.escape(t) for t in ORGANIZATION_FIELDS)
    # Join form on purpose: "file_url IN (SELECT ... FROM Organization Document)" is re-run per File row (the
    # column has no index), 60-100 s for 5,000 documents; the join through File's file_url index is
    # materialized once.
    hidden_organization_rows = (
        "SELECT `hidden_file`.`name` FROM `tabFile` `hidden_file` JOIN `tabOrganization Document` "
        "ON `tabOrganization Document`.`document_file` = `hidden_file`.`file_url` "
        f"WHERE `hidden_file`.`attached_to_doctype` IN ({organization_types}) "
        f"AND NOT {_scope_clause(scope, '`tabOrganization Document`')}"
    )
    conditions = [
        "`tabFile`.`attached_to_doctype` IS NULL",
        # Not the document's own rows, and not an organization row whose url a document out of scope uses.
        "(`tabFile`.`attached_to_doctype` <> 'Organization Document' "
        f"AND `tabFile`.`name` NOT IN ({hidden_organization_rows}))",
        f"`tabFile`.`owner` = {frappe.db.escape(user)}",
    ]
    if any(scope.values()):
        conditions.append(
            "`tabFile`.`attached_to_name` IN (SELECT `name` FROM `tabOrganization Document` "
            f"WHERE {_scope_clause(scope, '`tabOrganization Document`')})"
        )
    return f"({' OR '.join(conditions)})"
