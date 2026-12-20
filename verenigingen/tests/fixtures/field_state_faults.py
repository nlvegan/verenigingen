"""Field-state fault fixtures: real save failures without mocking a business method (#4369, #4552)."""

from contextlib import contextmanager

import frappe


@contextmanager
def field_refused_after_submit(doctype, fieldname):
    """Make ``doctype.fieldname`` refuse changes after submit, as it did before it was allow_on_submit.

    Flips the cached Meta only, never the Custom Field row: a writer that commits would otherwise
    leave the site's real field broken for every later run.
    """
    field = frappe.get_meta(doctype).get_field(fieldname)
    original = field.allow_on_submit
    field.allow_on_submit = 0
    try:
        yield
    finally:
        field.allow_on_submit = original
