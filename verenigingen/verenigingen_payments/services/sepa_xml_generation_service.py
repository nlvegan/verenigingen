"""
SEPA XML Generation Service

This service handles SEPA XML generation for Dutch direct debit processing.
Uses the SEPAXMLAdapter to generate pain.008.001.08 compliant XML with
proper mandate sign dates.

The actual XML generation is delegated to EnhancedSEPAXMLGenerator via
the SEPAXMLAdapter for better separation of concerns and code reuse.
"""

import os
import tempfile
import xml.dom.minidom
from typing import Any, Dict

import frappe
from frappe import _
from frappe.utils import nowdate, nowtime, random_string

from verenigingen.services.payment.sepa_upload_guard import get_sepa_upload_guard
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.services.batch_processing_service import batch_processing_service
from verenigingen.verenigingen_payments.services.sepa_configuration_service import sepa_config_service
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import get_sepa_xml_adapter
from verenigingen.verenigingen_payments.utils import sepa_batch_file
from verenigingen.verenigingen_payments.utils.sepa_utilities import FileManagementUtilities, SEPAXMLValidator

# Statuses a batch may be advanced to 'Generated' from. The doctype's status Select has only
# 'Draft' before 'Generated'; 'Validated' is not an option today but authorization.py gates on it.
PRE_GENERATION_STATUSES = ("Draft", "Validated")


#: Prefix of the pain.008 MsgId. The bank-line matcher imports it to recognise the id (#4004).
MESSAGE_ID_PREFIX = "BATCH-"
MESSAGE_ID_SUFFIX_LENGTH = 8


def build_message_id(batch_name):
    """The MsgId minted for a batch's first generation: ``BATCH-<batch>-<rand8>``."""
    return f"{MESSAGE_ID_PREFIX}{batch_name}-{random_string(MESSAGE_ID_SUFFIX_LENGTH)}"


