"""Move the Ponto client private keys into protected (Password) storage.

`ibanity_private_key` and `signature_private_key` used to be Code fields, so their value sat in
`tabSingles` and came back through every document read. They are Password fields now: the value
lives encrypted in `__Auth`, and `tabSingles` holds only the all-asterisk mask Frappe itself writes.

For each field whose old storage still holds a real value this copies it into `__Auth` and replaces
the old value with the mask. The mask, not an empty string, is deliberate: a form save that finds an
empty Password field REMOVES its `__Auth` row. A raw value wins over an `__Auth` row found next to
it: until this patch ran, a document read served the raw value, so that is what mTLS was using.
Whitespace-only and masked values are not keys and are left alone.

Ponto Settings tracks changes, and every form save of a key on the old schema wrote the key text into
a `tabVersion` row (a later row holds both the old and the new key). Those entries are removed from
the version data; the rest of each row is kept, and a row left with nothing is deleted.

Idempotent: a second run finds nothing to move or remove. No value is logged or printed.
"""

import json

import frappe
from frappe.utils.password import set_encrypted_password

DOCTYPE = "Ponto Settings"
FIELDS = ("ibanity_private_key", "signature_private_key")
MASK = "*****"


def execute():
    if not frappe.db.exists("DocType", DOCTYPE):
        return
    for fieldname in FIELDS:
        _protect(fieldname)
    _scrub_version_history()
    frappe.clear_document_cache(DOCTYPE, DOCTYPE)


def _protect(fieldname):
    rows = frappe.db.sql(
        "SELECT value FROM `tabSingles` WHERE doctype = %s AND field = %s", (DOCTYPE, fieldname)
    )
    value = (rows[0][0] if rows else None) or ""
    if not value.strip() or set(value) == {"*"}:
        return
    set_encrypted_password(DOCTYPE, DOCTYPE, value, fieldname)
    frappe.db.sql(
        "UPDATE `tabSingles` SET value = %s WHERE doctype = %s AND field = %s", (MASK, DOCTYPE, fieldname)
    )


def _scrub_version_history():
    like = " OR ".join(["data LIKE %s"] * len(FIELDS))
    rows = frappe.db.sql(
        f"SELECT name, data FROM `tabVersion` WHERE ref_doctype = %s AND ({like})",
        (DOCTYPE, *[f"%{f}%" for f in FIELDS]),
    )
    for name, data in rows:
        try:
            parsed = json.loads(data)
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        scrubbed = _without_key_entries(parsed)
        if not any(scrubbed.get(k) for k in ("changed", "added", "removed", "row_changed")):
            frappe.db.sql("DELETE FROM `tabVersion` WHERE name = %s", name)
        else:
            frappe.db.sql(
                "UPDATE `tabVersion` SET data = %s WHERE name = %s",
                (json.dumps(scrubbed, separators=(",", ":")), name),
            )


def _without_key_entries(data):
    out = dict(data)
    out["changed"] = [e for e in data.get("changed") or [] if not _names_key(e)]
    # [table_fieldname, {row}] entries: a key field is not a table, so only the table name is checked
    for kind in ("added", "removed"):
        out[kind] = [e for e in data.get(kind) or [] if not _names_key(e)]
    out["row_changed"] = [
        entry
        for entry in (_row_without_key_changes(e) for e in data.get("row_changed") or [])
        if entry is not None
    ]
    return out


def _row_without_key_changes(entry):
    # [table_fieldname, row_idx, row_name, [[field, old, new], ...]]
    if not isinstance(entry, list) or len(entry) < 4:
        return entry
    inner = [c for c in entry[3] if not _names_key(c)]
    return [*entry[:3], inner] if inner else None


def _names_key(entry):
    return isinstance(entry, list) and bool(entry) and entry[0] in FIELDS
