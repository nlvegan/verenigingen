"""Pin the three places "which company" is read from (#3901), and put them back.

``settings_utils.resolve_company`` reads Verenigingen Settings.company, then the Global
default company, then the user's default Company. Settings and the Global default are
real rows, written here and restored on exit. The user default is fed through the
framework's own ``frappe.defaults.get_user_default`` seam by default: the framework only
serves it through a User Permission row (``is_default=1``) of the SESSION user, and building
that user and permission for each of the table's rows is far slower for no extra coverage.
One test builds the real row (``REAL_USER_DEFAULT`` leaves the seam alone) to prove the
shortcut is faithful.
A name that is not a Company row (``MISSING_COMPANY``) stands for a company deleted after
it was configured.

The pinned Global default is an UNCOMMITTED row, and the framework serves defaults from one
Redis key per site that every process of the bench shares. A worker that runs a job of the
site meanwhile (the donation webhook enqueues one) stores the committed default under that
key, and the pinning test then read the worker's answer instead of its own row (#5044). So
while a pin is held, this process reads the Global defaults from its own transaction.
"""

from contextlib import contextmanager
from unittest.mock import patch

import frappe

MISSING_COMPANY = "No Such Company 3901"
REAL_USER_DEFAULT = object()
GLOBAL_DEFAULTS_CACHE_KEY = "defaults::__default"  # frappe.defaults.get_defaults_for


def _settings_company():
    return frappe.db.get_single_value("Verenigingen Settings", "company")


def write_global_default(company):
    if company:
        frappe.defaults.set_global_default("company", company)
    else:
        frappe.defaults.clear_default("company", parent="__default")


@contextmanager
def global_defaults_read_from_own_transaction():
    """Answer "not cached" for the Global defaults key, so ``frappe.defaults`` reads the rows."""
    cached = frappe.client_cache.get_value

    def uncached_global_defaults(key, *args, **kwargs):
        if key == GLOBAL_DEFAULTS_CACHE_KEY:
            return None
        return cached(key, *args, **kwargs)

    with patch.object(frappe.client_cache, "get_value", uncached_global_defaults):
        yield


@contextmanager
def pinned_company_sources(settings=None, global_default=None, user_default=None):
    """Set Settings.company / the Global default / the user default, blank for None."""
    with global_defaults_read_from_own_transaction():
        saved_settings = _settings_company()
        saved_global = frappe.defaults.get_global_default("company")
        frappe.db.set_single_value("Verenigingen Settings", "company", settings or "")
        write_global_default(global_default)
        try:
            if user_default is REAL_USER_DEFAULT:
                yield
            else:
                with patch.object(frappe.defaults, "get_user_default", return_value=user_default):
                    yield
        finally:
            frappe.db.set_single_value("Verenigingen Settings", "company", saved_settings or "")
            write_global_default(saved_global)
