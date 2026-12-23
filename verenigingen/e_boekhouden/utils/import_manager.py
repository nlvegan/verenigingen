"""
eBoekhouden Import Management

Import management utilities for eBoekhouden accounting data integration.

Features:
    * Clean slate import with data cleanup
    * Incremental update with change detection
    * Import status monitoring
    * Type-specific mutation import with filtering
    * Duplicate detection via eboekhouden_mutation_nr

Import Strategies:
    1. Clean Import: Remove existing data, then fresh import
    2. Update Import: Detect and update changed records
    3. Selective Import: Filter by type or date range
    4. Status Monitoring: Track import progress

Business Context:
    This import manager handles the complex business logic of synchronizing
    accounting data between Dutch accounting system eBoekhouden and ERPNext,
    ensuring compliance with Dutch accounting standards while maintaining
    data integrity and providing comprehensive audit capabilities.
"""

import json
from datetime import datetime

import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate, now, today

from verenigingen.utils.security.api_security_framework import OperationType, critical_api, high_security_api
from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    release_savepoint_if_present,
    rollback_to_savepoint,
    safe_savepoint_name,
)

_REPLACEMENT_DOCTYPES = ("Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry")


def settling_vouchers(existing_docs):
    """``(voucher_type, name)`` of the payments (Payment Entry or Journal Entry, submitted or draft)
    that reference an invoice in ``existing_docs``, sorted. Cancelled ones do not count."""
    vouchers = []
    for doctype, name in existing_docs:
        if not name or doctype not in ("Sales Invoice", "Purchase Invoice"):
            continue
        payment_names = frappe.get_all(
            "Payment Entry Reference",
            filters={"reference_doctype": doctype, "reference_name": name},
            pluck="parent",
        )
        journal_names = frappe.get_all(
            "Journal Entry Account",
            filters={"reference_type": doctype, "reference_name": name},
            pluck="parent",
        )
        for voucher_type, names in (("Payment Entry", payment_names), ("Journal Entry", journal_names)):
            for voucher in sorted(set(names)):
                if frappe.db.get_value(voucher_type, voucher, "docstatus") in (0, 1):
                    vouchers.append((voucher_type, voucher))
    return vouchers


def payments_booked_by_other_mutations(existing_docs):
    """Names ("Payment Entry X") of the payments that reference an invoice in ``existing_docs``.

    Replacing an invoice cancels it. The overwrite in ``import_single_mutation`` used to cancel
    its payments outright, and the dedupe then still counted the cancelled payment as imported
    and refused to book it again (audit M1-03); ``update_existing_imports`` cancels only the
    invoice, which unlinks the payment (measured: it stays submitted, loses its reference row)
    and leaves the invoice unpaid. A draft payment loses its allocation the same way. No payment
    is exempt: the importer books an invoice and the payment that settles it under different
    mutation numbers (one document per mutation, grep of every writer of eboekhouden_mutation_nr),
    so any payment here belongs to someone else. Cancelled payments do not count.
    """
    return [f"{voucher_type} {name}" for voucher_type, name in settling_vouchers(existing_docs)]


