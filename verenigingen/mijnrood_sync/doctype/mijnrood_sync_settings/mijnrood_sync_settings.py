import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from verenigingen.utils.security.api_security_framework import (
    OperationType,
    high_security_api,
    standard_api,
)
from verenigingen.utils.single_writer_fields import keep_stored_single_fields
from verenigingen.utils.stored_row import reload_from_stored_row

# Fields the poller writes with ``db_set(..., update_modified=False)``. ``modified`` does not
# move, so Frappe's timestamp check cannot refuse a stale save, and a Single save rewrites
# every tabSingles row from the in-memory doc (#2340).
POLLER_OWNED_FIELDS = (
    "last_division_contacts_hash",
    "last_sync_time",
    "last_sync_status",
    "last_sync_message",
    "total_events_pending",
)


class MijnRoodSyncSettings(Document):
    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.ADMIN)
    def test_connection(self):
        """Test SSH tunnel and database connectivity."""
        from verenigingen.mijnrood_sync.client import MijnRoodDatabaseClient

        try:
            client = MijnRoodDatabaseClient(settings=self)
            with client:
                row_count = client.test_query()
            self.db_set(
                "connection_status", _("Connected successfully ({0} rows in admin_member)").format(row_count)
            )
            frappe.db.commit()
            return {"success": True, "message": _("Connection successful"), "row_count": row_count}
        except Exception as e:
            error_msg = str(e)[:500]
            self.db_set("connection_status", _("Connection failed: {0}").format(error_msg))
            frappe.db.commit()
            frappe.log_error(frappe.get_traceback(), "MijnRood Connection Test Failed")
            return {"success": False, "message": error_msg}

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.ADMIN)
    def diagnose_ssh_auth(self, attempt_handshake: bool = False):
        """Report which SSH auth path would fire and what key (if any) parses.

        Does NOT return raw key material, passphrase, or password. Safe
        to invoke from the UI — only non-sensitive metadata (key type,
        bit length, fingerprint, and which fields are populated) leaves
        the server. Useful for diagnosing AuthenticationException when
        you can't see what's in the encrypted Password fields.

        When ``attempt_handshake`` is True, additionally opens a real
        SSH Transport to the configured host, attempts user
        authentication, and returns paramiko's DEBUG log lines and the
        negotiated KEX / host-key / cipher / MAC algorithms. The
        transport is closed before the response is returned. Useful for
        debugging connection failures against legacy SSH servers
        (e.g. OpenSSH 5.3) where the failure mode isn't visible from
        the static config inspection alone.
        """
        import io
        import os

        # frappe converts query string "true"/"1" to bool only sometimes —
        # normalise so the JS dialog checkbox lands as a proper bool here.
        if isinstance(attempt_handshake, str):
            attempt_handshake = attempt_handshake.lower() in ("1", "true", "yes")

        import paramiko

        from verenigingen.mijnrood_sync.ssh_auth import build_ssh_auth_kwargs

        report: dict = {
            "ssh_host": self.ssh_host,
            "ssh_port": self.ssh_port,
            "ssh_username": self.ssh_username,
            "ssh_legacy_compat": bool(getattr(self, "ssh_legacy_compat", 0)),
            "fields_set": {
                "ssh_private_key": bool(self.ssh_private_key),
                "ssh_private_key_path": bool(self.ssh_private_key_path),
                "ssh_password": bool(self.ssh_password),
                "ssh_key_passphrase": bool(getattr(self, "ssh_key_passphrase", None)),
            },
        }

        try:
            auth = build_ssh_auth_kwargs(self)
        except Exception as exc:
            report["selected_path"] = "error"
            report["error"] = f"build_ssh_auth_kwargs raised: {type(exc).__name__}: {exc}"
            return report

        if "pkey" in auth:
            report["selected_path"] = "stored_key"
            pkey = auth["pkey"]
            report["key_type"] = pkey.get_name()
            report["fingerprint_sha256_hex"] = pkey.get_fingerprint().hex()
            if hasattr(pkey, "get_bits"):
                try:
                    report["key_bits"] = pkey.get_bits()
                except Exception:
                    pass
        elif "key_filename" in auth:
            report["selected_path"] = "key_file"
            path = auth["key_filename"]
            report["key_file_path"] = path
            report["key_file_exists"] = os.path.isfile(path)
            if report["key_file_exists"]:
                try:
                    st = os.stat(path)
                    report["key_file_mode"] = oct(st.st_mode & 0o777)
                except OSError as exc:
                    report["key_file_stat_error"] = str(exc)
                try:
                    with open(path, encoding="utf-8") as f:
                        content = f.read()
                    for cls in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
                        try:
                            pkey = cls.from_private_key(io.StringIO(content), password=auth.get("passphrase"))
                            report["key_type"] = pkey.get_name()
                            report["fingerprint_sha256_hex"] = pkey.get_fingerprint().hex()
                            break
                        except Exception:
                            continue
                except Exception as exc:
                    report["key_parse_error"] = f"{type(exc).__name__}: {exc}"
        elif "password" in auth:
            report["selected_path"] = "password"
            report["password_length"] = len(auth["password"])
        else:
            report["selected_path"] = "none_configured"

        # Indicate which paramiko build is in use — relevant for the
        # ssh-rsa/ssh-dss host-key issues seen on paramiko 4.x.
        report["paramiko_version"] = paramiko.__version__

        if attempt_handshake:
            report["handshake"] = self._run_handshake_probe(auth)

        return report

    def _run_handshake_probe(self, auth: dict) -> dict:
        """Attempt a real SSH handshake and capture paramiko's DEBUG log.

        Opens a paramiko Transport, applies the same algorithm overrides
        used by the production sync (ssh-rsa host-key fallback, optional
        rsa-sha2 disable when legacy compat is on), and tries pubkey or
        password auth depending on what's configured. Returns a dict with
        success/error status, negotiated algorithms, and the captured
        log. The transport is always closed before returning.

        Log capture targets only the ``paramiko`` logger to avoid pulling
        in unrelated handlers, and routes through an isolated handler so
        concurrent requests can't see each other's logs.
        """
        import io
        import logging

        import paramiko

        from verenigingen.mijnrood_sync.ssh_auth import (
            build_disabled_algorithms,
            build_host_key_types,
            parse_pkey_from_string,
        )

        host = self.ssh_host
        port = int(self.ssh_port or 22)
        username = self.ssh_username

        result: dict = {
            "attempted": True,
            "host": host,
            "port": port,
        }

        if not host or not username:
            result["error"] = "ssh_host or ssh_username not set"
            return result

        # Set up isolated DEBUG capture on the paramiko logger.
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        paramiko_logger = logging.getLogger("paramiko")
        previous_level = paramiko_logger.level
        paramiko_logger.setLevel(logging.DEBUG)
        paramiko_logger.addHandler(handler)

        transport = None
        try:
            disabled = build_disabled_algorithms(self)
            if disabled:
                result["disabled_algorithms"] = disabled
                transport = paramiko.Transport((host, port), disabled_algorithms=disabled)
            else:
                transport = paramiko.Transport((host, port))

            opts = transport.get_security_options()
            opts.key_types = build_host_key_types()
            result["offered_host_key_types"] = list(opts.key_types)

            # Resolve pkey path here so we can probe key-file auth too.
            pkey = auth.get("pkey")
            if pkey is None and "key_filename" in auth:
                with open(auth["key_filename"], encoding="utf-8") as f:
                    pkey = parse_pkey_from_string(f.read(), auth.get("passphrase"))

            if pkey is not None:
                transport.connect(username=username, pkey=pkey)
                result["auth_method"] = "publickey"
            elif "password" in auth:
                transport.connect(username=username, password=auth["password"])
                result["auth_method"] = "password"
            else:
                result["error"] = "No auth method configured (key/password)"
                return result

            remote_key = transport.get_remote_server_key()
            result["success"] = True
            result["remote_host_key_type"] = remote_key.get_name() if remote_key else None
            if remote_key is not None:
                result["remote_host_key_fingerprint_sha256_hex"] = remote_key.get_fingerprint().hex()

            # Snapshot the negotiated algorithms for diagnostic reference.
            # These attributes only become populated after KEX completes.
            result["negotiated"] = {
                "local_kex_init": getattr(transport, "local_kex_init", None),
                "remote_kex_init": getattr(transport, "remote_kex_init", None),
                "remote_version": getattr(transport, "remote_version", None),
                "local_version": getattr(transport, "local_version", None),
            }
            # local_kex_init / remote_kex_init are raw bytes blobs — drop
            # them to keep the response readable. The DEBUG log shows the
            # negotiated cipher/MAC/KEX in human-readable form already.
            for k in ("local_kex_init", "remote_kex_init"):
                if isinstance(result["negotiated"].get(k), (bytes, bytearray)):
                    result["negotiated"][k] = "<bytes; see log>"
        except Exception as exc:
            result["success"] = False
            result["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
            paramiko_logger.removeHandler(handler)
            paramiko_logger.setLevel(previous_level)

        # Cap the log to prevent runaway response size on chatty failures.
        log_text = buf.getvalue()
        max_len = 64 * 1024
        if len(log_text) > max_len:
            log_text = log_text[-max_len:]
            result["log_truncated"] = True
        result["paramiko_log"] = log_text
        return result

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.ADMIN)
    def trigger_sync_now(self):
        """Enqueue an immediate sync job."""
        frappe.enqueue(
            "verenigingen.mijnrood_sync.tasks.run_mijnrood_sync",
            queue="long",
            timeout=3600,
            job_name="mijnrood_sync_manual",
        )
        return {"success": True, "message": _("Sync job enqueued")}

    def validate(self):
        """Validate settings before save."""
        # Never write a stale copy of the poller's state back (#2340): a form loaded before
        # a poll holds the old division-contacts hash and would re-announce its changes.
        keep_stored_single_fields(self, POLLER_OWNED_FIELDS, coerce={"total_events_pending": cint})
        if self.tables_to_sync:
            try:
                tables = json.loads(self.tables_to_sync)
                if not isinstance(tables, list):
                    frappe.throw(_("Tables to Sync must be a JSON list"))
            except json.JSONDecodeError:
                frappe.throw(_("Tables to Sync must be valid JSON"))

        if self.poll_interval_minutes and self.poll_interval_minutes < 1:
            frappe.throw(_("Poll interval must be at least 1 minute"))

        if self.ssh_port and (self.ssh_port < 1 or self.ssh_port > 65535):
            frappe.throw(_("SSH port must be between 1 and 65535"))

        if self.db_port and (self.db_port < 1 or self.db_port > 65535):
            frappe.throw(_("Database port must be between 1 and 65535"))

        self._validate_status_mapping()
        self._validate_role_mapping()
        self._validate_mapped_role_profiles()

    def _validate_mapped_role_profiles(self):
        """A Verenigingen Administrator edits this table; the sync hands the profile to
        the Account Creation Request it queues, and adds verenigingen_role to the user
        directly (#1618, #1633). Only what is new in this save is checked."""
        from verenigingen.services.member.account.role_profile_mapping_guard import (
            validate_editor_holds_roles,
            validate_mapped_profiles,
        )
        from verenigingen.services.member.account.role_profile_mapping_row_guard import (
            refuse_rows_of_other_parents,
        )

        refuse_rows_of_other_parents(self, "role_mapping")
        previous = frappe.get_all(
            "MijnRood Role Mapping",
            filters={"parenttype": self.doctype, "parent": self.name},
            fields=["mijnrood_role", "role_profile", "verenigingen_role"],
        )
        system_mapping = bool(self.flags.get("system_profile_mapping"))
        validate_mapped_profiles(
            {(row.mijnrood_role, row.role_profile) for row in self.role_mapping or []},
            {(row.mijnrood_role, row.role_profile) for row in previous},
            national_allowed=False,
            system_mapping=system_mapping,
        )
        if not system_mapping:
            validate_editor_holds_roles(
                {(row.mijnrood_role, row.verenigingen_role) for row in self.role_mapping or []},
                {(row.mijnrood_role, row.verenigingen_role) for row in previous},
            )

    def _validate_role_mapping(self):
        """Validate role mapping child table entries."""
        if not self.role_mapping:
            return

        seen_roles = set()
        for row in self.role_mapping:
            if row.mijnrood_role in seen_roles:
                frappe.throw(_("Duplicate MijnRood role '{0}' in row {1}").format(row.mijnrood_role, row.idx))
            seen_roles.add(row.mijnrood_role)

            if row.add_to_chapter_board and not row.chapter_role:
                frappe.throw(
                    _(
                        "Row {0} ({1}): 'Toevoegen aan Afdelingsbestuur' is checked but no Bestuursrol is set"
                    ).format(row.idx, row.mijnrood_role)
                )

            if row.verenigingen_role and not row.create_volunteer:
                frappe.throw(
                    _(
                        "Row {0} ({1}): Verenigingen Rol is set but 'Maak Vrijwilliger Aan' is not checked. "
                        "A user account (via Volunteer creation) is needed to assign a role."
                    ).format(row.idx, row.mijnrood_role)
                )

            if row.role_profile and not row.create_volunteer:
                # #3731: the sync only hands role_profile to the account created for the
                # Volunteer, so with the switch off the profile would silently do nothing.
                frappe.throw(
                    _(
                        "Row {0} ({1}): Rolprofiel is set but 'Maak Vrijwilliger Aan' is not checked. "
                        "A user account (via Volunteer creation) is needed to assign a role profile."
                    ).format(row.idx, row.mijnrood_role)
                )

            if row.verenigingen_role and not frappe.db.exists("Role", row.verenigingen_role):
                frappe.throw(
                    _("Row {0} ({1}): Verenigingen Rol '{2}' does not exist").format(
                        row.idx, row.mijnrood_role, row.verenigingen_role
                    )
                )

            if row.chapter_role and not frappe.db.exists("Chapter Role", row.chapter_role):
                frappe.throw(
                    _("Row {0} ({1}): Bestuursrol '{2}' does not exist").format(
                        row.idx, row.mijnrood_role, row.chapter_role
                    )
                )

            if row.add_to_team and not row.default_team:
                frappe.throw(
                    _("Row {0} ({1}): 'Toevoegen aan Team' is checked but no Team is set").format(
                        row.idx, row.mijnrood_role
                    )
                )

            if row.default_team and not frappe.db.exists("Team", row.default_team):
                frappe.throw(
                    _("Row {0} ({1}): Team '{2}' does not exist").format(
                        row.idx, row.mijnrood_role, row.default_team
                    )
                )

            if row.add_to_team and not row.create_volunteer:
                frappe.throw(
                    _(
                        "Row {0} ({1}): 'Toevoegen aan Team' requires 'Maak Vrijwilliger Aan' "
                        "to be checked (Volunteer record is needed for team membership)"
                    ).format(row.idx, row.mijnrood_role)
                )

            if row.add_to_chapter_board and not row.create_volunteer:
                frappe.throw(
                    _(
                        "Row {0} ({1}): 'Toevoegen aan Afdelingsbestuur' requires 'Maak Vrijwilliger Aan' "
                        "to be checked (Volunteer record is needed for a board seat)"
                    ).format(row.idx, row.mijnrood_role)
                )

            if row.mijnrood_role == "ROLE_ADMIN" and row.add_to_chapter_board:
                frappe.msgprint(
                    _(
                        "Row {0} (ROLE_ADMIN): 'Toevoegen aan Afdelingsbestuur' is enabled but global admins "
                        "are not tied to a specific chapter. This setting will have no effect for ROLE_ADMIN."
                    ),
                    indicator="orange",
                    alert=True,
                )

    def _validate_status_mapping(self):
        """Validate status mapping child table entries."""
        if not self.status_mapping:
            return

        seen_ids = set()
        for row in self.status_mapping:
            if row.mijnrood_status_id in seen_ids:
                frappe.throw(_("Duplicate Status ID {0} in row {1}").format(row.mijnrood_status_id, row.idx))
            seen_ids.add(row.mijnrood_status_id)

            if row.is_active and not row.verenigingen_membership_type:
                frappe.msgprint(
                    _(
                        "Row {0} (Status ID {1}, '{2}'): active status has no Verenigingen Lidmaatschapstype set. "
                        "The sync will fall back to pattern-matching."
                    ).format(row.idx, row.mijnrood_status_id, row.label),
                    indicator="yellow",
                    alert=True,
                )

            if not row.is_active and not row.termination_type:
                frappe.msgprint(
                    _("Row {0} (Status ID {1}): non-active status has no termination type set").format(
                        row.idx, row.mijnrood_status_id
                    ),
                    indicator="orange",
                    alert=True,
                )

    def on_update(self):
        """Clear cached mappings when settings change."""
        frappe.cache.delete_value("mijnrood_status_mapping")
        frappe.cache.delete_value("mijnrood_role_mapping")

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.ADMIN)
    def fetch_lidmaatschapstypes_from_mijnrood(self):
        """Fetch membership statuses from MijnRood's admin_membershipstatus table.

        Merges fetched data into the child table:
        - Existing rows (by mijnrood_status_id): updates label, membership_type_string,
          allows_login, and is_active (unless admin has set an explicit membership type).
          Preserves admin-configured verenigingen_membership_type and termination_type.
        - New rows: appended with is_active guessed from allowed_access.
        """
        from verenigingen.mijnrood_sync.client import MijnRoodDatabaseClient

        # Rate limit: max once per 60 seconds
        rate_key = "mijnrood_fetch_lidmaatschapstypes_ratelimit"
        if frappe.cache.get_value(rate_key):
            return {"success": False, "message": _("Please wait at least 60 seconds between fetches")}

        client = MijnRoodDatabaseClient(settings=self)
        try:
            with client:
                statuses = client.fetch_membership_statuses()
        except Exception as e:
            error_msg = str(e)[:500]
            frappe.log_error(frappe.get_traceback(), "MijnRood Fetch Lidmaatschapstypes Failed")
            return {"success": False, "message": _("Connection failed: {0}").format(error_msg)}

        if not statuses:
            return {"success": False, "message": _("No membership statuses found in MijnRood")}

        # Build lookup of existing rows by status ID
        existing = {}
        for row in self.status_mapping or []:
            existing[row.mijnrood_status_id] = row

        updated = 0
        created = 0
        skipped = 0
        seen_ids = set()
        for status in statuses:
            status_id = status.get("id")
            name = (status.get("name") or "").strip()

            # Skip rows with missing ID or name (required fields)
            if status_id is None or not name:
                skipped += 1
                continue

            # Skip duplicates from MijnRood data
            if status_id in seen_ids:
                skipped += 1
                continue
            seen_ids.add(status_id)

            allowed_access = bool(status.get("allowed_access"))

            if status_id in existing:
                row = existing[status_id]
                row.label = name
                row.membership_type_string = name
                row.allows_login = 1 if allowed_access else 0
                # Update is_active from MijnRood unless admin has configured
                # an explicit membership type (indicating deliberate override)
                if not row.verenigingen_membership_type:
                    row.is_active = 1 if allowed_access else 0
                # Preserve: verenigingen_membership_type, termination_type
                updated += 1
            else:
                self.append(
                    "status_mapping",
                    {
                        "mijnrood_status_id": status_id,
                        "label": name,
                        "membership_type_string": name,
                        "is_active": 1 if allowed_access else 0,
                        "allows_login": 1 if allowed_access else 0,
                        "termination_type": "" if allowed_access else "Administrative",
                    },
                )
                created += 1

        try:
            self.save()
        finally:
            # Always invalidate cache — even if save fails, in-memory rows
            # were modified and the cache must not serve stale data.
            frappe.cache.delete_value("mijnrood_status_mapping")

        frappe.cache.set_value(rate_key, "1", expires_in_sec=60)

        message = _("Fetched {0} statuses from MijnRood ({1} updated, {2} new)").format(
            len(statuses), updated, created
        )
        if skipped:
            message += _("; {0} skipped (missing ID/name or duplicate)").format(skipped)
        return {"success": True, "message": message}

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.ADMIN)
    def populate_default_status_mapping(self):
        """Load default status mapping values into the child table.

        Fallback for when MijnRood is not reachable.
        Only populates if the table is empty to avoid overwriting
        admin customizations. Decides on the stored table, not the form's.
        """
        reload_from_stored_row(self)
        if self.status_mapping:
            frappe.throw(_("Status mapping table is not empty. Clear it first to reload defaults."))

        from verenigingen.mijnrood_sync.field_mapping import (
            _DEFAULT_ACTIVE_STATUS_IDS,
            _DEFAULT_STATUS_ID_LABELS,
            _DEFAULT_STATUS_ID_MAP,
            _DEFAULT_STATUS_ID_TO_TERMINATION_TYPE,
        )

        for status_id, type_string in _DEFAULT_STATUS_ID_MAP.items():
            self.append(
                "status_mapping",
                {
                    "mijnrood_status_id": status_id,
                    "label": _DEFAULT_STATUS_ID_LABELS.get(status_id, type_string),
                    "membership_type_string": type_string,
                    "is_active": 1 if status_id in _DEFAULT_ACTIVE_STATUS_IDS else 0,
                    "termination_type": _DEFAULT_STATUS_ID_TO_TERMINATION_TYPE.get(status_id, ""),
                    "allows_login": 1 if status_id in _DEFAULT_ACTIVE_STATUS_IDS else 0,
                },
            )

        self.save()
        return {
            "success": True,
            "message": _("Loaded {0} default status mappings").format(len(self.status_mapping)),
        }

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.ADMIN)
    def populate_default_role_mapping(self):
        """Load default role mapping values into the child table.

        Pre-populates ROLE_ADMIN and ROLE_DIVISION_CONTACT with recommended
        defaults. ROLE_ADMIN is wired to the ``Landelijk Beheer`` team (created
        automatically if absent, with the Verenigingen Administrator role
        profile). The ``Secretariaat`` team is also ensured for staff
        assignments but is not bound to any MijnRood role by default — admins
        assign staff manually. Only populates if the stored table is empty.
        """
        reload_from_stored_row(self)
        if self.role_mapping:
            frappe.throw(_("Role mapping table is not empty. Clear it first to reload defaults."))

        teams = self._ensure_default_teams()

        defaults = [
            {
                "mijnrood_role": "ROLE_ADMIN",
                "label": "Landelijk Beheerder",
                "create_volunteer": 1,
                "add_to_chapter_board": 0,
                "add_to_team": 1,
                "default_team": teams["admin"],
            },
            {
                "mijnrood_role": "ROLE_DIVISION_CONTACT",
                "label": "Afdelingscontact",
                "create_volunteer": 0,
                "add_to_chapter_board": 0,
            },
        ]

        for row_data in defaults:
            self.append("role_mapping", row_data)

        self.save()
        frappe.cache.delete_value("mijnrood_role_mapping")
        return {
            "success": True,
            "message": _("Loaded {0} default role mappings").format(len(self.role_mapping)),
        }

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.ADMIN)
    def first_time_setup(self):
        """One-click initial configuration for a fresh MijnRood Sync install.

        Ensures the default teams exist (Landelijk Beheer + Secretariaat) and
        populates status + role mapping defaults for any tables that are still
        empty. Safe to re-run — sections that already hold data are skipped.
        """
        reload_from_stored_row(self)
        teams = self._ensure_default_teams()

        messages = []
        sections_populated = []

        if not self.status_mapping:
            result = self.populate_default_status_mapping()
            messages.append(result.get("message", ""))
            sections_populated.append("status_mapping")

        # Reload self after the status save above (populate_default_status_mapping
        # calls self.save() which rewrites the in-memory doc state).
        self.reload()

        if not self.role_mapping:
            result = self.populate_default_role_mapping()
            messages.append(result.get("message", ""))
            sections_populated.append("role_mapping")

        if not sections_populated:
            return {
                "success": True,
                "message": _("All defaults are already populated. Teams ensured: {0}.").format(
                    ", ".join(teams.values())
                ),
                "teams": teams,
            }

        return {
            "success": True,
            "message": "; ".join(filter(None, messages)),
            "teams": teams,
            "sections_populated": sections_populated,
        }

    def _ensure_default_teams(self) -> dict:
        """Ensure the default Landelijk Beheer (admin) and Secretariaat (staff)
        teams exist, each wired to the matching role profile.

        Idempotent — existing teams are left untouched (we never overwrite a
        production team's role profile or description, since admins may have
        customised them).

        Returns:
            dict mapping team purpose → team name, e.g.
            ``{"admin": "Landelijk Beheer", "staff": "Secretariaat"}``.
        """
        from verenigingen.utils.constants import Roles

        teams = {
            "admin": {
                "name": "Landelijk Beheer",
                "description": _("National administration team — auto-populated from MijnRood ROLE_ADMIN."),
                "role_profile": Roles.VERENIGINGEN_ADMIN,
            },
            "staff": {
                "name": "Secretariaat",
                "description": _(
                    "Staff team — manually managed; grants the Verenigingen Staff role profile."
                ),
                "role_profile": Roles.VERENIGINGEN_STAFF,
            },
        }

        for spec in teams.values():
            if frappe.db.exists("Team", spec["name"]):
                continue
            doc_data = {
                "doctype": "Team",
                "team_name": spec["name"],
                "description": spec["description"],
                "status": "Active",
                "is_association_wide": 1,
            }
            if frappe.db.exists("Role Profile", spec["role_profile"]):
                doc_data["default_role_profile"] = spec["role_profile"]
            else:
                frappe.logger().warning(
                    "Role Profile %s not found — creating team %s without default role profile",
                    spec["role_profile"],
                    spec["name"],
                )
            team = frappe.get_doc(doc_data)
            # The role profile comes from the fixed spec above, not user input (#1616).
            team.flags.system_profile_mapping = True
            team.insert()
            frappe.logger().info(
                "Created default team %s (role profile: %s)", team.name, spec["role_profile"]
            )

        return {purpose: spec["name"] for purpose, spec in teams.items()}

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.ADMIN)
    def auto_classify_folders(self):
        """Auto-classify document_type and chapter on folder mapping rows.

        Infers document_type from folder path keywords (matched against
        Board Document Categories) and chapter from folder name matching.
        Only fills rows where document_type is blank — preserves manual edits.
        Subfolders that match their parent's classification are left blank
        to use inheritance during import.
        """
        from verenigingen.mijnrood_sync.services.document_import_service import DocumentImportService

        service = DocumentImportService(settings=self)
        return service.auto_classify_folder_mappings()

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.ADMIN)
    def fetch_document_folders(self):
        """Fetch document folders from MijnRood and populate the mapping table.

        Connects to MijnRood DB, fetches root-level folders from
        admin_document_folder, and populates the document_folder_mapping
        child table. Admin then configures organization_type + entity +
        document_type for each folder.
        """
        from verenigingen.mijnrood_sync.services.document_import_service import DocumentImportService

        # Rate limit: max once per 60 seconds
        rate_key = "mijnrood_fetch_document_folders_ratelimit"
        if frappe.cache.get_value(rate_key):
            return {"success": False, "message": _("Please wait at least 60 seconds between fetches")}

        service = DocumentImportService(settings=self)
        result = service.fetch_and_populate_folders()

        if result.get("success"):
            frappe.cache.set_value(rate_key, "1", expires_in_sec=60)

        return result

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.ADMIN)
    def import_documents(self):
        """Enqueue a background job to import documents from MijnRood.

        Downloads files via SFTP and creates Organization Document records.
        Progress is published via frappe.realtime.
        """
        # Validate that mappings are configured
        configured = [
            row for row in (self.document_folder_mapping or []) if row.organization_type and row.document_type
        ]
        if not configured:
            return {
                "success": False,
                "message": _(
                    "No folder mappings configured. Fetch folders and set organization/document types first."
                ),
            }

        # Status first, committed, THEN enqueue: a worker that fails fast writes "Import failed: ..." and
        # a later "enqueued" write from this request would bury it. (enqueue_after_commit would not fix
        # a status write placed after it.)
        self.db_set("document_import_status", _("Import job enqueued"))
        frappe.db.commit()

        try:
            frappe.enqueue(
                "verenigingen.mijnrood_sync.services.document_import_service.import_all",
                queue="long",
                timeout=3600,
                job_name="mijnrood_document_import",
            )
        except Exception as e:
            # The status already says "enqueued"; without this it would say so forever.
            self.db_set("document_import_status", _("Import failed to enqueue: {0}").format(e)[:1000])
            frappe.db.commit()
            raise
        return {
            "success": True,
            "message": _("Document import job enqueued. Check progress in the Import Status field."),
        }


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_status_mapping_for_client():
    """Return status mapping for JS client rendering.

    Returns dict keyed by status_id with label, is_active, termination_type.
    Used by mijnrood_sync_event.js for implications panel and diff display.
    """
    from verenigingen.mijnrood_sync.field_mapping import get_status_labels, get_terminated_status_ids

    labels = get_status_labels()
    terminated = get_terminated_status_ids()

    result = {}
    for status_id, label in labels.items():
        result[str(status_id)] = {
            "label": label,
            "is_terminated": status_id in terminated,
        }
    return result
