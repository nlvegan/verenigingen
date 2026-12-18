"""
Immutable Audit Trail System
Comprehensive audit logging for financial compliance

Features:
- Cryptographic integrity verification
- Chain of custody tracking
- Regulatory compliance logging
- Tamper-evident storage
- Query and reporting capabilities
"""

import hashlib
import json
import threading
import time
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

import frappe
from frappe import _
from frappe.utils import get_datetime, now_datetime
from frappe.utils.response import json_handler

from verenigingen.utils.security.client_ip import get_client_ip_or_none
from verenigingen.utils.service_user import restoring_session_user
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


class AuditEventType(Enum):
    """Types of audit events"""

    # Security events
    API_KEY_ROTATION = "api_key_rotation"
    WEBHOOK_VALIDATION = "webhook_validation"
    ENCRYPTION_OPERATION = "encryption_operation"

    # Financial events
    PAYMENT_CREATED = "payment_created"
    PAYMENT_UPDATED = "payment_updated"
    SETTLEMENT_PROCESSED = "settlement_processed"
    BALANCE_CHECKED = "balance_checked"
    CHARGEBACK_RECEIVED = "chargeback_received"
    MONITORING_CHECK = "monitoring_check"
    AUTOMATED_ACTION = "automated_action"

    # Compliance events
    DATA_EXPORT = "data_export"
    DATA_DELETION = "data_deletion"
    CONSENT_UPDATED = "consent_updated"
    REPORT_GENERATED = "report_generated"

    # System events
    CONFIGURATION_CHANGED = "configuration_changed"
    ERROR_OCCURRED = "error_occurred"
    RATE_LIMIT_EXCEEDED = "rate_limit_exceeded"
    CIRCUIT_BREAKER_TRIGGERED = "circuit_breaker_triggered"


