"""
Automated pain.002 (Bank Status Report) ingestion service.

Scans a configured directory for pain.002 XML files, parses them,
updates batch status in SEPA Batch Upload Log, and archives processed files.

Configuration (site_config.json):
    sepa_pain002_inbox: Path to scan for incoming files (default: /var/sepa/inbox)
    sepa_pain002_archive: Path to move processed files (default: /var/sepa/archive)
    sepa_pain002_error: Path for files that failed processing (default: /var/sepa/error)

Architecture:
    - Uses defusedxml for secure XML parsing (XXE protection)
    - Extends StatelessService for metrics and logging
    - Returns OperationResult for consistent error handling
    - Archives processed files with timestamps for audit trail

Usage:
    from verenigingen.services.payment.pain002_ingestion_service import (
        get_pain002_ingestion_service,
    )

    # Manual invocation
    service = get_pain002_ingestion_service()
    result = service.run_ingestion_job()
    print(f"Processed {result['processed']} files")

    # Scheduled via hooks (hourly)
    # Configured in verenigingen/hooks/lifecycle.py

Author: Verenigingen Development Team
"""

import os
import shutil
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import frappe
from frappe import _
from frappe.utils import add_days, cint, get_datetime, now_datetime

from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.utils.operation_result import OperationResult
from verenigingen.utils.secure_xml import XMLSecurityError, parse_xml_safely
from verenigingen.verenigingen_payments.utils.sepa_constants import batch_submitted_sql_condition

# Default directory paths
DEFAULT_INBOX_DIR = "/var/sepa/inbox"
DEFAULT_ARCHIVE_DIR = "/var/sepa/archive"
DEFAULT_ERROR_DIR = "/var/sepa/error"

# Site config key: days without a pain.002 file before the health check warns (#4142).
DEFAULT_STALE_DAYS = 7

# pain.002 XML namespace
PAIN002_NAMESPACE = "urn:iso:std:iso:20022:tech:xsd:pain.002.001.03"

# Group status to batch/bank status mapping
# Bank Status (GrpSts) -> (SEPA Batch Upload Log Status, bank_status field)
STATUS_MAPPING = {
    "ACCP": ("Acknowledged", "Accepted"),  # Accepted Customer Profile
    "ACSP": ("Acknowledged", "Accepted"),  # Accepted Settlement in Process
    "ACTC": ("Acknowledged", "Accepted"),  # Accepted Technical Validation
    "PART": ("Acknowledged", "Partially Accepted"),  # Partially Accepted
    "RJCT": ("Rejected", "Rejected"),  # Rejected
}


