"""Seed ``frappe._messages`` for a website page's own JavaScript (#4277).

On a plain website page ``__()`` is the identity function: Frappe fills ``frappe._messages``
only on desk and in Web Forms (``web_form.py`` runs ``_()`` over a key list). A page that wants
translated JS strings does the same: pass its keys through ``page_js_messages`` in ``get_context``
and print the dict with ``| tojson`` before its script runs (see ``apply_for_membership.html``).
``tojson`` is Jinja's script-safe encoder (it writes ``<``, ``>``, ``&`` and ``'`` as ``\\uXXXX``),
so a translation containing ``</script>`` cannot close the block, and the template-escaping
validator accepts it without an allowlist entry.
"""

from frappe import _


def page_js_messages(keys):
    """Return ``{key: _(key)}`` for the page's JS keys (empty keys skipped)."""
    return {key: _(key) for key in keys if key}
