"""Ponto client key material lives in protected (Password) storage.

The two private keys used for the client-certificate connection to Ponto
(`ibanity_private_key`, `signature_private_key`) must not come back from any document
read, for any role that can open Ponto Settings, while every reader that needs the key
(certificate manager, Ponto client, OAuth service) still gets it through the protected
read. The migration patch moves an existing stored value without ever logging it.

Note: `tests/sepa/test_ponto_client.py` (the mTLS cases near lines 730-780) and
`tests/sepa/test_ponto_betaalverzoek_client_unit.py` assign the key as an IN-MEMORY attribute of a
settings document; they never go through stored data, so they are NOT guards for the reader path.
The reader guards are in this module.

Only sentinel strings and a throwaway self-signed certificate/key generated at run time
are used. The transport is stubbed; nothing here contacts Ponto.

Usage:
    bench --site test_site_3 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_ponto_mtls_key_storage
"""

import contextlib
import io
import json
import os
import stat
import uuid
from unittest.mock import MagicMock

import frappe
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from frappe.tests.utils import FrappeTestCase
from frappe.utils.password import get_decrypted_password, set_encrypted_password

from verenigingen.tests.fixtures.singleton_backup import SingletonSnapshot
from verenigingen.tests.payment.test_ponto_secure_cert_manager import _generate_cert_and_key
from verenigingen.verenigingen_payments.ponto.core.ponto_client import PontoClient
from verenigingen.verenigingen_payments.ponto.exceptions import PontoMTLSConfigurationError
from verenigingen.verenigingen_payments.ponto.utils.secure_cert_manager import SecureCertManager

DT = "Ponto Settings"
KEY_FIELDS = ("ibanity_private_key", "signature_private_key")
READER_ROLES = ("System Manager", "Verenigingen Administrator", "Verenigingen Webhook User")
PATCH_PATH = "verenigingen.patches.v2_2.move_ponto_mtls_keys_to_password_fields"


@contextlib.contextmanager
def acting_as_user(user):
    previous = frappe.session.user
    frappe.set_user(user)
    try:
        yield
    finally:
        frappe.set_user(previous)


def _probe_user_email(role):
    return f"ponto-key-probe-{role.lower().replace(' ', '-')}@example.com"


def _store_raw_single_value(fieldname, value):
    """Write the pre-migration storage: a plain value in tabSingles, nothing in __Auth."""
    frappe.db.sql("DELETE FROM `tabSingles` WHERE doctype=%s AND field=%s", (DT, fieldname))
    frappe.db.sql(
        "INSERT INTO `tabSingles` (doctype, field, value) VALUES (%s, %s, %s)", (DT, fieldname, value)
    )
    frappe.db.delete("__Auth", {"doctype": DT, "name": DT, "fieldname": fieldname})
    frappe.clear_document_cache(DT, DT)


def _raw_single_value(fieldname):
    rows = frappe.db.sql("SELECT value FROM `tabSingles` WHERE doctype=%s AND field=%s", (DT, fieldname))
    return rows[0][0] if rows else None


def _auth_ciphertext(fieldname):
    rows = frappe.db.sql(
        "SELECT password FROM `__Auth` WHERE doctype=%s AND name=%s AND fieldname=%s", (DT, DT, fieldname)
    )
    return rows[0][0] if rows else None


def _version_text():
    return " ".join(frappe.db.sql_list("SELECT data FROM `tabVersion`") or [""])


