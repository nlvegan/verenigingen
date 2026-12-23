"""Drop cached documents that migrate patches rewrite with raw SQL (#4306)."""

import frappe

# Documents read through ``frappe.get_cached_doc`` whose patches write the table directly. A raw
# UPDATE/INSERT does not invalidate the cache entry, and frappe's migrate clears the cache BEFORE
# patches run, so a worker that re-cached mid-migrate would serve the pre-patch value for up to the
# 3600 s TTL. Add a doctype here when a patch writes its rows raw.
PATCHED_CACHED_DOCTYPES = (
    "Verenigingen Email Configuration",  # raw UPDATE `tabEmail Notification Type` in ~9 patches (#4258)
    "Verenigingen Payments Settings",  # raw INSERT/UPDATE `tabSingles` in the v1_0/v2_1 settings patches
)


def clear_patched_config_caches():
    """after_migrate: runs after every patch, so it also covers patches not yet written."""
    for doctype in PATCHED_CACHED_DOCTYPES:
        frappe.clear_document_cache(doctype, doctype)