class AuditSeverity(Enum):
    """Severity levels for audit events"""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class ImmutableAuditTrail:
    """
    Immutable audit trail with cryptographic integrity

    Provides:
    - Write-once audit entries
    - Cryptographic chaining
    - Integrity verification
    - Compliance reporting
    """

    # Case-insensitive substrings marking a details key as a secret or PII value.
    # Their values are redacted before an audit entry is hashed and persisted.
    _SENSITIVE_KEY_MARKERS = (
        "password",
        "passwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "authorization",
        "auth_token",
        "access_key",
        "private_key",
        "iban",
        "bic",
        "credit_card",
        "card_number",
        "cardnumber",
        "cvv",
    )
    _REDACTED = "***REDACTED***"

    def __init__(self):
        """Initialize audit trail system"""
        self.chain_lock = threading.RLock()
        self.buffer = []
        self.buffer_size = 100
        self.last_hash = self._get_last_hash()

    def _mask_sensitive_fields(self, data):
        """Redact secret/PII values from an audit `details` payload before it is
        hashed and stored in the Mollie Audit Log.

        The audit trail must record that an event happened without leaking
        credentials or bank/card data. Any key whose name contains one of
        `_SENSITIVE_KEY_MARKERS` has its value replaced with `_REDACTED`; the walk
        recurses into nested dicts and lists. Returns a new structure -- the
        caller's dict is never mutated -- so masking is applied consistently before
        the entry hash is computed (the persisted hash covers the masked data).
        """
        if isinstance(data, dict):
            masked = {}
            for key, value in data.items():
                if isinstance(key, str) and any(m in key.lower() for m in self._SENSITIVE_KEY_MARKERS):
                    masked[key] = self._REDACTED
                else:
                    masked[key] = self._mask_sensitive_fields(value)
            return masked
        if isinstance(data, (list, tuple)):
            return [self._mask_sensitive_fields(v) for v in data]
        return data

    def log_event(
        self,
        event_type: AuditEventType,
        severity: AuditSeverity,
        description: str,
        details: Optional[Dict[str, Any]] = None,
        user: Optional[str] = None,
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
    ) -> str:
        """
        Log an audit event

        Args:
            event_type: Type of event
            severity: Event severity
            description: Human-readable description
            details: Additional event details
            user: User who triggered event
            entity_type: Related entity type (e.g., 'Payment')
            entity_id: Related entity ID

        Returns:
            str: Event hash for reference
        """
        with self.chain_lock:
            # Create audit entry
            audit_entry = {
                "event_type": event_type.value,
                "severity": severity.value,
                "description": description,
                "details": self._reserve_tombstone_key(self._mask_sensitive_fields(details or {})),
                "user": user or frappe.session.user,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "timestamp": now_datetime().isoformat(),
                "sequence": int(time.time() * 1000),  # Use timestamp as sequence for now
                "previous_hash": self.last_hash,
            }

            # Add system context
            audit_entry["context"] = self._get_system_context()

            # Hash the payload exactly as it will be stored (#4411): normalise it to what a
            # JSON round trip returns, substituting a marker for anything unserialisable
            self._normalise_payload(audit_entry)
            audit_entry["hash_version"] = self.HASH_VERSION

            # Calculate entry hash
            entry_hash = self._calculate_entry_hash(audit_entry)
            audit_entry["hash"] = entry_hash

            # Store in buffer
            self.buffer.append(audit_entry)

            # Update last hash for chaining
            self.last_hash = entry_hash

            # Flush buffer if needed
            if len(self.buffer) >= self.buffer_size:
                self._flush_buffer()

            return entry_hash

    # Entry hash formula. Rows written before #4411 have no `hash_version` in their event_data and are
    # version 1, which hashes the envelope only. Version 2 also commits to the payload (details,
    # entity_type, entity_id, context), so rewriting a stored payload is detected.
    HASH_VERSION = 2
    _PAYLOAD_KEYS = ("details", "entity_type", "entity_id", "context")
    _TOMBSTONE_KEYS = {"tombstone", "reason", "payload_digest"}
    # Hashed text column a truncated tombstone may cut (#4378 part C). `event_type` is always an
    # AuditEventType value and cannot overflow its column, so it is not here. The cut value is kept whole
    # in the tombstone's `truncated_fields`, so the entry hash still verifies.
    _TRUNCATABLE_FIELDS = ("description",)

    @staticmethod
    def _canonical_json(value) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=json_handler)

    def _payload_digest(self, payload: Dict[str, Any]) -> str:
        """SHA-256 of the canonical payload. Callers pass what is STORED (after `_normalise_payload`)."""
        canonical = self._canonical_json({k: payload.get(k) for k in self._PAYLOAD_KEYS})
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _reserve_tombstone_key(details):
        """Only the flush path may create a tombstone (details["tombstone"] is how `verify_integrity`
        recognises one). A caller's own top-level `tombstone` key is renamed `caller_tombstone`, so it
        is stored and hashed like any other detail instead of being read as a malformed tombstone."""
        if isinstance(details, dict) and "tombstone" in details:
            details = {("caller_tombstone" if k == "tombstone" else k): v for k, v in details.items()}
        return details

    def _normalise_payload(self, entry: Dict[str, Any]) -> None:
        """Replace each payload value by what a JSON round trip returns, so the hash computed now equals
        the one recomputed from the stored row. A value that cannot be serialised is replaced by a marker
        BEFORE hashing, so the stored marker is what the hash covers (#4378 stores such details this way).

        Only the exception CLASS is logged: a TypeError from the JSON handler embeds the repr of the
        offending object, which can carry fields `_mask_sensitive_fields` never saw.
        """
        for key in self._PAYLOAD_KEYS:
            try:
                # allow_nan=False: MariaDB rejects NaN/inf, which would fail the insert three times
                entry[key] = json.loads(json.dumps(entry.get(key), default=json_handler, allow_nan=False))
            except Exception as e:
                entry[key] = {f"{key}_unserialisable": True}
                frappe.log_error(
                    title="Audit Trail details unserialisable",
                    message=(
                        f"Audit entry ({entry['event_type']}) was stored without its {key}: "
                        f"{type(e).__name__}"
                    ),
                )

    def _calculate_entry_hash(self, entry: Dict[str, Any]) -> str:
        """
        Calculate cryptographic hash for audit entry

        Args:
            entry: Audit entry dictionary; `hash_version` (default 1) selects the formula

        Returns:
            str: SHA-256 hash
        """
        hashed = {
            "event_type": entry["event_type"],
            "severity": entry["severity"],
            "description": entry["description"],
            "timestamp": entry["timestamp"],
            "sequence": entry["sequence"],
            "previous_hash": entry["previous_hash"],
            "user": entry["user"],
        }
        if entry.get("hash_version", 1) >= 2:
            hashed["hash_version"] = entry["hash_version"]
            # a tombstone carries the digest of the payload it replaced
            hashed["payload_digest"] = entry.get("payload_digest") or self._payload_digest(entry)
        # Create deterministic string representation
        hash_input = json.dumps(hashed, sort_keys=True)

        return hashlib.sha256(hash_input.encode("utf-8")).hexdigest()

    def _parse_chain_metadata(self, event_data: Optional[str]) -> Optional[Dict[str, Any]]:
        """
        Extract this trail's chain metadata from an entry's event_data.

        The Mollie Audit Log table is a shared sink — other writers add
        standalone entries that carry no chain linkage. An entry belongs to
        this trail's chain only if its event_data JSON contains BOTH the
        ``sequence`` and ``previous_hash`` keys written by ``_flush_buffer``.

        Returns:
            Dict with ``sequence`` and ``previous_hash`` for chain entries,
            or None for non-chain entries.
        """
        if not event_data:
            return None
        try:
            data = json.loads(event_data)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict) or "sequence" not in data or "previous_hash" not in data:
            return None
        return {"sequence": data["sequence"], "previous_hash": data["previous_hash"]}

    def _recompute_entry_hash(self, entry: Dict[str, Any]) -> str:
        """
        Recompute a stored entry's chain hash exactly as ``_calculate_entry_hash``
        produced it at write time, for tamper detection.

        The original hashed ``now_datetime().isoformat()`` (a 'T'-separated
        string); the timestamp column is ``datetime(6)``, so reconstructing via
        ``get_datetime(...).isoformat()`` reproduces that string at microsecond
        precision whether the DB layer returns a datetime or a string.

        ``entry`` carries the row's ``hash_version`` and, for version 2, its stored payload.
        """
        rebuilt = {
            "event_type": entry["event_type"],
            "severity": entry["severity"],
            "description": entry["description"],
            "timestamp": get_datetime(entry["timestamp"]).isoformat(),
            "sequence": entry["sequence"],
            "previous_hash": entry["previous_hash"],
            "user": entry["user"],
            "hash_version": entry["hash_version"],
        }
        for key in self._PAYLOAD_KEYS:
            rebuilt[key] = entry.get(key)
        if entry.get("payload_digest"):
            rebuilt["payload_digest"] = entry["payload_digest"]
        return self._calculate_entry_hash(rebuilt)

    def _payload_problem_for(self, row: Dict[str, Any], data: Dict[str, Any]) -> Optional[str]:
        """A reason the row's hash cannot be checked at all, or None. Loads the payload for version 2."""
        version = row["hash_version"]
        if type(version) is not int or version not in (1, self.HASH_VERSION):
            return f"unknown hash_version {version!r}"
        if version == 1:
            return None
        return self._stored_payload_problem(row, data)

    def _stored_payload_problem(self, row: Dict[str, Any], data: Dict[str, Any]) -> Optional[str]:
        """Load the payload of a stored row into ``row``. Returns a problem description, or None.

        A tombstone (#4378) replaced a payload that could not be stored; it carries the digest of
        that payload, which is then used in place of a recomputed one. Its other fields must be the
        bare tombstone shape, so the digest cannot be used to smuggle a different payload through.
        """
        for key in self._PAYLOAD_KEYS:
            row[key] = data.get(key)
        details = row["details"]
        if not (isinstance(details, dict) and details.get("tombstone") is True):
            return None
        truncated = details.get("truncated_fields")
        bare = (
            set(details) - {"truncated_fields"} == self._TOMBSTONE_KEYS
            and (truncated is None or self._is_truncated_fields(truncated))
            and isinstance(details["payload_digest"], str)
            and row["entity_type"] is None
            and row["entity_id"] is None
            and row["context"] == {}
        )
        if not bare:
            return "malformed tombstone"
        row["payload_digest"] = details["payload_digest"]
        if truncated and not self._truncation_is_genuine(row, truncated):
            return "malformed tombstone"
        # the column holds a cut of these; the hash covers the whole value
        row.update(truncated or {})
        return None

    def _truncation_is_genuine(self, row: Dict[str, Any], truncated: Dict[str, str]) -> bool:
        """Each claimed cut must be one the flush would have made: the whole value really overflows its
        column AND the stored column is exactly that value cut to the column. Otherwise `truncated_fields`
        could stand in for the hashed value of a row whose column was rewritten, or of a row that never
        overflowed."""
        limits = self._column_limits()
        for field, full in truncated.items():
            if field not in limits:
                return False
            cut = self._cut_to_column(full, *limits[field])
            if cut == full or row.get(field) != cut:
                return False
        return True

    def _is_truncated_fields(self, truncated) -> bool:
        return (
            isinstance(truncated, dict)
            and bool(truncated)
            and set(truncated) <= set(self._TRUNCATABLE_FIELDS)
            and all(isinstance(v, str) for v in truncated.values())
        )

    def _get_system_context(self) -> Dict[str, Any]:
        """
        Get system context for audit entry

        Returns:
            Dict with system information
        """
        context = {
            "site": frappe.local.site,
            "session_id": frappe.session.sid if hasattr(frappe.session, "sid") else None,
        }

        # Add request context if available
        try:
            if hasattr(frappe.local, "request") and frappe.local.request:
                context.update(
                    {
                        "ip_address": get_client_ip_or_none(),
                        "user_agent": frappe.local.request.environ.get("HTTP_USER_AGENT"),
                        "request_method": frappe.local.request.method,
                        "request_path": frappe.local.request.path,
                    }
                )
        except (AttributeError, TypeError):
            # No request context available (e.g., in console or background job)
            pass

        return context

    # NOTE: Sequence functionality disabled temporarily due to missing field in DocType
    # def _get_next_sequence(self) -> int:
    #     """
    #     Get next sequence number
    #
    #     Returns:
    #         int: Next sequence number
    #     """
    #     # Get the current maximum sequence number from the audit log
    #     max_seq = frappe.db.sql(
    #         """
    #         SELECT COALESCE(MAX(CAST(sequence AS UNSIGNED)), 0) as max_seq
    #         FROM `tabMollie Audit Log`
    #         WHERE creation >= CURRENT_DATE
    #     """,
    #         as_dict=True,
    #     )
    #
    #     if max_seq and len(max_seq) > 0:
    #         return max_seq[0]["max_seq"] + 1
    #     return 1

    def _get_last_hash(self) -> Optional[str]:
        """
        Get hash of the most recent entry that belongs to THIS trail's chain.

        The table is shared with other audit writers, so we must skip their
        standalone entries (which carry no ``previous_hash`` marker) — otherwise
        the next chained entry would link to an unrelated hash and break
        verification. The JSON_CONTAINS_PATH filter requires BOTH chain markers
        so ``LIMIT 1`` lands directly on the most recent genuine chain entry,
        regardless of how many unrelated rows were inserted after it.

        Returns:
            str: Last chain entry hash or None
        """
        candidates = frappe.db.sql(
            """
            SELECT integrity_hash, event_data
            FROM `tabMollie Audit Log`
            WHERE JSON_VALID(event_data)
              AND JSON_CONTAINS_PATH(event_data, 'all', '$.sequence', '$.previous_hash')
            ORDER BY creation DESC
            LIMIT 1
        """,
            as_dict=True,
        )

        if candidates and self._parse_chain_metadata(candidates[0].get("event_data")) is not None:
            return candidates[0]["integrity_hash"]
        return None

    def _map_severity_to_status(self, severity: str) -> str:
        """
        Map audit severity to DocType status field values

        Args:
            severity: Audit severity (info, warning, error, critical)

        Returns:
            str: Mapped status (success, warning, failed)
        """
        severity_mapping = {
            AuditSeverity.INFO.value: "success",
            AuditSeverity.WARNING.value: "warning",
            AuditSeverity.ERROR.value: "failed",
            AuditSeverity.CRITICAL.value: "failed",
        }
        return severity_mapping.get(severity, "warning")

    # An entry whose insert keeps failing (not a serialisation problem, which is handled by storing it
    # without its details) is retried this many times, then stored as a tombstone so it cannot block
    # every later flush. It is never dropped: a missing row breaks the next entry's previous_hash (#4378).
    MAX_FLUSH_ATTEMPTS = 3

    def _flush_buffer(self):
        """Flush audit buffer to database.

        An entry leaves the buffer the moment its row is inserted, so a failure part-way
        never re-inserts the already-written prefix on the next flush (#4378).
        """
        with self.chain_lock:
            written = []
            while self.buffer:
                entry = self.buffer[0]
                try:
                    self._insert_audit_row(entry)
                except NON_RESUMABLE_DB_ERRORS:
                    # 1213 rolls back the whole transaction, including the rows this flush already
                    # inserted: put them back in front, in order, and let the transaction owner restart (#3002)
                    self.buffer[0:0] = written
                    raise
                except Exception as e:
                    try:
                        retry_now = self._record_flush_failure(entry, e)
                    except NON_RESUMABLE_DB_ERRORS:
                        # a lock error from the failure path's own read: same restore as above
                        self.buffer[0:0] = written
                        raise
                    if retry_now:
                        continue
                    return
                self.buffer.pop(0)
                written.append(entry)

    def _record_flush_failure(self, entry, error):
        """Log one Error Log row for a failed insert. Returns True when the entry should be retried
        at once, as a tombstone.

        Only the exception CLASS is logged: a TypeError from the JSON handler embeds the repr of the
        offending object, which can carry fields `_mask_sensitive_fields` never saw.
        """
        reason = type(error).__name__
        tombstone_now = False
        if entry.get("_tombstone") and "_truncated" not in entry and self._try_truncate_for_retry(entry):
            tombstone_now = True
            outcome = "its tombstone could not be stored; retrying it with over-long text cut to the column"
        elif entry.get("_tombstone"):
            outcome = "even its tombstone could not be stored; it stays at the head of the buffer"
        else:
            entry["_flush_failures"] = entry.get("_flush_failures", 0) + 1
            if entry["_flush_failures"] >= self.MAX_FLUSH_ATTEMPTS:
                entry["_tombstone"] = reason
                tombstone_now = True
                outcome = f"attempt {entry['_flush_failures']}/{self.MAX_FLUSH_ATTEMPTS}; storing a tombstone"
            else:
                outcome = f"attempt {entry['_flush_failures']}/{self.MAX_FLUSH_ATTEMPTS}; will retry"
        frappe.log_error(
            title="Audit Trail flush failed",
            message=f"Could not store audit entry {entry['hash']} ({entry['event_type']}): {reason}, {outcome}",
        )
        return tombstone_now

    def _try_truncate_for_retry(self, entry) -> bool:
        """`_truncate_for_retry`, except that this runs on the failure path and reads the database:
        a failed read (a lost connection) must not replace the old log-and-return with an exception,
        so it means "nothing to retry". A lock error still propagates, as everywhere else."""
        try:
            return self._truncate_for_retry(entry)
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception:  # noqa: BLE001 - the caller logs the failure and keeps the entry at the head
            return False

    def _truncate_for_retry(self, entry) -> bool:
        """Second-stage tombstone (#4378 part C): mark each text field the entry overflows its column
        with, keeping the whole value in `entry["_truncated"]` (stored in the tombstone's
        `truncated_fields`). Returns False when nothing overflows: the failure was not about length and
        a retry would be the identical insert.

        Only `description` can overflow, and it is hashed, so the full value
        travels with the row and `verify_integrity` hashes that, not the cut column. The digest and
        the chain fields (sequence, previous_hash, integrity_hash) are never touched.
        """
        cut = {
            field: entry[field]
            for field, (data_type, limit) in self._column_limits().items()
            if self._cut_to_column(entry[field], data_type, limit) != entry[field]
        }
        if cut:
            entry["_truncated"] = cut
        return bool(cut)

    def _column_limits(self) -> Dict[str, Tuple[str, int]]:
        """(data_type, limit) of each truncatable column, as the database holds it: a TEXT limit is
        in bytes, a varchar limit in characters."""
        rows = frappe.db.sql(
            "SELECT column_name, data_type, character_maximum_length FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = 'tabMollie Audit Log' "
            "AND column_name IN %(names)s",
            {"names": self._TRUNCATABLE_FIELDS},
        )
        return {name: (data_type, limit) for name, data_type, limit in rows}

    @staticmethod
    def _cut_to_column(value: str, data_type: str, limit: int) -> str:
        """`value` cut to what the column holds, never splitting a character."""
        if data_type.endswith("text"):
            return value.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
        return value[:limit]

    def _serialise_event_data(self, entry):
        """JSON for the row's event_data.

        `log_event` already normalised the payload (unserialisable values became markers) before it
        hashed it, so what is stored here is what the version-2 hash covers. An entry whose insert
        keeps failing is stored as a tombstone (see `_record_flush_failure`): a missing row would
        break the next entry's `previous_hash` link.
        """
        if entry.get("_tombstone"):
            # sequence and previous_hash keep the chain continuous; the payload is a bare marker
            return json.dumps(
                {
                    "details": {
                        "tombstone": True,
                        "reason": entry["_tombstone"],
                        # the hash covers the payload this replaces; its digest keeps the row verifiable
                        "payload_digest": self._payload_digest(entry),
                        **({"truncated_fields": entry["_truncated"]} if entry.get("_truncated") else {}),
                    },
                    "entity_type": None,
                    "entity_id": None,
                    "context": {},
                    "sequence": entry["sequence"],
                    "previous_hash": entry["previous_hash"],
                    "hash_version": entry.get("hash_version", 1),
                }
            )
        payload = {k: entry[k] for k in self._PAYLOAD_KEYS}
        payload["sequence"] = entry["sequence"]
        payload["previous_hash"] = entry["previous_hash"]
        payload["hash_version"] = entry.get("hash_version", 1)
        return json.dumps(payload, default=json_handler)

    def _insert_audit_row(self, entry):
        """Insert one buffered entry as a Mollie Audit Log row, unless it is already stored.

        Idempotent on the entry's `integrity_hash`: after a 1205 only the failing statement is rolled
        back, so the rows this flush inserted earlier are still live although `_flush_buffer` restored
        them to the buffer, and a caller that swallows the error and commits would otherwise get them
        inserted twice. After a 1213 they are gone and are inserted again.
        """
        if self._audit_row_exists(entry):
            return
        # Populate the CANONICAL fields (event_type / severity / description / event_data) that current
        # queries read; the legacy action/status/details fields are kept in sync for backward
        # compatibility.
        audit_log = frappe.new_doc("Mollie Audit Log")
        columns = self._columns_for(entry)
        audit_log.event_type = entry["event_type"]
        audit_log.severity = entry["severity"]
        audit_log.description = columns["description"]
        audit_log.event_data = self._serialise_event_data(entry)
        # Legacy fields (kept in sync for backward compatibility)
        audit_log.action = entry["event_type"]
        audit_log.status = self._map_severity_to_status(entry["severity"])
        audit_log.details = audit_log.event_data
        audit_log.user = entry["user"]
        audit_log.timestamp = entry["timestamp"]
        audit_log.integrity_hash = entry["hash"]

        # Save audit log - use system user context for audit operations
        # and hand the caller's own session back, not the audit entry's user (#2515)
        with restoring_session_user():
            frappe.set_user("Administrator")
            audit_log.insert()

    def _columns_for(self, entry) -> Dict[str, str]:
        """The text columns to store: the entry's own values, cut to the column for a truncated tombstone."""
        columns = {field: entry[field] for field in self._TRUNCATABLE_FIELDS}
        if entry.get("_truncated"):
            for field, (data_type, limit) in self._column_limits().items():
                columns[field] = self._cut_to_column(columns[field], data_type, limit)
        return columns

    def _audit_row_exists(self, entry):
        """True when this entry's row is already stored.

        `integrity_hash` is not indexed; `creation` is, and a row is always created after the entry
        was logged, so bounding by it keeps the lookup to the rows written since then.
        """
        return bool(
            frappe.db.exists(
                "Mollie Audit Log",
                {"integrity_hash": entry["hash"], "creation": [">=", get_datetime(entry["timestamp"])]},
            )
        )

    def verify_integrity(
        self, start_date: Optional[datetime] = None, end_date: Optional[datetime] = None
    ) -> Tuple[bool, List[str]]:
        """
        Verify audit trail integrity. Returns (is_valid, errors); tombstones are NOT errors, list
        them with `verify_integrity_with_tombstones`.

        Limits, inherent to an unkeyed hash chain: a version-2 row converted into a bare tombstone
        that keeps its ORIGINAL payload_digest verifies clean (its content is erased, with no other
        trace than the tombstone), and so does downgrading the LAST version-2 row to version 1 with
        its hash recomputed. Anyone able to write the table can also recompute the whole chain.
        Version-1 rows never covered their payload.

        Args:
            start_date: Start of verification period
            end_date: End of verification period

        Returns:
            Tuple of (is_valid, list_of_errors)
        """
        valid, errors, _tombstones = self.verify_integrity_with_tombstones(start_date, end_date)
        return valid, errors

    def verify_integrity_with_tombstones(
        self, start_date: Optional[datetime] = None, end_date: Optional[datetime] = None
    ) -> Tuple[bool, List[str], List[Dict[str, Any]]]:
        """`verify_integrity` plus the tombstone rows of the chain (name, sequence, reason), as an
        audit signal: a real tombstone needs three failed flushes, so they are rare."""
        errors = []
        tombstones = []

        # Get audit entries in order
        filters = {}
        if start_date:
            filters["timestamp"] = [">=", start_date]
        if end_date:
            if "timestamp" in filters:
                filters["timestamp"] = ["between", [start_date, end_date]]
            else:
                filters["timestamp"] = ["<=", end_date]

        # Read the real columns. `previous_hash` and `sequence` are NOT columns —
        # they live inside the event_data JSON — so they are parsed out below.
        rows = frappe.get_all(
            "Mollie Audit Log",
            filters=filters,
            fields=[
                "name",
                "integrity_hash",
                "event_type",
                "severity",
                "description",
                "user",
                "timestamp",
                "event_data",
                "creation",
            ],
            order_by="creation asc",
        )

        # Keep only entries that belong to THIS trail's chain; the table is a
        # shared sink for other audit writers whose standalone entries carry no
        # linkage and must be ignored here.
        chain = []
        for row in rows:
            meta = self._parse_chain_metadata(row.get("event_data"))
            if meta is None:
                continue
            row["sequence"] = meta["sequence"]
            row["previous_hash"] = meta["previous_hash"]
            data = json.loads(row["event_data"])
            # no hash_version = a row written before #4411: the envelope-only formula
            row["hash_version"] = data.get("hash_version", 1)
            row["payload_problem"] = self._payload_problem_for(row, data)
            chain.append(row)

        if not chain:
            return True, [], []

        # Order by the trail's own monotonic sequence, not DB creation —
        # interleaved non-chain rows must not distort the relative ordering.
        # `sequence` is wall-clock milliseconds and can collide within a single
        # flush, so tie-break on `creation` (DB insert order == hash-link order)
        # to keep the linkage check correct even when two entries share an ms.
        chain.sort(key=lambda r: (r["sequence"], r["creation"]))

        # Verify chain integrity
        for i, entry in enumerate(chain):
            # Verify hash linkage to the previous chain entry
            if i > 0:
                expected_previous = chain[i - 1]["integrity_hash"]
                if entry["previous_hash"] != expected_previous:
                    errors.append(
                        f"Chain broken at sequence {entry['sequence']}: "
                        f"expected previous hash {expected_previous}, got {entry['previous_hash']}"
                    )

            # Verify the entry's own content against its stored chain hash
            if entry["payload_problem"]:
                errors.append(f"Integrity check failed for entry {entry['name']}: {entry['payload_problem']}")
            elif self._recompute_entry_hash(entry) != entry["integrity_hash"]:
                errors.append(f"Integrity check failed for entry {entry['name']}")
            if entry.get("payload_digest"):
                tombstones.append(
                    {
                        "name": entry["name"],
                        "sequence": entry["sequence"],
                        "reason": entry["details"].get("reason"),
                    }
                )

        return len(errors) == 0, errors, tombstones

    def query_events(
        self,
        event_types: Optional[List[AuditEventType]] = None,
        severities: Optional[List[AuditSeverity]] = None,
        user: Optional[str] = None,
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """
        Query audit events

        Args:
            event_types: Filter by event types
            severities: Filter by severities
            user: Filter by user
            entity_type: Filter by entity type
            entity_id: Filter by entity ID
            start_date: Start date filter
            end_date: End date filter
            limit: Maximum results

        Returns:
            List of audit events
        """
        # Flush buffer first to include recent events
        self._flush_buffer()

        # Build filters
        filters = {}

        if event_types:
            filters["action"] = ["in", [et.value for et in event_types]]

        if severities:
            filters["status"] = ["in", [s.value for s in severities]]

        if user:
            filters["user"] = user

        if start_date:
            filters["timestamp"] = [">=", start_date]

        if end_date:
            if "timestamp" in filters:
                filters["timestamp"] = ["between", [start_date, end_date]]
            else:
                filters["timestamp"] = ["<=", end_date]

        # Execute query
        results = frappe.get_all(
            "Mollie Audit Log", filters=filters, fields=["*"], order_by="timestamp desc", limit=limit
        )

        # Parse and filter by entity if needed
        filtered_results = []
        for result in results:
            if result.get("details"):
                try:
                    details = json.loads(result["details"])

                    # Filter by entity
                    if entity_type and details.get("entity_type") != entity_type:
                        continue
                    if entity_id and details.get("entity_id") != entity_id:
                        continue

                    # Add parsed details to result
                    result["parsed_details"] = details
                    filtered_results.append(result)
                except:
                    filtered_results.append(result)
            else:
                filtered_results.append(result)

        return filtered_results

    def generate_compliance_report(
        self, start_date: datetime, end_date: datetime, report_type: str = "summary"
    ) -> Dict[str, Any]:
        """
        Generate compliance report

        Args:
            start_date: Report start date
            end_date: Report end date
            report_type: Type of report (summary/detailed)

        Returns:
            Dict with report data
        """
        # Verify integrity first
        is_valid, errors = self.verify_integrity(start_date, end_date)

        # Query events
        events = self.query_events(start_date=start_date, end_date=end_date, limit=10000)

        # Generate statistics
        stats = {
            "total_events": len(events),
            "integrity_valid": is_valid,
            "integrity_errors": errors,
            "events_by_type": {},
            "events_by_severity": {},
            "events_by_user": {},
            "critical_events": [],
        }

        # Analyze events
        for event in events:
            # Count by type
            event_type = event.get("action", "unknown")
            stats["events_by_type"][event_type] = stats["events_by_type"].get(event_type, 0) + 1

            # Count by severity
            severity = event.get("status", "unknown")
            stats["events_by_severity"][severity] = stats["events_by_severity"].get(severity, 0) + 1

            # Count by user
            user = event.get("user", "unknown")
            stats["events_by_user"][user] = stats["events_by_user"].get(user, 0) + 1

            # Collect critical events
            if severity == AuditSeverity.CRITICAL.value:
                stats["critical_events"].append(
                    {
                        "timestamp": event.get("timestamp"),
                        "action": event_type,
                        "user": user,
                        "description": event.get("parsed_details", {}).get("description", ""),
                    }
                )

        report = {
            "report_type": report_type,
            "period": {"start": start_date.isoformat(), "end": end_date.isoformat()},
            "generated_at": datetime.now().isoformat(),
            "statistics": stats,
        }

        # Add detailed events if requested
        if report_type == "detailed":
            report["events"] = events[:1000]  # Limit to prevent huge reports

        # Log report generation
        self.log_event(
            AuditEventType.REPORT_GENERATED,
            AuditSeverity.INFO,
            f"Compliance report generated for {start_date} to {end_date}",
            details={"report_type": report_type, "event_count": len(events)},
        )

        return report


# Global audit trail instance
_audit_trail = None


def get_audit_trail() -> ImmutableAuditTrail:
    """
    Get global audit trail instance

    Returns:
        ImmutableAuditTrail singleton
    """
    global _audit_trail
    if _audit_trail is None:
        _audit_trail = ImmutableAuditTrail()
    return _audit_trail