def _self_signed_cert_for_key_f9(key_pem):
    """A throwaway self-signed certificate for an existing PEM key (the helper only makes 2048-bit pairs)."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import NameOID

    key = serialization.load_pem_private_key(key_pem.encode(), password=None)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ponto-test.local")])
    now = datetime.datetime.utcnow()
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def require_password_key_fields():
    """Fail with a clear message on a site whose Ponto Settings schema predates the Password key fields.

    These tests only mean something with the key fields stored as Password (in `__Auth`). A site still
    on the plain `Code` schema fails them for a reason that looks like a product bug; load the branch
    schema instead: `bench --site <site> reload-doctype "Ponto Settings"`; from a git worktree put the
    worktree first on the path, or the command loads develop's schema again:
    `PYTHONPATH=<worktree> bench --site <site> reload-doctype "Ponto Settings"`.
    """
    fieldtype = frappe.get_meta(DT).get_field("ibanity_private_key").fieldtype
    if fieldtype != "Password":
        raise AssertionError(
            f"Ponto Settings.ibanity_private_key is a {fieldtype} field on this site, not Password: the site "
            'has not loaded this branch\'s schema. Run `bench --site <site> reload-doctype "Ponto Settings"`; '
            "from a git worktree put the worktree first: `PYTHONPATH=<worktree> bench --site <site> "
            'reload-doctype "Ponto Settings"`, or develop\'s schema is loaded again.'
        )


class _PontoKeyTestBase(FrappeTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        require_password_key_fields()
        cls._snapshot = SingletonSnapshot(DT)
        cls._snapshot.backup()
        # A class cleanup, not tearDownClass: it runs after the class however a test ended and
        # even when a later line of setUpClass raises. restore() logs a failed restore at ERROR,
        # which the `>= ERROR` mirror carries to stderr from either phase; the below-ERROR lines
        # it can emit (a partial or no-op restore) are lost on both routes.
        cls.addClassCleanup(cls._snapshot.restore)
        cls.cert_pem, cls.key_pem = _generate_cert_and_key()

    def _save_settings(self, record_version=False, **fields):
        settings = frappe.get_single(DT)
        settings.sandbox_mode = 1
        settings.sandbox_client_id = "test_sandbox_client"
        settings.sandbox_client_secret = "test_sandbox_secret"
        for key, value in fields.items():
            setattr(settings, key, value)
        # save() forces ignore_version while tests run; the change log is what is under test
        settings.save(ignore_version=False if record_version else None)
        return settings


class TestKeysAreNotReturnedByReads(_PontoKeyTestBase):
    """A sentinel stored in each key field must not come back on any read route."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._probe_users = {}
        for role in READER_ROLES:
            email = _probe_user_email(role)
            if frappe.db.exists("User", email):
                frappe.delete_doc("User", email, force=True, ignore_permissions=True)
            user = frappe.get_doc(
                {
                    "doctype": "User",
                    "email": email,
                    "first_name": "Ponto key probe",
                    "send_welcome_email": 0,
                    "roles": [{"role": role}],
                }
            ).insert(ignore_permissions=True)
            cls._probe_users[role] = user.name

    @classmethod
    def tearDownClass(cls):
        frappe.set_user("Administrator")
        for email in cls._probe_users.values():
            frappe.delete_doc("User", email, force=True, ignore_permissions=True)
        super().tearDownClass()

    def setUp(self):
        self.sentinels = {f: f"SENTINEL-{f}-{uuid.uuid4().hex}" for f in KEY_FIELDS}
        self.control = f"SENTINEL-control-{uuid.uuid4().hex}"
        self._save_settings(ibanity_client_secret=self.control, use_ibanity_mtls=1, **self.sentinels)

    def tearDown(self):
        frappe.set_user("Administrator")

    def _assert_clean(self, payload, route, role):
        text = json.dumps(payload, default=str)
        for fieldname, sentinel in self.sentinels.items():
            self.assertNotIn(sentinel, text, f"{fieldname} came back through {route} for {role}")

    def _routes(self):
        from frappe.desk.form.load import getdoc

        def via_get_doc():
            return frappe.get_doc(DT).as_dict()

        def via_client_get():
            return frappe.client.get(DT)

        def via_db_get_value():
            return frappe.db.get_value(DT, None, list(KEY_FIELDS), as_dict=True)

        def via_singles_dict():
            return frappe.db.get_singles_dict(DT)

        def via_cached_doc():
            return frappe.get_cached_doc(DT).as_dict()

        def via_getdoc():
            frappe.response.docs = []
            getdoc(DT, DT)
            return list(frappe.response.docs)

        return {
            "frappe.get_doc": via_get_doc,
            "frappe.client.get": via_client_get,
            "frappe.db.get_value": via_db_get_value,
            "frappe.db.get_singles_dict": via_singles_dict,
            "frappe.get_cached_doc": via_cached_doc,
            "desk getdoc": via_getdoc,
        }

    def test_no_read_route_returns_a_key_for_any_reader_role(self):
        for role, email in self._probe_users.items():
            with acting_as_user(email):
                for route, call in self._routes().items():
                    payload = call()
                    self.assertTrue(payload, f"{route} returned nothing for {role}; the probe is blind")
                    self._assert_clean(payload, route, role)

    def test_control_the_probe_can_see_a_value_when_it_is_returned(self):
        """Control: a field that IS returned must show up through the same routes."""
        payload = frappe.client.get(DT)
        self.assertEqual(payload.get("sandbox_client_id"), "test_sandbox_client")
        # and the fixed fields are stored, just not readable: the protected read finds them
        settings = frappe.get_single(DT)
        for fieldname, sentinel in self.sentinels.items():
            self.assertEqual(settings.get_password(fieldname), sentinel)
        self.assertEqual(settings.get_password("ibanity_client_secret"), self.control)

    def test_blank_key_removes_stored_key(self):
        """Clearing a key through the form clears the protected value too (no stale key)."""
        self._save_settings(ibanity_private_key="")
        settings = frappe.get_single(DT)
        self.assertFalse(settings.get_password("ibanity_private_key", raise_exception=False))


    def test_key_set_through_the_new_path_leaves_no_plaintext_in_the_change_log(self):
        """Ponto Settings tracks changes: a key (and its replacement) must not land in Version."""
        visible = f"visible-{uuid.uuid4().hex}"
        self._save_settings(record_version=True, sandbox_client_id=visible)
        self._save_settings(
            record_version=True,
            ibanity_private_key=self.sentinels["ibanity_private_key"] + "-rotated",
            signature_private_key=self.sentinels["signature_private_key"] + "-rotated",
        )
        text = _version_text()
        self.assertIn(visible, text, "control: the change log must record an ordinary changed field")
        self.assertIn("ibanity_private_key", text, "control: the change log must see that the key field changed")
        for sentinel in self.sentinels.values():
            self.assertNotIn(sentinel, text)

    def test_cleared_key_with_mtls_on_warns_and_the_client_refuses_to_connect(self):
        """Maintainer ruling 2026-12-22: a cleared key with mTLS on no longer runs without mTLS.

        This test used to assert the opposite ("warns and runs without mTLS"): the client went on
        to the plain endpoint with the OAuth credentials. The ruling replaced that behaviour, so the
        assertion changed; the refusal itself is covered in test_ponto_mtls_fail_closed.
        """
        self._save_settings(use_ibanity_mtls=1, ibanity_certificate=self.cert_pem)
        frappe.local.message_log = []
        self._save_settings(ibanity_private_key="")
        messages = " ".join(str(m) for m in frappe.local.message_log)
        self.assertIn("mTLS key missing", messages)
        self.assertFalse(SecureCertManager().setup_from_settings())
        with self.assertRaises(PontoMTLSConfigurationError):
            PontoClient(token_manager=MagicMock())

    def test_no_warning_when_the_key_is_set_or_mtls_is_off(self):
        self._save_settings(use_ibanity_mtls=1, ibanity_certificate=self.cert_pem)  # key from setUp
        frappe.local.message_log = []
        self._save_settings(use_ibanity_mtls=1, ibanity_certificate=self.cert_pem)
        self.assertNotIn("mTLS key missing", " ".join(str(m) for m in frappe.local.message_log))
        self._save_settings(use_ibanity_mtls=0, ibanity_private_key="")
        self.assertNotIn("mTLS key missing", " ".join(str(m) for m in frappe.local.message_log))