class EBoekhoudenImportManager:
    """Manages E-Boekhouden imports with clean slate and update capabilities"""

    def __init__(self):
        self.settings = frappe.get_single("E-Boekhouden Settings")
        # E-Boekhouden Settings exposes the company as ``default_company``; there
        # is no ``company`` field, so the previous ``self.settings.company`` raised
        # AttributeError and made the whole manager (and its clean-reimport API
        # caller) impossible to instantiate.
        self.company = self.settings.default_company
        self.cost_center = frappe.db.get_value("Company", self.company, "cost_center")

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.FINANCIAL)
    def clean_import_all(self, from_date=None, to_date=None, mutation_types=None):
        """
        Clean import - removes existing imported documents and reimports

        Args:
            from_date: Start date for import
            to_date: End date for import
            mutation_types: List of mutation types to import (1=Purchase, 2=Sales, etc)
        """
        results = {"deleted": 0, "imported": 0, "updated": 0, "failed": 0, "errors": [], "log": []}

        # Step 1: Delete ALL financial data (not just E-Boekhouden imports)
        print("WARNING: This will delete ALL financial data including GLEs and PLEs!")
        results["deleted"] = self._delete_existing_imports(from_date, to_date, mutation_types)
        results["log"].append(
            f"Deleted {results['deleted']} existing documents and all related ledger entries"
        )

        # Step 2: Import fresh data
        import_results = self._import_mutations(from_date, to_date, mutation_types)
        results["imported"] = import_results["imported"]
        results["failed"] = import_results["failed"]
        results["errors"] = import_results["errors"]
        results["aborted_types"] = import_results["aborted_types"]
        # An aborted type is empty after step 1 and must be re-imported (#4584), as the migration
        # reports an import with aborted types as not successful (#3896).
        results["success"] = not results["aborted_types"]
        results["log"].extend(import_results["log"])

        return results

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.FINANCIAL)
    def update_existing_imports(self, from_date=None, to_date=None, force_update: bool = False):
        """
        Update existing imports with latest data from E-Boekhouden

        Args:
            from_date: Start date for update check
            to_date: End date for update check
            force_update: Force update even if no changes detected
        """
        results = {"checked": 0, "updated": 0, "unchanged": 0, "errors": [], "log": []}

        # Get existing imported documents
        existing_docs = self._get_existing_imports(from_date, to_date)
        results["log"].append(f"Found {len(existing_docs)} existing documents to check")

        from verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator import EBoekhoudenRESTIterator

        iterator = EBoekhoudenRESTIterator()

        for doc_info in existing_docs:
            if doc_info["mutation_id"] is None:
                # No single mutation to refresh from, with or without force_update (#4636).
                if doc_info["doctype"] == "Journal Entry" and doc_info["mutation_nr"] == "OPENING_BALANCE":
                    results["log"].append(
                        f"Skipped opening balance Journal Entry {doc_info['name']}: it combines several "
                        "mutations, so there is no single one to refresh it from"
                    )
                else:
                    results["errors"].append(
                        f"{doc_info['doctype']} {doc_info['name']} was not checked: unexpected "
                        f"eboekhouden_mutation_nr {doc_info['mutation_nr']!r} is not a mutation number"
                    )
                continue

            results["checked"] += 1

            try:
                # Fetch latest mutation data
                mutation_detail = iterator.fetch_mutation_detail(doc_info["mutation_id"])

                if not mutation_detail:
                    results["log"].append(
                        f"Mutation {doc_info['mutation_id']} no longer exists in E-Boekhouden"
                    )
                    continue

                # Check if update needed
                if self._needs_update(doc_info, mutation_detail) or force_update:
                    # Update the document
                    self._update_document(doc_info, mutation_detail)
                    results["updated"] += 1
                    results["log"].append(f"Updated {doc_info['doctype']} {doc_info['name']}")
                else:
                    results["unchanged"] += 1

            except NON_RESUMABLE_DB_ERRORS:
                # A 1213/1205 means the transaction is gone or half-applied: carrying on to the
                # next document would commit on top of it (#3129).
                raise
            except Exception as e:
                results["errors"].append(f"Error updating {doc_info['name']}: {str(e)}")

        if not force_update and any(
            d["doctype"] == "Journal Entry" and d["mutation_id"] is not None for d in existing_docs
        ):
            results["log"].append(
                "Journal Entries are never re-imported automatically (no change detection for them): "
                "they were left as they are. Use force_update to re-import them."
            )

        return results

    def _delete_existing_imports(self, from_date=None, to_date=None, mutation_types=None):
        """Delete existing imported documents using the comprehensive nuke utility"""
        # Use the existing battle-tested nuke functionality
        from verenigingen.utils.nuke_financial_data import nuke_all_financial_data

        # Call the nuke function with proper confirmation
        if not self.company or not frappe.db.exists("Company", self.company):
            frappe.throw(_("Set E-Boekhouden Settings > Default Company to an existing company first."))
        # The clean import re-imports into this manager's company, so that is the company it clears.
        result = nuke_all_financial_data(company=self.company, confirm="YES_DELETE_ALL_FINANCIAL_DATA")

        if result.get("success"):
            total_deleted = sum(result.get("deleted", {}).values())
            return total_deleted
        else:
            frappe.throw(f"Failed to delete existing data: {result.get('error', 'Unknown error')}")
            return 0

    def _import_mutations(self, from_date=None, to_date=None, mutation_types=None):
        """Import mutations with enhanced data"""
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
            MUTATION_TYPE_PLURAL,
            _process_single_mutation,
        )

        results = {"imported": 0, "failed": 0, "errors": [], "log": [], "aborted_types": []}

        # Get mutations from E-Boekhouden
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator import (
            EBoekhoudenRESTIterator,
            IncompleteMutationFetchError,
        )

        iterator = EBoekhoudenRESTIterator()

        if not mutation_types:
            mutation_types = [1, 2, 3, 4]  # Purchase Invoices, Sales Invoices, Payments

        for mutation_type in mutation_types:
            type_name = MUTATION_TYPE_PLURAL.get(mutation_type, f"Type {mutation_type}")
            mutations = []
            imported_before = results["imported"]
            failed_before = results["failed"]
            try:
                # The iterator takes no date arguments (the REST list endpoint is paged by type),
                # so the range is applied after the fetch, as start_full_rest_import does (#3924).
                mutations = iterator.fetch_mutations_by_type(mutation_type=mutation_type)
                if mutation_type != 0:  # opening balances carry the opening position, never filtered
                    mutations = self._mutations_in_date_range(mutations, from_date, to_date)

                results["log"].append(f"Found {len(mutations)} mutations of type {mutation_type}")

                for mutation in mutations:
                    try:
                        debug_info = []
                        doc = _process_single_mutation(mutation, self.company, self.cost_center, debug_info)

                        if doc:
                            results["imported"] += 1
                            results["log"].append(f"Imported {doc.doctype} {doc.name}")

                    except IncompleteMutationFetchError:
                        raise  # #4584: e-Boekhouden is unreachable; aborts this type, handled below
                    except Exception as e:
                        results["failed"] += 1
                        results["errors"].append(f"Mutation {mutation.get('id')}: {str(e)}")

            except IncompleteMutationFetchError as outage:
                # #4584 (ruling 2026-12-22), as the migration does since #4521/#3896: an outage, or an
                # incomplete page fetch, aborts this mutation type. Carrying on would only try every
                # later mutation against an unreachable e-Boekhouden. What was imported before stays;
                # the rest of the type counts as failed. The other types still run.
                # Mutations that already failed one by one are counted; only the rest are added.
                handled = (results["imported"] - imported_before) + (results["failed"] - failed_before)
                not_imported = max(len(mutations) - handled, 1)
                results["failed"] += not_imported
                results["aborted_types"].append(type_name)
                results["errors"].append(
                    _(
                        "ABORTED importing mutation type {0} ({1}): e-Boekhouden unreachable: {2}. "
                        "This type's previous data was deleted before the import: re-import it once "
                        "e-Boekhouden is reachable."
                    ).format(mutation_type, type_name, outage)
                )
            except Exception as e:
                results["errors"].append(f"Error fetching mutations type {mutation_type}: {str(e)}")

        return results

    @staticmethod
    def _mutations_in_date_range(mutations, from_date, to_date):
        if not (from_date or to_date):
            return mutations
        lower = getdate(from_date) if from_date else None
        upper = getdate(to_date) if to_date else None
        return [
            m
            for m in mutations
            if m.get("date")
            and (lower is None or getdate(m["date"]) >= lower)
            and (upper is None or getdate(m["date"]) <= upper)
        ]

    def _get_existing_imports(self, from_date=None, to_date=None):
        """Get list of existing imported documents.

        ``mutation_id`` is None when the tag (``mutation_nr``) is not a number, as on the
        opening-balance Journal Entry; the caller decides what that means (#4636).
        """
        existing_docs = []

        doctypes = [
            ("Sales Invoice", "eboekhouden_mutation_nr"),
            ("Purchase Invoice", "eboekhouden_mutation_nr"),
            ("Payment Entry", "eboekhouden_mutation_nr"),
            ("Journal Entry", "eboekhouden_mutation_nr"),
        ]

        for doctype, field in doctypes:
            filters = {field: ["!=", ""]}

            # One key holds one condition: assigning it per bound lets to_date drop from_date (#3131)
            if from_date and to_date:
                filters["posting_date"] = ["between", [from_date, to_date]]
            elif from_date:
                filters["posting_date"] = [">=", from_date]
            elif to_date:
                filters["posting_date"] = ["<=", to_date]

            docs = frappe.get_all(
                doctype, filters=filters, fields=["name", field, "posting_date", "modified"]
            )

            for doc in docs:
                try:
                    mutation_id = int(doc[field])
                except ValueError:
                    mutation_id = None
                existing_docs.append(
                    {
                        "doctype": doctype,
                        "name": doc.name,
                        "mutation_id": mutation_id,
                        "mutation_nr": doc[field],
                        "posting_date": doc.posting_date,
                        "modified": doc.modified,
                    }
                )

        return existing_docs

    def _needs_update(self, doc_info, mutation_detail):
        """Check if document needs updating based on E-Boekhouden data.

        Journal Entries are deliberately NEVER detected as changed (#3130): there is no
        change rule for them, and a wrong one would cancel and re-import them in bulk (#3104).
        They are only re-imported with ``force_update=True``; ``update_existing_imports``
        says so in its log.
        """
        if doc_info["doctype"] == "Payment Entry":
            return self._payment_entry_changed(doc_info, mutation_detail)

        # Check key fields that might change
        checks = []

        # Check amount
        if "amount" in mutation_detail:
            doc = frappe.get_doc(doc_info["doctype"], doc_info["name"])
            if hasattr(doc, "grand_total"):
                checks.append(abs(float(doc.grand_total) - float(mutation_detail["amount"])) > 0.01)

        # Check description
        if "description" in mutation_detail:
            doc = frappe.get_doc(doc_info["doctype"], doc_info["name"])
            if hasattr(doc, "remarks"):
                checks.append(doc.remarks != mutation_detail["description"])

        # Check line items count
        if self._mutation_lines(mutation_detail):
            doc = frappe.get_doc(doc_info["doctype"], doc_info["name"])
            if hasattr(doc, "items") and not self._items_were_consolidated(doc):
                checks.append(len(doc.items) != len(self._mutation_lines(mutation_detail)))

        return any(checks)

    @staticmethod
    def _mutation_lines(mutation_detail):
        """The line list the invoice importer builds items from: REST ``rows`` (SOAP ``Regels`` as fallback).

        Same precedence as ``_process_invoice_line_items``. REST ``rows`` was never read here
        (#3130), only ``Regels``, so a changed REST line count was never detected. An empty
        list means the importer wrote a single fallback line, so there is nothing to count.
        """
        return mutation_detail.get("Regels") or mutation_detail.get("rows") or []

    @staticmethod
    def _items_were_consolidated(doc):
        """True for an invoice the importer collapsed to one line (mixed signs, negative total).

        Its item count is 1 whatever the mutation's row count, so comparing counts would call
        every unchanged consolidated invoice changed (the #3104 mass cancel+reimport).
        """
        return len(doc.items) == 1 and (doc.items[0].description or "").startswith(
            "CONSOLIDATED MIXED INVOICE"
        )

    def _payment_entry_changed(self, doc_info, mutation_detail):
        """Has the mutation moved away from what the importer stored on this Payment Entry?

        The generic ``remarks != description`` check is wrong here (#3104): a Payment Entry's
        remarks is never the bare description (ERPNext's generated text, or the importer's
        multi-line audit text), so it was true for every imported Payment Entry and each run
        cancelled, deleted and re-imported all of them. Compare only posting date and paid
        amount: a cheap, stable pair, NOT the full set of fields that could change. Party,
        bank ledger, invoice number/allocation, row ledgers, sign (Pay vs Receive), type and
        description changes are deliberately not detected here; ``force_update=True`` is the
        explicit refresh for those.
        """
        doc = frappe.get_doc(doc_info["doctype"], doc_info["name"])
        checks = []

        if mutation_detail.get("date"):
            checks.append(getdate(doc.posting_date) != getdate(mutation_detail["date"]))

        amount = self._payment_entry_amount(mutation_detail)
        if amount is not None:
            checks.append(abs(flt(doc.paid_amount) - amount) > 0.01)

        return any(checks)

    @staticmethod
    def _payment_entry_amount(mutation_detail):
        """The amount PaymentEntryHandler._create_payment_entry stores: the row total, else the top-level amount."""
        rows = mutation_detail.get("rows")
        if rows:
            return flt(sum(abs(flt(row.get("amount", 0), 2)) for row in rows), 2)
        if "amount" in mutation_detail:
            return abs(flt(mutation_detail["amount"], 2))
        return None

    def _update_document(self, doc_info, mutation_detail):
        """Update existing document with new data.

        Cancel, delete and re-import are ONE unit (#3129): a re-import that raises restores the
        original, instead of leaving it cancelled and deleted for the caller's per-document
        ``except`` to log. Every error rolls back to the savepoint, lock errors included: a 1205
        leaves the savepoint live with the half-applied cancel + delete inside it, and a 1213 has
        destroyed it, which ``rollback_to_savepoint`` tolerates (1305) without masking the error.

        A successful Payment Entry re-import commits (``atomic_migration_operation``), which
        clears this savepoint, hence the tolerant release.
        """
        savepoint = safe_savepoint_name("eb_update", doc_info["name"])
        frappe.db.savepoint(savepoint)
        try:
            self._cancel_delete_and_reimport(doc_info, mutation_detail)
        except Exception:
            rollback_to_savepoint(savepoint)
            raise
        release_savepoint_if_present(savepoint)

    def _cancel_delete_and_reimport(self, doc_info, mutation_detail):
        blocking = payments_booked_by_other_mutations([(doc_info["doctype"], doc_info["name"])])
        if blocking:
            # Cancelling the invoice unlinks its payments: it would silently go back to unpaid.
            frappe.throw(
                f"{doc_info['doctype']} {doc_info['name']} was not updated: payments are "
                f"allocated to it ({', '.join(blocking)}). Replace it with 'Import single mutation' and "
                "'Overwrite if exists' instead, which cancels and books those payments again."
            )

        doc = frappe.get_doc(doc_info["doctype"], doc_info["name"])

        # Cancel existing document
        if doc.docstatus == 1:
            doc.cancel()

        # Delete and reimport (cleanest approach)
        frappe.delete_doc(doc_info["doctype"], doc_info["name"], force=True)

        # Reimport with new data
        debug_info = []
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import _process_single_mutation

        replacement = _process_single_mutation(mutation_detail, self.company, self.cost_center, debug_info)
        if getattr(replacement, "doctype", None) not in _REPLACEMENT_DOCTYPES:
            # e.g. a zero-amount mutation yields an Error Log row, not a document: the original
            # must not be deleted for it (#3129).
            frappe.throw(
                f"Re-import of {doc_info['doctype']} {doc_info['name']} produced no replacement document"
            )

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.FINANCIAL)
    def get_import_status(self, from_date=None, to_date=None):
        """Get current import status and statistics"""
        status = {
            "total_imported": 0,
            "by_type": {},
            "date_range": {"from": from_date or "All time", "to": to_date or "Current"},
            "last_import": None,
        }

        doctypes = [
            ("Sales Invoice", "Sales Invoices"),
            ("Purchase Invoice", "Purchase Invoices"),
            ("Payment Entry", "Payments"),
            ("Journal Entry", "Journal Entries"),
        ]

        for doctype, label in doctypes:
            count = frappe.db.count(doctype, {"eboekhouden_mutation_nr": ["!=", ""]})
            status["by_type"][label] = count
            status["total_imported"] += count

        # Get last import date
        last_import = frappe.db.sql(
            """
            SELECT MAX(modified) as last_modified
            FROM `tabSales Invoice`
            WHERE eboekhouden_mutation_nr != ''
            UNION
            SELECT MAX(modified) as last_modified
            FROM `tabPurchase Invoice`
            WHERE eboekhouden_mutation_nr != ''
            UNION
            SELECT MAX(modified) as last_modified
            FROM `tabPayment Entry`
            WHERE eboekhouden_mutation_nr != ''
            UNION
            SELECT MAX(modified) as last_modified
            FROM `tabJournal Entry`
            WHERE eboekhouden_mutation_nr != ''
            ORDER BY last_modified DESC
            LIMIT 1
        """,
            as_dict=True,
        )

        if last_import and len(last_import) > 0 and last_import[0].get("last_modified"):
            status["last_import"] = last_import[0]["last_modified"]

        return status


# Convenience functions
@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def clean_import_all(from_date=None, to_date=None):
    """Clean import all E-Boekhouden data"""
    manager = EBoekhoudenImportManager()
    return manager.clean_import_all(from_date, to_date)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def update_existing_imports(from_date=None, to_date=None, force_update: bool = False):
    """Update existing E-Boekhouden imports"""
    manager = EBoekhoudenImportManager()
    return manager.update_existing_imports(from_date, to_date, force_update)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_import_status():
    """Get E-Boekhouden import status"""
    manager = EBoekhoudenImportManager()
    return manager.get_import_status()