class Pain002IngestionService(StatelessService):
    """
    Service for automated pain.002 file ingestion.

    This service scans a configured inbox directory for pain.002 XML files
    (bank status reports), parses them to extract batch status, updates
    the corresponding SEPA Batch Upload Log entries, and archives processed files.

    Thread Safety:
        Each file is processed independently. Database updates use explicit
        transactions for atomicity.

    Error Handling:
        - Invalid XML files are moved to error directory
        - Missing batch logs are logged but don't stop processing
        - All errors are logged for monitoring
    """

    def __init__(
        self,
        inbox_dir: Optional[str] = None,
        archive_dir: Optional[str] = None,
        error_dir: Optional[str] = None,
    ):
        """
        Initialize the Pain002IngestionService.

        Args:
            inbox_dir: Directory to scan for incoming pain.002 files.
                      Defaults to site config or /var/sepa/inbox.
            archive_dir: Directory to move processed files.
                        Defaults to site config or /var/sepa/archive.
            error_dir: Directory for files that failed processing.
                      Defaults to site config or /var/sepa/error.
        """
        super().__init__(service_name="Pain002IngestionService")

        # Load from site config or use provided/default values
        self.inbox_dir = inbox_dir or self._get_config_value("sepa_pain002_inbox", DEFAULT_INBOX_DIR)
        self.archive_dir = archive_dir or self._get_config_value("sepa_pain002_archive", DEFAULT_ARCHIVE_DIR)
        self.error_dir = error_dir or self._get_config_value("sepa_pain002_error", DEFAULT_ERROR_DIR)

    def _is_configured(self) -> bool:
        """True when the inbox was set explicitly (site config / constructor) or already exists."""
        explicit = self.inbox_dir != DEFAULT_INBOX_DIR or bool(
            self._get_config_value("sepa_pain002_inbox", "")
        )
        return explicit or os.path.isdir(self.inbox_dir)

    def get_inbox_status(self) -> dict:
        """
        State of the pain.002 inbox for the SEPA health check (#4142).

        The hourly job stays silent when unconfigured (#4055), so the state is
        reported here instead. "Last processed" is the newest
        bank_acknowledgement_time on a SEPA Batch Upload Log: only a file that
        was parsed AND matched a batch writes it, so a file in the error dir does
        not count. A warning means a submitted batch is overdue: submitted at least N
        days ago (site config sepa_pain002_stale_days, default 7) with no file
        processed since.

        Returns:
            Dict with configured, inbox_dir, last_processed, stale_days,
            overdue_batches and warning.
        """
        if not self._is_configured():
            return {"configured": False, "warning": False}

        stale_days = self._get_stale_days()
        cutoff = add_days(now_datetime(), -stale_days)
        last_processed = frappe.db.sql(
            "SELECT MAX(bank_acknowledgement_time) FROM `tabSEPA Batch Upload Log`"
        )[0][0]
        # Overdue = submitted at least N days ago and no file processed since. A batch
        # submitted an hour ago is not overdue (its ack is not due yet); one submitted
        # 10 days ago with no file since is the "connection stopped delivering" case.
        overdue = frappe.db.sql(
            f"""
            SELECT COUNT(*) FROM `tabDirect Debit Batch`
            WHERE submitted_on <= %s
              AND submitted_on > COALESCE(%s, '1900-01-01')
              AND {batch_submitted_sql_condition("")}
            """,
            (cutoff, last_processed),
        )[0][0]
        return {
            "configured": True,
            "inbox_dir": self.inbox_dir,
            "last_processed": last_processed,
            "stale_days": stale_days,
            "overdue_batches": overdue,
            "warning": bool(overdue),
        }

    def _get_stale_days(self) -> int:
        """Site config sepa_pain002_stale_days; a missing or invalid value falls back to the default."""
        days = cint(self._get_config_value("sepa_pain002_stale_days", DEFAULT_STALE_DAYS))
        return days if days > 0 else DEFAULT_STALE_DAYS

    def _get_config_value(self, key: str, default: str) -> str:
        """Get configuration value from site config with fallback to default."""
        try:
            return frappe.conf.get(key, default)
        except Exception:
            return default

    def scan_directory(self, directory: Optional[str] = None) -> List[str]:
        """
        Find XML files in the specified directory.

        Scans the directory for files with .xml extension (case-insensitive).
        Returns absolute paths to allow safe file operations.

        Args:
            directory: Directory to scan. Defaults to configured inbox_dir.

        Returns:
            List of absolute file paths for XML files found.
            Empty list if directory doesn't exist or contains no XML files.
        """
        scan_dir = directory or self.inbox_dir

        if not os.path.exists(scan_dir):
            self.logger.warning(f"Inbox directory does not exist: {scan_dir}")
            return []

        if not os.path.isdir(scan_dir):
            self.logger.warning(f"Inbox path is not a directory: {scan_dir}")
            return []

        xml_files = []
        try:
            for filename in os.listdir(scan_dir):
                if filename.lower().endswith(".xml"):
                    xml_files.append(os.path.join(scan_dir, filename))
        except PermissionError as e:
            self.logger.error(f"Permission denied scanning directory {scan_dir}: {e}")

        self.logger.info(f"Found {len(xml_files)} XML files in {scan_dir}")
        return xml_files

    def process_file(self, file_path: str) -> OperationResult[dict]:
        """
        Parse a pain.002 file and extract batch status information.

        Securely parses the XML file using defusedxml, extracts the
        OrgnlGrpInfAndSts element, and maps the group status to
        SEPA Batch Upload Log status values.

        Args:
            file_path: Absolute path to the pain.002 XML file.

        Returns:
            OperationResult with parsed data on success:
            - original_message_id: OrgnlMsgId from the file
            - group_status: Raw GrpSts value (ACCP, RJCT, etc.)
            - batch_status: Mapped status for SEPA Batch Upload Log
            - bank_status: Mapped bank_status field value
            - file_path: Original file path for reference

            OperationResult with error on failure.
        """
        if not os.path.exists(file_path):
            return OperationResult.fail(
                message=_("File not found: {0}").format(file_path),
                error_code="PAIN002_FILE_NOT_FOUND",
            )

        try:
            # Read file content
            with open(file_path, "rb") as f:
                xml_content = f.read()

            # Parse XML securely
            root = parse_xml_safely(
                xml_content,
                max_size=10 * 1024 * 1024,  # 10MB max
                source_description="pain.002 status report",
            )

            # Extract status information
            extraction_result = self._extract_group_status(root)
            if not extraction_result.success:
                return extraction_result

            data = extraction_result.data
            data["file_path"] = file_path

            self.logger.info(
                f"Parsed pain.002 file: {file_path}, "
                f"OrgnlMsgId={data['original_message_id']}, "
                f"GrpSts={data['group_status']}"
            )

            return OperationResult.ok(data)

        except XMLSecurityError as e:
            self.logger.error(f"XML security violation in {file_path}: {e}")
            return OperationResult.fail(
                message=_("XML security violation: {0}").format(str(e)),
                error_code="PAIN002_XML_SECURITY_ERROR",
            )
        except ValueError as e:
            self.logger.error(f"Invalid XML in {file_path}: {e}")
            return OperationResult.fail(
                message=_("Invalid XML: {0}").format(str(e)),
                error_code="PAIN002_INVALID_XML",
            )
        except Exception as e:
            self.logger.error(f"Failed to process pain.002 file {file_path}: {e}")
            return OperationResult.from_exception(
                e,
                message=_("Failed to process pain.002 file: {0}").format(str(e)),
                error_code="PAIN002_PROCESS_ERROR",
            )

    def _extract_group_status(self, root) -> OperationResult[dict]:
        """
        Extract OrgnlMsgId and GrpSts from parsed XML.

        Navigates the pain.002 structure:
        Document > CstmrPmtStsRpt > OrgnlGrpInfAndSts > {OrgnlMsgId, GrpSts}

        Args:
            root: Parsed XML root element.

        Returns:
            OperationResult with extracted data or error.
        """
        # Detect namespace from root element
        namespace = self._detect_namespace(root)
        ns = {"ns": namespace} if namespace else {}
        ns_prefix = "ns:" if namespace else ""

        # Find OrgnlGrpInfAndSts element
        # Try with namespace first, then without
        grp_inf_elem = root.find(f".//{ns_prefix}OrgnlGrpInfAndSts", ns)

        if grp_inf_elem is None and namespace:
            # Try without namespace prefix
            grp_inf_elem = root.find(".//OrgnlGrpInfAndSts")

        if grp_inf_elem is None:
            return OperationResult.fail(
                message=_("OrgnlGrpInfAndSts element not found in pain.002 file"),
                error_code="PAIN002_MISSING_GROUP_STATUS",
            )

        # Extract OrgnlMsgId
        orgnl_msg_id_elem = grp_inf_elem.find(f"{ns_prefix}OrgnlMsgId", ns)
        if orgnl_msg_id_elem is None and namespace:
            orgnl_msg_id_elem = grp_inf_elem.find("OrgnlMsgId")

        if orgnl_msg_id_elem is None or not orgnl_msg_id_elem.text:
            return OperationResult.fail(
                message=_("OrgnlMsgId not found in pain.002 file"),
                error_code="PAIN002_MISSING_MESSAGE_ID",
            )

        original_message_id = orgnl_msg_id_elem.text.strip()

        # Extract GrpSts
        grp_sts_elem = grp_inf_elem.find(f"{ns_prefix}GrpSts", ns)
        if grp_sts_elem is None and namespace:
            grp_sts_elem = grp_inf_elem.find("GrpSts")

        if grp_sts_elem is None or not grp_sts_elem.text:
            return OperationResult.fail(
                message=_("GrpSts not found in pain.002 file"),
                error_code="PAIN002_MISSING_GROUP_STATUS_CODE",
            )

        group_status = grp_sts_elem.text.strip()

        # Map to batch/bank status
        batch_status, bank_status = self._map_group_status(group_status)

        if batch_status is None:
            self.logger.warning(f"Unknown group status: {group_status}")
            batch_status = "Uploaded"  # Keep as uploaded if status unknown
            bank_status = group_status  # Store raw value

        return OperationResult.ok(
            {
                "original_message_id": original_message_id,
                "group_status": group_status,
                "batch_status": batch_status,
                "bank_status": bank_status,
            }
        )

    def _detect_namespace(self, root) -> Optional[str]:
        """Detect the pain.002 namespace from root element."""
        tag = root.tag

        # Tag format: {namespace}localname
        if tag.startswith("{"):
            ns_end = tag.find("}")
            if ns_end > 0:
                return tag[1:ns_end]

        return None

    def _map_group_status(self, group_status: str) -> Tuple[Optional[str], Optional[str]]:
        """
        Map pain.002 group status to SEPA Batch Upload Log status values.

        Args:
            group_status: Raw GrpSts value from pain.002 (ACCP, RJCT, etc.)

        Returns:
            Tuple of (batch_status, bank_status) or (None, None) if unknown.
        """
        return STATUS_MAPPING.get(group_status, (None, None))

    def update_batch_status(self, data: dict) -> OperationResult[str]:
        """
        Update SEPA Batch Upload Log with parsed status information.

        Finds the log entry of the batch whose sepa_message_id is the original_message_id
        from the pain.002 file, then updates the batch_status, bank_status,
        and bank_acknowledgement_time fields.

        Args:
            data: Parsed data from process_file containing:
                - original_message_id: The batch's sepa_message_id
                - batch_status: New batch status value
                - bank_status: New bank status value

        Returns:
            OperationResult with log entry name on success, error on failure.
        """
        original_message_id = data.get("original_message_id")
        batch_status = data.get("batch_status")
        bank_status = data.get("bank_status")

        if not original_message_id:
            return OperationResult.fail(
                message=_("Missing original_message_id in data"),
                error_code="PAIN002_MISSING_MESSAGE_ID",
            )

        try:
            # #1143 / #1171 review: a `frappe.db.begin()` used to sit here. It
            # raised ImplicitCommitError against any connection with pending
            # writes, the moment anything upstream wrote a row -- so it was
            # deleted. Deleting it does NOT scope the commit()/rollback()
            # calls below to "this function's own writes" -- corrected after
            # review: they act on the WHOLE ambient connection, same as any
            # bare frappe.db.commit()/rollback(). This CANNOT be fixed with
            # `frappe.db.savepoint()` (unlike the no-lock sites in this same
            # sweep): a savepoint rollback does not release InnoDB row locks
            # (#1134), so it cannot substitute for the real COMMIT/ROLLBACK
            # this function needs to release the SEPA Batch Upload Log lock.
            #
            # CORRECTED (#1176 review, 2026-09-21): an earlier version of this
            # comment claimed `update_batch_status`'s real caller (the hourly
            # `run_pain002_ingestion` scheduled job) leaves an ambient
            # "Scheduled Job Log" row pending when this method is entered.
            # That claim was FALSE -- misread `update_scheduler_log()`
            # (frappe/core/doctype/scheduled_job_type/scheduled_job_type.py),
            # missing its trailing, UNCONDITIONAL `frappe.db.commit()` (fires
            # after the `create_log`-enabled branch too, not just the
            # early-return one). Verified independently, twice: a reviewer
            # read the row from a separate pymysql connection with no commit
            # of its own (visible) and then rolled back the SAME connection
            # (row survived); re-verified directly on test_site_1 by calling
            # `update_scheduler_log("Start")` and rolling back afterward --
            # the "Scheduled Job Log" row survived the rollback, i.e. it was
            # already durably committed.
            #
            # So: `update_batch_status` IS reachable via a live caller (the
            # hourly scheduler, unlike site 1 in this same sweep, which is
            # dead code) -- but NO genuine ambient pending write has been
            # established at that call site. The scheduler's own bookkeeping
            # commits before invoking the job, and each file processed within
            # one job run leaves the connection clean for the next (this
            # method's own commit()/rollback() resets it). "Not established"
            # is the honest answer here, not a confirmed risk.
            #
            # This CANNOT be fixed with `frappe.db.savepoint()` regardless
            # (unlike the no-lock sites in this same sweep): a savepoint
            # rollback does not release InnoDB row locks (#1134), so it
            # cannot substitute for the real COMMIT/ROLLBACK this function
            # needs to release the SEPA Batch Upload Log lock. ACCEPTED, not
            # fixed, on that structural basis alone -- if this method is ever
            # reached some other way (a manual admin trigger, a future
            # caller) with genuinely pending writes, this must be re-audited.
            # See #1143 / #1176 for detail.
            try:
                # Lock the row for update to ensure atomicity
                locked_rows = self._lock_upload_log_of_message(original_message_id)

                if not locked_rows:
                    frappe.db.commit()  # Release lock
                    return OperationResult.fail(
                        message=_("SEPA Batch Upload Log not found for message ID: {0}").format(
                            original_message_id
                        ),
                        error_code="PAIN002_LOG_NOT_FOUND",
                    )

                log_name = locked_rows[0].name

                # Now safe to update - row is locked
                frappe.db.set_value(
                    "SEPA Batch Upload Log",
                    log_name,
                    {
                        "batch_status": batch_status,
                        "bank_status": bank_status,
                        "bank_acknowledgement_time": frappe.utils.now_datetime(),
                    },
                    update_modified=True,
                )
                frappe.db.commit()

                self.logger.info(
                    f"Updated SEPA Batch Upload Log {log_name}: "
                    f"batch_status={batch_status}, bank_status={bank_status}"
                )

                return OperationResult.ok(log_name)

            except Exception as e:
                frappe.db.rollback()
                raise

        except Exception as e:
            self.logger.error(f"Failed to update batch status: {e}")
            return OperationResult.from_exception(
                e,
                message=_("Failed to update batch status: {0}").format(str(e)),
                error_code="PAIN002_UPDATE_ERROR",
            )

    def _lock_upload_log_of_message(self, original_message_id: str) -> list:
        """Lock the SEPA Batch Upload Log of the batch whose pain.008 carried this MsgId.

        The generator stores the MsgId on the Direct Debit Batch (``sepa_message_id``); the
        bank echoes it as OrgnlMsgId. The log's own ``file_name`` is the attachment name
        (``sepa-<batch>.xml``) and was never the MsgId (#4002). A batch regenerated with
        different content has several logs; the newest non-phantom one is the file the bank
        was given.
        """
        batch_name = frappe.db.get_value("Direct Debit Batch", {"sepa_message_id": original_message_id})
        if not batch_name:
            return []
        return frappe.db.sql(
            """
            SELECT name FROM `tabSEPA Batch Upload Log`
            WHERE batch_name = %s AND is_phantom = 0
            ORDER BY creation DESC
            LIMIT 1
            FOR UPDATE
            """,
            (batch_name,),
            as_dict=True,
        )

    def process_and_archive(
        self,
        file_path: str,
        archive_dir: Optional[str] = None,
    ) -> OperationResult[dict]:
        """
        Process a pain.002 file and archive it after processing.

        This is the main entry point for processing a single file:
        1. Parse the file to extract status
        2. Update the SEPA Batch Upload Log
        3. Move file to archive (success) or error (failure) directory

        Args:
            file_path: Absolute path to the pain.002 XML file.
            archive_dir: Override archive directory (for testing).

        Returns:
            OperationResult with processing summary on success:
            - file_path: Original file path
            - archived_path: Where the file was moved
            - original_message_id: Extracted message ID
            - status: Applied status

            OperationResult with error on failure (file moved to error dir).
        """
        archive_to = archive_dir or self.archive_dir
        file_name = os.path.basename(file_path)

        # Step 1: Parse the file
        parse_result = self.process_file(file_path)

        if not parse_result.success:
            # Move to error directory
            error_path = self._move_to_directory(file_path, self.error_dir)
            self.logger.error(f"Failed to parse {file_path}, moved to {error_path}")
            return OperationResult.fail(
                message=parse_result.error_message,
                error_code=parse_result.error_code,
                errors=parse_result.errors,
                file_path=file_path,
                error_path=error_path,
            )

        # Step 2: Update batch status
        update_result = self.update_batch_status(parse_result.data)

        if not update_result.success:
            # Move to error directory - batch log not found or update failed
            error_path = self._move_to_directory(file_path, self.error_dir)
            self.logger.error(f"Failed to update batch status for {file_path}, moved to {error_path}")
            return OperationResult.fail(
                message=update_result.error_message,
                error_code=update_result.error_code,
                errors=update_result.errors,
                file_path=file_path,
                error_path=error_path,
            )

        # Step 3: Archive the file
        archived_path = self._move_to_directory(file_path, archive_to)

        self.logger.info(f"Successfully processed {file_path}, archived to {archived_path}")

        return OperationResult.ok(
            {
                "file_path": file_path,
                "archived_path": archived_path,
                "original_message_id": parse_result.data["original_message_id"],
                "status": parse_result.data["batch_status"],
            }
        )

    def _move_to_directory(self, file_path: str, target_dir: str) -> str:
        """
        Move a file to target directory with timestamp prefix.

        Args:
            file_path: Source file path.
            target_dir: Destination directory.

        Returns:
            New file path in target directory.
        """
        # Ensure target directory exists
        os.makedirs(target_dir, exist_ok=True)

        file_name = os.path.basename(file_path)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        new_name = f"{timestamp}_{file_name}"
        new_path = os.path.join(target_dir, new_name)

        shutil.move(file_path, new_path)
        return new_path

    def run_ingestion_job(self) -> dict:
        """
        Run the full ingestion job.

        This is the main entry point for scheduled execution:
        1. Scan inbox for XML files
        2. Process each file
        3. Archive or move to error based on result
        4. Return summary

        Returns:
            Dictionary with ingestion summary:
            - total_files: Number of files found
            - processed: Number successfully processed
            - failed: Number that failed
            - errors: List of error messages for failed files
        """
        if not self._is_configured():
            # An unconfigured feature must skip, not raise PermissionError on /var/sepa
            # every hour (#4025).
            self.logger.info("pain.002 ingestion skipped: no sepa_pain002_* directory configured")
            return {"total_files": 0, "processed": 0, "failed": 0, "errors": [], "skipped": True}

        self.logger.info("Starting pain.002 ingestion job")

        # Ensure directories exist
        for dir_path in [self.inbox_dir, self.archive_dir, self.error_dir]:
            os.makedirs(dir_path, exist_ok=True)

        # Scan for files
        xml_files = self.scan_directory()

        summary = {
            "total_files": len(xml_files),
            "processed": 0,
            "failed": 0,
            "errors": [],
        }

        # Process each file
        for file_path in xml_files:
            result = self.process_and_archive(file_path)

            if result.success:
                summary["processed"] += 1
            else:
                summary["failed"] += 1
                summary["errors"].append(
                    {
                        "file": file_path,
                        "error": result.error_message,
                    }
                )

        self.logger.info(
            f"Pain.002 ingestion complete: "
            f"{summary['processed']}/{summary['total_files']} processed, "
            f"{summary['failed']} failed"
        )

        return summary


# Module-level singleton instance
_pain002_ingestion_service_instance: Optional[Pain002IngestionService] = None


def get_pain002_ingestion_service() -> Pain002IngestionService:
    """
    Get the Pain002IngestionService instance.

    Returns a singleton instance of the service for efficiency.

    Returns:
        Pain002IngestionService instance configured from site config.
    """
    global _pain002_ingestion_service_instance
    if _pain002_ingestion_service_instance is None:
        _pain002_ingestion_service_instance = Pain002IngestionService()
    return _pain002_ingestion_service_instance


def run_pain002_ingestion() -> dict:
    """
    Entry point for scheduled task.

    This function is called by the scheduler (hourly) to run the
    pain.002 ingestion job.

    Returns:
        Ingestion summary dictionary.
    """
    service = get_pain002_ingestion_service()
    return service.run_ingestion_job()


__all__ = [
    "Pain002IngestionService",
    "get_pain002_ingestion_service",
    "run_pain002_ingestion",
]