class TestReadersUseTheProtectedStore(_PontoKeyTestBase):
    """Every consumer of the key still builds a working mTLS client from protected storage."""

    def setUp(self):
        self._save_settings(
            use_ibanity_mtls=1,
            ibanity_certificate=self.cert_pem,
            ibanity_private_key=self.key_pem,
        )
        self._managers = []

    def tearDown(self):
        for manager in self._managers:
            manager._cleanup()

    def _manager(self):
        manager = SecureCertManager()
        self._managers.append(manager)
        return manager

    def test_certificate_manager_writes_the_stored_key_to_a_private_temp_file(self):
        manager = self._manager()
        self.assertTrue(manager.setup_from_settings())
        cert_path, key_path = manager.get_cert_files()
        with open(key_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), self.key_pem)
        with open(cert_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), self.cert_pem)
        self.assertEqual(stat.S_IMODE(os.stat(key_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(cert_path).st_mode), 0o600)
        manager._cleanup()
        self.assertFalse(os.path.exists(key_path))
        self.assertFalse(os.path.exists(cert_path))

    def test_4096_bit_and_crlf_keys_reach_the_key_file_unchanged(self):
        big_key = (
            rsa.generate_private_key(public_exponent=65537, key_size=4096)
            .private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
            .decode("utf-8")
        )
        big_cert = _self_signed_cert_for_key_f9(big_key)
        for label, key, cert in (
            ("4096-bit", big_key, big_cert),
            ("CRLF", self.key_pem.replace("\n", "\r\n"), self.cert_pem),
        ):
            with self.subTest(label):
                # the certificate must belong to the key: a mismatched pair is refused (2026-12-22)
                self._save_settings(ibanity_private_key=key, ibanity_certificate=cert)
                manager = self._manager()
                self.assertTrue(manager.setup_from_settings())
                with open(manager.get_cert_files()[1], "rb") as f:
                    written = f.read()
                self.assertEqual(written, key.encode("utf-8"))
                serialization.load_pem_private_key(written, password=None)  # still a loadable key
                manager._cleanup()

    def test_certificate_manager_refuses_when_the_key_is_missing(self):
        self._save_settings(ibanity_private_key="")
        self.assertFalse(self._manager().setup_from_settings())

    def test_encrypted_key_is_decrypted_with_the_stored_passphrase(self):
        enc_cert, enc_key = _generate_cert_and_key(b"pass-for-test")
        self._save_settings(
            ibanity_certificate=enc_cert, ibanity_private_key=enc_key, ibanity_key_passphrase="pass-for-test"
        )
        manager = self._manager()
        self.assertTrue(manager.setup_from_settings())
        _cert_path, key_path = manager.get_cert_files()
        with open(key_path, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
        original = serialization.load_pem_private_key(enc_key.encode(), password=b"pass-for-test")
        self.assertEqual(key.private_numbers(), original.private_numbers())

    def test_ponto_client_hands_the_stored_key_to_the_transport(self):
        token_manager = MagicMock()
        token_manager.get_valid_token.return_value = "stub-token"
        client = PontoClient(token_manager=token_manager)
        try:
            self.assertTrue(client._use_mtls, "mTLS was not activated from the protected key")
            response = MagicMock(ok=True)
            response.json.return_value = {"data": []}
            client._session = MagicMock()
            client._session.get.return_value = response
            client.get("/accounts")
            self.assertEqual(client._session.get.call_count, 1, "the transport stub was not hit")
            cert_arg = client._session.get.call_args.kwargs["cert"]
            with open(cert_arg[1], encoding="utf-8") as f:
                self.assertEqual(f.read(), self.key_pem)
        finally:
            client.__del__()

    def test_oauth_service_gets_cert_files_from_the_protected_key(self):
        from verenigingen.verenigingen_payments.ponto.services.oauth2_service import PontoOAuth2Service

        service = PontoOAuth2Service()
        try:
            cert_files = service._get_cert_files()
            self.assertIsNotNone(cert_files, "OAuth service could not load the stored key")
            with open(cert_files[1], encoding="utf-8") as f:
                self.assertEqual(f.read(), self.key_pem)
        finally:
            service.__del__()

    def test_debug_page_reports_the_key_as_configured_without_returning_it(self):
        from unittest.mock import patch

        import requests

        from verenigingen.templates.pages import ponto_api_debug
        from verenigingen.verenigingen_payments.ponto.utils.token_manager import PontoTokenManager

        response = MagicMock(ok=True)
        response.json.return_value = {"data": {}}
        # Both stubs sit at the network edge: no token request and no API call leave the host.
        with patch.object(PontoTokenManager, "get_valid_token", return_value="stub-token"), patch.object(
            requests.Session, "get", return_value=response
        ) as transport:
            result = ponto_api_debug.test_mtls_connection()
        self.assertTrue(transport.called, "the transport stub was not hit")
        self.assertTrue(result["private_key_configured"])
        self.assertTrue(result["client_mtls_active"], "debug probe could not build the mTLS client")
        self.assertNotIn(self.key_pem, json.dumps(result, default=str))


class TestMigrationPatch(_PontoKeyTestBase):
    """Existing stored values move to protected storage once, without being logged."""

    def setUp(self):
        self.sentinels = {f: f"SENTINEL-patch-{f}-{uuid.uuid4().hex}" for f in KEY_FIELDS}
        for fieldname, value in self.sentinels.items():
            _store_raw_single_value(fieldname, value)

    def tearDown(self):
        for attr in ("v_first", "v_rotated", "v_mixed", "v_other"):
            if getattr(self, attr, None):
                frappe.db.sql("DELETE FROM `tabVersion` WHERE name = %s", getattr(self, attr))

    def _run_patch(self):
        import importlib

        module = importlib.import_module(PATCH_PATH)
        out, err = io.StringIO(), io.StringIO()
        errors_before = frappe.db.count("Error Log")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            module.execute()
        frappe.clear_document_cache(DT, DT)
        for sentinel in self.sentinels.values():
            self.assertNotIn(sentinel, out.getvalue() + err.getvalue(), "patch printed a key")
        self.assertEqual(frappe.db.count("Error Log"), errors_before)

    def test_value_moves_to_protected_storage_and_old_storage_is_emptied(self):
        self._run_patch()
        settings = frappe.get_doc(DT)
        for fieldname, sentinel in self.sentinels.items():
            self.assertEqual(settings.get_password(fieldname), sentinel)
            self.assertEqual(get_decrypted_password(DT, DT, fieldname), sentinel)
            raw = _raw_single_value(fieldname)
            self.assertNotIn(sentinel, raw or "")
            self.assertTrue(raw and set(raw) == {"*"}, "old storage must hold the dummy mask, not be blank")

    def test_old_storage_keeps_the_mask_so_a_later_save_does_not_wipe_the_key(self):
        self._run_patch()
        settings = frappe.get_single(DT)
        settings.sandbox_mode = 1
        settings.sandbox_client_id = "test_sandbox_client"
        settings.sandbox_client_secret = "test_sandbox_secret"
        settings.save()
        for fieldname, sentinel in self.sentinels.items():
            self.assertEqual(frappe.get_single(DT).get_password(fieldname), sentinel)

    def test_second_run_is_a_no_op(self):
        self._run_patch()
        cipher = {f: _auth_ciphertext(f) for f in KEY_FIELDS}
        raw = {f: _raw_single_value(f) for f in KEY_FIELDS}
        self._run_patch()
        self.assertEqual({f: _auth_ciphertext(f) for f in KEY_FIELDS}, cipher)
        self.assertEqual({f: _raw_single_value(f) for f in KEY_FIELDS}, raw)

    def test_a_raw_value_wins_over_a_stale_protected_row(self):
        """Until the patch ran, a document read served the raw value, so that is what mTLS used."""
        fieldname = KEY_FIELDS[0]
        set_encrypted_password(DT, DT, "SENTINEL-stale-protected", fieldname)
        self._run_patch()
        self.assertEqual(get_decrypted_password(DT, DT, fieldname), self.sentinels[fieldname])

    def test_a_masked_old_value_leaves_the_protected_value_alone(self):
        fieldname = KEY_FIELDS[0]
        _store_raw_single_value(fieldname, "*****")
        set_encrypted_password(DT, DT, "SENTINEL-already-migrated", fieldname)
        self._run_patch()
        self.assertEqual(get_decrypted_password(DT, DT, fieldname), "SENTINEL-already-migrated")

    def test_whitespace_only_old_value_is_not_migrated_as_a_key(self):
        for fieldname in KEY_FIELDS:
            _store_raw_single_value(fieldname, " \n\t ")
        self._run_patch()
        for fieldname in KEY_FIELDS:
            self.assertIsNone(_auth_ciphertext(fieldname))

    def test_empty_old_storage_creates_nothing(self):
        for fieldname in KEY_FIELDS:
            _store_raw_single_value(fieldname, "")
        self._run_patch()
        for fieldname in KEY_FIELDS:
            self.assertIsNone(_auth_ciphertext(fieldname))

    def test_a_mask_without_a_protected_value_is_not_stored_as_a_key(self):
        """A masked old value with no __Auth row (key cleared elsewhere) must not become a key."""
        for fieldname in KEY_FIELDS:
            _store_raw_single_value(fieldname, "*****")
        self._run_patch()
        for fieldname in KEY_FIELDS:
            self.assertIsNone(_auth_ciphertext(fieldname))

    def _seed_version(self, ref_doctype, changed, **extra):
        data = {"added": [], "changed": changed, "data_import": None, "removed": [], "row_changed": []}
        data.update(extra)
        doc = frappe.get_doc(
            {"doctype": "Version", "ref_doctype": ref_doctype, "docname": ref_doctype, "data": json.dumps(data)}
        ).insert()
        return doc.name

    def _version_data(self, name):
        rows = frappe.db.sql("SELECT data FROM `tabVersion` WHERE name = %s", name)
        return json.loads(rows[0][0]) if rows else None

    def _seed_old_schema_history(self):
        new_key, old_key, other = (self.sentinels["ibanity_private_key"], "SENTINEL-old-key", "unrelated")
        sig = self.sentinels["signature_private_key"]
        self.v_first = self._seed_version(DT, [["ibanity_private_key", None, new_key]])
        self.v_rotated = self._seed_version(DT, [["ibanity_private_key", old_key, new_key]])
        self.v_mixed = self._seed_version(
            DT,
            [["sandbox_client_id", None, other], ["signature_private_key", None, sig], ["name", "a", "b"]],
            row_changed=[["bank_account_mappings", 0, "row1", [["ibanity_private_key", old_key, new_key]]]],
        )
        # control: another doctype whose version data happens to name the same field
        self.v_other = self._seed_version("User", [["ibanity_private_key", old_key, new_key]])

    def test_version_history_loses_the_keys_and_keeps_everything_else(self):
        self._seed_old_schema_history()
        self._run_patch()
        ponto_rows = " ".join(frappe.db.sql_list("SELECT data FROM `tabVersion` WHERE ref_doctype = %s", DT))
        for sentinel in (*self.sentinels.values(), "SENTINEL-old-key"):
            self.assertNotIn(sentinel, ponto_rows)
        self.assertIsNone(self._version_data(self.v_first), "a row with only a key entry is deleted")
        self.assertIsNone(self._version_data(self.v_rotated))
        mixed = self._version_data(self.v_mixed)
        self.assertEqual(mixed["changed"], [["sandbox_client_id", None, "unrelated"], ["name", "a", "b"]])
        self.assertEqual(mixed["row_changed"], [])
        self.assertNotIn("ibanity_private_key", json.dumps(mixed))
        self.assertNotIn("signature_private_key", json.dumps(mixed))
        control = self._version_data(self.v_other)
        self.assertEqual(control["changed"], [["ibanity_private_key", "SENTINEL-old-key", self.sentinels["ibanity_private_key"]]])

    def test_version_scrub_second_run_is_a_no_op(self):
        self._seed_old_schema_history()
        self._run_patch()
        names = (self.v_first, self.v_rotated, self.v_mixed, self.v_other)
        before = {n: frappe.db.sql("SELECT data, modified FROM `tabVersion` WHERE name = %s", n) for n in names}
        self._run_patch()
        after = {n: frappe.db.sql("SELECT data, modified FROM `tabVersion` WHERE name = %s", n) for n in names}
        self.assertEqual(before, after)

    def test_patch_is_registered(self):
        from frappe.modules import patch_handler

        from verenigingen.setup import patch_fragments

        patch_fragments.install()
        self.assertIn(PATCH_PATH, patch_handler.get_patches_from_app("verenigingen"))