class SEPAXMLGenerationService:
    """Service for generating SEPA XML files for direct debit processing"""

    def __init__(self):
        self.config_service = sepa_config_service
        self.xml_adapter = get_sepa_xml_adapter()

    def generate_sepa_xml_for_batch(self, batch_doc, collection_date=None) -> str:
        """
        Generate SEPA Direct Debit XML file for Dutch banks.

        Uses the SEPAXMLAdapter to generate properly formatted XML with
        correct mandate sign dates (DtOfSgntr) from the batch invoices
        or database lookup fallback.

        The file is made from the batch as it is stored, and the batch stays locked until the
        transaction ends. ``batch_doc`` is filled with the stored values.

        Args:
            batch_doc: Direct Debit Batch document
            collection_date: Another date than the stored one, for a batch without a file

        Returns:
            File URL of generated SEPA XML file

        Raises:
            frappe.ValidationError: If required settings are missing
            Exception: If XML generation fails
        """
        # #3074: this ends in db_set("status", "Generated"), which would reopen a Rolled Back batch.
        # Outside the try: a refusal is not a generation failure to log or re-wrap.
        batch_processing_service.refuse_if_rolled_back(batch_doc.name, _("regenerated"))
        stored = sepa_batch_file.lock_batch(batch_doc.name)
        if not stored:
            sepa_batch_file.refuse_an_unsaved_batch()
        sepa_batch_file.refuse_if_file_is_final(
            stored, _("So it is not made again: every member in it could be debited twice.")
        )
        sepa_batch_file.load_stored(batch_doc)
        if collection_date:
            sepa_batch_file.choose_collection_date(batch_doc, collection_date)
        if not batch_doc.sepa_file_generated:
            sepa_batch_file.refuse_a_date_in_the_past(batch_doc)

        try:
            frappe.logger().info(f"Starting SEPA XML generation for batch {batch_doc.name} (pain.008.001.08)")

            # Generate IDs for SEPA message. Reuse previously-stored IDs when the
            # batch is regenerated so the same batch deterministically yields the
            # same file (and is correctly recognized as a duplicate upload);
            # only mint new IDs on the first generation.
            #
            # INVARIANT (safe against cross-batch MsgId reuse): sepa_message_id is
            # written ONLY here (db_set below) — there is no other setter in the
            # codebase, and a save, also of a copy, cannot fill it in
            # (`DirectDebitBatch.refuse_a_changed_file_record`).
            # The id is namespaced by batch_doc.name (unique per batch), so reuse
            # can only ever return THIS batch's own previously-minted id, never one
            # a bank already received for a different batch.
            message_id = batch_doc.get("sepa_message_id") or build_message_id(batch_doc.name)
            payment_info_id = (
                batch_doc.get("sepa_payment_info_id") or f"PMT-{batch_doc.name}-{random_string(8)}"
            )

            # Store IDs - use db_set to avoid validation issues after submission.
            # Preserve an existing generation date so regeneration is
            # deterministic (same IDs + timestamp => identical file => duplicate
            # correctly detected).
            generation_date = batch_doc.get("sepa_generation_date") or f"{nowdate()} {nowtime()}"
            batch_doc.db_set("sepa_message_id", message_id)
            batch_doc.db_set("sepa_payment_info_id", payment_info_id)
            batch_doc.db_set("sepa_generation_date", generation_date)

            # Validate required settings
            validation_result = self.config_service.validate_sepa_configuration()
            if not validation_result["is_valid"]:
                missing_settings = validation_result["errors"]
                error_msg = f"Missing required SEPA settings: {', '.join(missing_settings)}"
                frappe.throw(error_msg)

            # Clear adapter cache for fresh lookup
            self.xml_adapter.clear_cache()

            # Generate SEPA XML using the adapter
            xml_string = self.xml_adapter.generate_xml_for_batch(
                batch_doc=batch_doc,
                message_id=message_id,
                payment_info_id=payment_info_id,
            )

            # Validate XML against schema if available
            validation_result = SEPAXMLValidator.validate_sepa_xml_schema(xml_string, batch_doc.name)
            if not validation_result["valid"]:
                frappe.logger().warning(
                    f"SEPA XML validation warnings for batch {batch_doc.name}: {validation_result.get('errors', [])}"
                )
                # Log warnings but continue - some banks may have different validation rules

            # Create and save XML file
            file_url = self._save_xml_file(batch_doc, xml_string)

            frappe.logger().info(f"SEPA XML file generated successfully for batch {batch_doc.name}")
            return file_url

        except NON_RESUMABLE_DB_ERRORS:
            # A 1213/1205 must reach the caller as itself (#958): flattening it into
            # ValidationError makes a retryable lock contention look like a permanent
            # SEPA failure to any retry layer keying on the type. Not logged as a batch
            # error either; it is not one, and the write would run on a broken transaction.
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            error_msg = f"Error generating SEPA file: {str(e)}"
            frappe.log_error(
                title="SEPA Direct Debit Batch Error",
                message=f"Error generating SEPA file for batch {batch_doc.name}: {str(e)}\n"
                f"Traceback: {frappe.get_traceback()}",
            )
            raise frappe.ValidationError(error_msg)

    def _save_xml_file(self, batch_doc, xml_string: str) -> str:
        """
        Save XML string to file and attach to document.

        Uses atomic check_and_register() to prevent TOCTOU race conditions.
        The hash is registered BEFORE attachment to prevent two workers from
        both passing the check and uploading duplicates.

        If attachment fails after registration, a "phantom" log entry remains,
        which is safer than allowing duplicate uploads.

        Args:
            batch_doc: Direct Debit Batch document
            xml_string: XML content as string (may be bytes or str)

        Returns:
            File URL of saved XML file

        Raises:
            frappe.ValidationError: If duplicate file detected or sandbox mode active
        """
        # Handle both bytes and string input
        if isinstance(xml_string, bytes):
            xml_content = xml_string.decode("utf-8")
        else:
            xml_content = xml_string

        # Prettify XML if not already prettified
        try:
            dom = xml.dom.minidom.parseString(xml_content.encode("utf-8"))
            xml_pretty = dom.toprettyxml(indent="  ", encoding="utf-8").decode("utf-8")
        except Exception:
            # If parsing fails, use as-is
            xml_pretty = xml_content

        # Get XML content as bytes for hashing (use the final prettified content)
        xml_bytes = xml_pretty.encode("utf-8")

        # ATOMIC check-and-register to prevent TOCTOU race condition
        # This reserves the hash BEFORE attachment to prevent two workers
        # from both passing a check and uploading duplicates
        guard = get_sepa_upload_guard()
        atomic_result = guard.check_and_register(
            xml_bytes,
            batch_doc.name,
            uploaded_by=frappe.session.user,
        )
        if not atomic_result.success:
            frappe.throw(
                _("SEPA file blocked: {0}").format(atomic_result.message),
                title=_("Upload Blocked"),
            )

        # Hash is now reserved - proceed with file attachment
        # Create temporary file
        temp_file_path = os.path.join(tempfile.gettempdir(), f"sepa-{batch_doc.name}.xml")
        with open(temp_file_path, "w", encoding="utf-8") as f:
            f.write(xml_pretty)

        try:
            # Attach to document
            file_url = FileManagementUtilities.attach_file_to_document(
                temp_file_path, batch_doc.doctype, batch_doc.name
            )

            # Everything below must land as one unit. db_set() writes straight
            # to the DB connection with no rollback of its own (#796), so a
            # failure in any one of these writes -- most plausibly the
            # upload-log filename update, since it runs last -- would
            # otherwise leave the batch claiming status="Generated" (and
            # sepa_file/sepa_file_generated set) even though this function
            # goes on to raise and the caller sees a failed generation. A
            # savepoint scoped to just this block keeps the group atomic
            # without touching the upload guard's own hash reservation,
            # which was already registered above this point and must survive
            # regardless (it is what blocks a retry from re-uploading
            # identical content).
            finalize_savepoint = "sepa_batch_finalize"
            frappe.db.savepoint(finalize_savepoint)
            try:
                # Update batch document
                batch_doc.db_set("sepa_file", file_url)
                batch_doc.db_set("sepa_file_generated", 1)
                # #796 (maintainer ruling 2026-12-04): advance ONLY from a pre-generation
                # status. 'Partially Collected' / 'Partially Failed' and every later status
                # stay; sepa_file_generated above already records that the XML exists.
                # Read the DB, not batch_doc: the other writers use db.set_value.
                current_status = frappe.db.get_value("Direct Debit Batch", batch_doc.name, "status")
                if current_status in PRE_GENERATION_STATUSES:
                    batch_doc.db_set("status", "Generated")

                # Optionally update the upload log with file info
                # Find log by file_hash and set file_name
                frappe.db.set_value(
                    "SEPA Batch Upload Log",
                    {"file_hash": atomic_result.file_hash},
                    {"file_name": f"sepa-{batch_doc.name}.xml"},
                )
            except NON_RESUMABLE_DB_ERRORS:
                # A deadlock or timeout has already discarded the whole savepoint
                # stack; ROLLBACK TO SAVEPOINT would raise 1305 from inside this
                # except and replace the real error. Let it propagate untouched.
                raise
            except Exception:
                rollback_to_savepoint(finalize_savepoint)
                raise

            return file_url

        except Exception as e:
            # Attachment failed after hash was registered
            # Update log to mark as failed and set is_phantom flag for efficient querying
            # Hash stays reserved to prevent retries with same content - operator must investigate
            frappe.db.set_value(
                "SEPA Batch Upload Log",
                {"file_hash": atomic_result.file_hash},
                {
                    "bank_status": "Rejected",
                    "bank_error_message": f"Attachment failed: {str(e)}",
                    "is_phantom": 1,
                },
            )
            frappe.logger().error(
                f"SEPA file attachment failed for batch {batch_doc.name} after hash registration: {e}"
            )
            raise

        finally:
            # Clean up temporary file
            if os.path.exists(temp_file_path):
                os.remove(temp_file_path)


# Singleton instance for global use
sepa_xml_service = SEPAXMLGenerationService()
