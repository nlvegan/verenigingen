"""In-process relabel of the site, shared by the #3492 rate-limit tests."""

from unittest.mock import patch

import frappe


def as_other_site_db(db_name):
    """Context manager: the value ``frappe.cache.make_key`` prefixes keys with becomes ``db_name``."""
    return patch.dict(frappe.local.conf, {"db_name": db_name})
