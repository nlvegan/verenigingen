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
from frappe.model.document import Document
from frappe.utils import nowdate, nowtime, random_string

from verenigingen.services.payment.sepa_upload_guard import get_sepa_upload_guard
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.services.batch_processing_service import batch_processing_service
from verenigingen.verenigingen_payments.services.sepa_configuration_service import sepa_config_service
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import get_sepa_xml_adapter
from verenigingen.verenigingen_payments.utils import sepa_batch_file
from verenigingen.verenigingen_payments.utils.direct_debit_file_check import (
    DirectDebitFileRefused,
    problems_in_direct_debit_file,
)
from verenigingen.verenigingen_payments.utils.sepa_utilities import FileManagementUtilities

# Statuses a batch may be advanced to 'Generated' from. The doctype's status Select has only
# 'Draft' before 'Generated'; 'Validated' is not an option today but authorization.py gates on it.
PRE_GENERATION_STATUSES = ("Draft", "Validated")


#: Prefix of the pain.008 MsgId. The bank-line matcher imports it to recognise the id (#4004).
MESSAGE_ID_PREFIX = "BATCH-"
MESSAGE_ID_SUFFIX_LENGTH = 8

BEFORE_THE_FILE = "sepa_before_the_file"
MAX_PROBLEMS_SHOWN = 10


def build_message_id(batch_name):
    """The MsgId minted for a batch's first generation: ``BATCH-<batch>-<rand8>``."""
    return f"{MESSAGE_ID_PREFIX}{batch_name}-{random_string(MESSAGE_ID_SUFFIX_LENGTH)}"


class SEPAXMLGenerationService:
    """Service for generating SEPA XML files for direct debit processing"""

    def __init__(self):
        self.config_service = sepa_config_service
        self.xml_adapter = get_sepa_xml_adapter()

    def generate_sepa_xml_for_batch(self, batch_doc) -> str:
        """
        Generate SEPA Direct Debit XML file for Dutch banks.

        Uses the SEPAXMLAdapter to generate properly formatted XML with
        correct mandate sign dates (DtOfSgntr) from the batch invoices
        or database lookup fallback.

        Args:
            batch_doc: Direct Debit Batch document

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
        if stored:
            sepa_batch_file.refuse_if_file_is_final(
                stored, _("So it is not made again: every member in it could be debited twice.")
            )
            if not stored.sepa_file_generated:
                sepa_batch_file.refuse_a_date_in_the_past(batch_doc)
            # The document can be older than what another session did with the file.
            batch_doc.update({field: stored[field] for field in sepa_batch_file.NOT_SENT})

        frappe.db.savepoint(BEFORE_THE_FILE)
        reserved = False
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

            xml_pretty = self._prettify(xml_string)
            problems = problems_in_direct_debit_file(xml_pretty)
            if problems:
                self._refuse_the_file(batch_doc, problems)

            file_hash = self._reserve_the_file(batch_doc, xml_pretty)
            reserved = True
            file_url = self._save_xml_file(batch_doc, xml_pretty, file_hash)

            frappe.logger().info(f"SEPA XML file generated successfully for batch {batch_doc.name}")
            return file_url

        except NON_RESUMABLE_DB_ERRORS:
            # A 1213/1205 must reach the caller as itself (#958): flattening it into
            # ValidationError makes a retryable lock contention look like a permanent
            # SEPA failure to any retry layer keying on the type. Not logged as a batch
            # error either; it is not one, and the write would run on a broken transaction.
            raise
        except DirectDebitFileRefused:
            raise  # logged already, and it says what staff can do
        except Exception as e:
            reraise_if_job_timeout(e)
            traceback = frappe.get_traceback()
            if not reserved:  # a reserved file stays reserved, with its message id: see _save_xml_file
                self._leave_the_batch_as_it_was(batch_doc)
            error_msg = f"Error generating SEPA file: {str(e)}"
            frappe.log_error(
                title="SEPA Direct Debit Batch Error",
                message=f"Error generating SEPA file for batch {batch_doc.name}: {str(e)}\n"
                f"Traceback: {traceback}",
            )
            raise frappe.ValidationError(error_msg)

    @staticmethod
    def _leave_the_batch_as_it_was(batch_doc) -> None:
        """A message id without a file would block the invoices of the batch elsewhere."""
        rollback_to_savepoint(BEFORE_THE_FILE)
        if isinstance(batch_doc, Document) and not batch_doc.is_new():
            batch_doc.reload()

    def _refuse_the_file(self, batch_doc, problems) -> None:
        self._leave_the_batch_as_it_was(batch_doc)
        frappe.log_error(
            title="SEPA file refused",
            message=f"Batch {batch_doc.name}:\n" + "\n".join(problem.detail for problem in problems),
        )
        shown = [frappe.utils.escape_html(problem.text) for problem in problems[:MAX_PROBLEMS_SHOWN]]
        if len(problems) > MAX_PROBLEMS_SHOWN:
            shown.append(_("And {0} more.").format(len(problems) - MAX_PROBLEMS_SHOWN))
        frappe.throw(
            _(
                "The file of batch {0} was not made, because it does not follow the rules for direct debit files. "
                "The batch stays as it was. Correct what is wrong and make the file again. If you cannot find "
                "it, ask an administrator: the Error Log has the place in the file."
            ).format(batch_doc.name)
            + "<br>"
            + "<br>".join(shown),
            exc=DirectDebitFileRefused,
            title=_("SEPA file refused"),
        )

    @staticmethod
    def _prettify(xml_string) -> str:
        xml_content = xml_string.decode("utf-8") if isinstance(xml_string, bytes) else xml_string
        try:
            dom = xml.dom.minidom.parseString(xml_content.encode("utf-8"))
            return dom.toprettyxml(indent="  ", encoding="utf-8").decode("utf-8")
        except Exception:
            return xml_content

    @staticmethod
    def _reserve_the_file(batch_doc, xml_pretty: str) -> str:
        """Register the hash of the file, or refuse a duplicate or sandbox mode. Returns the hash.

        Uses atomic check_and_register() to prevent TOCTOU race conditions.
        The hash is registered BEFORE attachment to prevent two workers from
        both passing the check and uploading duplicates.
        """
        result = get_sepa_upload_guard().check_and_register(
            xml_pretty.encode("utf-8"),
            batch_doc.name,
            uploaded_by=frappe.session.user,
        )
        if not result.success:
            frappe.throw(
                _("SEPA file blocked: {0}").format(result.message),
                title=_("Upload Blocked"),
            )
        return result.file_hash

    def _save_xml_file(self, batch_doc, xml_pretty: str, file_hash: str) -> str:
        """
        Save XML string to file and attach to document. Its hash is reserved already.

        If attachment fails after registration, a "phantom" log entry remains,
        which is safer than allowing duplicate uploads.

        Args:
            batch_doc: Direct Debit Batch document
            xml_pretty: the checked XML, saved exactly like this
            file_hash: what _reserve_the_file returned

        Returns:
            File URL of saved XML file
        """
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
                    {"file_hash": file_hash},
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
                {"file_hash": file_hash},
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
