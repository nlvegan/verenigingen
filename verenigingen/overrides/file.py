"""File override: the download check asks the app's File permission hook as well.

Frappe's ``File.is_downloadable`` calls its own module-level ``has_permission`` directly, so the
``has_permission`` hooks registered for File (which only ``frappe.has_permission`` consults) never decided a
download. A file is downloadable when Frappe's check passes and the app's hook agrees.
"""

from frappe.core.doctype.file.file import File as StandardFile

from verenigingen.verenigingen.doctype.organization_document.organization_document import has_file_permission


class File(StandardFile):
    def is_downloadable(self):
        return super().is_downloadable() and has_file_permission(self, "read")
