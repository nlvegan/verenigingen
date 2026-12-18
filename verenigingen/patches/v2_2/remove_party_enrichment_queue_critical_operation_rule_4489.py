# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the dead Party Enrichment Queue (#4489).

Nothing outside its own tests ever enqueued or processed the queue, so the DocType,
`EBoekhoudenPartyResolver.add_to_enrichment_queue` / `enrich_provisional_parties` and the
`retry_enrichment` operation are deleted. Two leftovers exist on sites that already ran them:

* the `retry_enrichment` Critical Operation Rule. COR is excluded from the `fixtures` hook, so
  deleting the fixture row prunes nothing already imported. The row's `name` and
  `operation_name` are the same string, declared once in DEAD_RULES (#4525's removal gate reads DEAD_RULES from modules named remove_*critical*rule*.py, hence this module name).
* the `Party Enrichment Queue` DocType row and its `tab` table. `bench migrate` removes an
  orphan DocType only at the very end and `delete_doc` of a DocType does not drop a table a
  custom app owns, so do both here, idempotently.

No explicit commit: the patch runner commits, and a commit here would escape the test
transaction that exercises this module.
"""

import frappe

# The fixture's `name` and `operation_name` are both "retry_enrichment" (autoname
# `field:operation_name`); one literal names the row under both forms.
DEAD_RULES = ["retry_enrichment"]
DEAD_DOCTYPE = "Party Enrichment Queue"


def execute():
    _remove_dead_rules()
    _remove_dead_doctype()


def _remove_dead_rules():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)


def _remove_dead_doctype():
    if frappe.db.exists("DocType", DEAD_DOCTYPE):
        frappe.delete_doc("DocType", DEAD_DOCTYPE, force=True, ignore_missing=True)
    frappe.db.sql_ddl(f"DROP TABLE IF EXISTS `tab{DEAD_DOCTYPE}`")
