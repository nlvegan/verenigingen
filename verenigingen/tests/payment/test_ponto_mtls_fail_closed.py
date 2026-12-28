"""With "use mTLS" ticked and no usable client key, the Ponto client refuses to connect.

Maintainer ruling 2026-12-22: a client configured for client certificates must not quietly
continue without them. It used to: `SecureCertManager.setup_from_settings()` returned False and
the three callers (`PontoClient._setup_mtls`, `PontoTokenManager._setup_mtls`,
`PontoOAuth2Service._get_cert_files`) went on to the plain endpoint carrying the OAuth
credentials. Now each raises `PontoMTLSConfigurationError` BEFORE any request.

What counts as unusable (each is a case below): no certificate, no key (never set, cleared, or
stored under an encryption key this site no longer has), a certificate or key that does not
parse, a key that belongs to another certificate, an encrypted key with no or a wrong passphrase.

Control in every class: with mTLS NOT ticked the same settings behave exactly as before (plain
endpoint, no `cert`).

Only sentinel strings and throwaway keys generated at run time are used. The transport is
stubbed at the lowest seam (`requests.adapters.HTTPAdapter.send`), so a connection attempt by
ANY route (Session or `requests.post`) is counted. Nothing here contacts Ponto.

Usage:
    bench --site test_site_3 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_ponto_mtls_fail_closed
"""

import json
import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import frappe
import requests
from frappe.utils import now_datetime

from verenigingen.tests.payment.test_ponto_mtls_key_storage import (
    DT,
    _PontoKeyTestBase,
    require_password_key_fields,
)
from verenigingen.tests.payment.test_ponto_secure_cert_manager import _generate_cert_and_key
from verenigingen.tests.sepa.test_ponto_status_poll import _PollBase
from verenigingen.tests.support.sepa_test_company import get_eur_bank_account, get_eur_test_company
from verenigingen.verenigingen_payments.ponto.core.ponto_client import PontoClient
from verenigingen.verenigingen_payments.ponto.exceptions import PontoMTLSConfigurationError
from verenigingen.verenigingen_payments.ponto.services.oauth2_service import PontoOAuth2Service
from verenigingen.verenigingen_payments.ponto.utils.secure_cert_manager import SecureCertManager
from verenigingen.verenigingen_payments.ponto.utils.token_manager import PontoTokenManager

PASSPHRASE = "pass-" + uuid.uuid4().hex


def _edge_response(payload=None, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload if payload is not None else {"data": []}).encode()
    response.headers["Content-Type"] = "application/json"
    return response


@contextmanager
def transport_edge(payload=None):
    """Stub the one place every `requests` route ends; yields the mock so calls can be counted."""
    with patch.object(
        requests.adapters.HTTPAdapter, "send", return_value=_edge_response(payload)
    ) as send, patch("time.sleep"):
        yield send


class _Recorder:
    """Stands in for `frappe.logger()`: keeps every message from every level."""

    def __init__(self):
        self.messages = []

    def __call__(self, *args, **kwargs):
        return self

    def __getattr__(self, name):
        if name in ("debug", "info", "warning", "error", "critical", "exception"):
            return lambda msg="", *a, **k: self.messages.append(str(msg))
        raise AttributeError(name)


def _key_fragments(pem):
    """Pieces of a PEM that must never appear in an error: every body line of 20+ characters."""
    return [line for line in pem.splitlines() if len(line) >= 20 and "-----" not in line]


class _MtlsOnBase(_PontoKeyTestBase):
    """Settings with mTLS ticked and every credential the callers read, plus a transport spy."""

    def _save_mtls(self, **fields):
        values = dict(
            use_ibanity_mtls=1,
            ibanity_client_id="ibanity-client-id",
            ibanity_client_secret="ibanity-client-secret",
            ibanity_certificate=self.cert_pem,
            ibanity_private_key=self.key_pem,
            ibanity_key_passphrase="",
        )
        values.update(fields)
        return self._save_settings(**values)

    def _corrupt_stored_key(self):
        """A stored key that cannot be decrypted (the site's encryption key changed): junk ciphertext."""
        frappe.db.sql(
            "UPDATE `__Auth` SET password=%s WHERE doctype=%s AND name=%s AND fieldname=%s",
            ("not-a-valid-ciphertext", DT, DT, "ibanity_private_key"),
        )
        frappe.clear_document_cache(DT, DT)
        self.assertIsNone(
            frappe.get_single(DT).get_password("ibanity_private_key", raise_exception=False),
            "precondition: the corrupted key must read back as None",
        )


# (label, settings overrides, expected reason, strings that must never appear in any output)
def _unusable_cases(test):
    other_cert, other_key = _generate_cert_and_key()
    enc_cert, enc_key = _generate_cert_and_key(PASSPHRASE.encode())
    junk = f"SENTINEL-junk-{uuid.uuid4().hex}"
    junk_key = f"-----BEGIN RSA PRIVATE KEY-----\n{junk}{junk}\n-----END RSA PRIVATE KEY-----"
    junk_cert = f"-----BEGIN CERTIFICATE-----\n{junk}{junk}\n-----END CERTIFICATE-----"
    wrong = f"wrong-{uuid.uuid4().hex}"
    return [
        ("cleared key", dict(ibanity_private_key=""), "private_key_missing", []),
        ("missing certificate", dict(ibanity_certificate=""), "certificate_missing", _key_fragments(test.key_pem)),
        ("certificate that does not parse", dict(ibanity_certificate=junk_cert), "certificate_unreadable", [junk]),
        ("key that does not parse", dict(ibanity_private_key=junk_key), "private_key_unreadable", [junk]),
        (
            "key of another certificate",
            dict(ibanity_private_key=other_key),
            "key_certificate_mismatch",
            _key_fragments(other_key) + _key_fragments(test.key_pem),
        ),
        (
            "encrypted key without a passphrase",
            dict(ibanity_certificate=enc_cert, ibanity_private_key=enc_key),
            "passphrase_missing",
            _key_fragments(enc_key),
        ),
        (
            "encrypted key with a wrong passphrase",
            dict(ibanity_certificate=enc_cert, ibanity_private_key=enc_key, ibanity_key_passphrase=wrong),
            "passphrase_wrong",
            _key_fragments(enc_key) + [wrong, PASSPHRASE],
        ),
    ]


class TestUnusableKeyRefusesEveryCaller(_MtlsOnBase):
    """Each unusable state x each caller: refuses, with no request, and says nothing secret."""

    def _callers(self):
        def client_with_stub_token_manager():
            return PontoClient(token_manager=MagicMock())

        def client_with_its_own_token_manager():
            return PontoClient()

        def oauth_cert_files():
            return PontoOAuth2Service()._get_cert_files()

        return {
            "PontoClient._setup_mtls": client_with_stub_token_manager,
            "PontoClient() via its token manager": client_with_its_own_token_manager,
            "PontoTokenManager._setup_mtls": PontoTokenManager,
            "PontoOAuth2Service._get_cert_files": oauth_cert_files,
        }

    def _assert_refusal_is_clean(self, error, reason, secrets, label, started, recorder):
        self.assertEqual(error.reason, reason, label)
        self.assertEqual(error.details.get("setting"), "use_ibanity_mtls")
        error_log = " ".join(
            f"{r.method} {r.error}"
            for r in frappe.get_all(
                "Error Log", filters={"creation": [">=", started]}, fields=["method", "error"]
            )
        )
        outputs = {
            "str(error)": str(error),
            "details": json.dumps(error.details, default=str),
            "message_log": json.dumps(frappe.local.message_log, default=str),
            "Error Log": error_log,
            "logger": " ".join(recorder.messages),
        }
        for secret in secrets:
            for where, text in outputs.items():
                self.assertNotIn(secret, text, f"{label}: key material in {where}")

    def test_every_unusable_state_refuses_in_every_caller_before_any_request(self):
        refused = 0
        for label, overrides, reason, secrets in _unusable_cases(self):
            self._save_mtls(**overrides)
            for caller_name, build in self._callers().items():
                with self.subTest(f"{label} / {caller_name}"):
                    started, recorder = now_datetime(), _Recorder()
                    frappe.local.message_log = []
                    with transport_edge() as edge, patch.object(frappe, "logger", recorder):
                        with self.assertRaises(PontoMTLSConfigurationError) as raised:
                            build()
                    self.assertEqual(edge.call_count, 0, "a request was made despite the refusal")
                    self._assert_refusal_is_clean(
                        raised.exception, reason, secrets, f"{label} / {caller_name}", started, recorder
                    )
                    refused += 1
        self.assertEqual(refused, 7 * 4, "the matrix did not run every case against every caller")

    def test_a_stored_key_that_cannot_be_decrypted_refuses(self):
        """The encryption key changed: get_password(raise_exception=False) returns None."""
        self._save_mtls()
        self._corrupt_stored_key()
        for caller_name, build in self._callers().items():
            with self.subTest(caller_name), transport_edge() as edge:
                with self.assertRaises(PontoMTLSConfigurationError) as raised:
                    build()
                self.assertEqual(raised.exception.reason, "private_key_missing")
                self.assertEqual(edge.call_count, 0)

    def test_oauth_exchange_and_refresh_refuse_and_keep_the_authorization_session(self):
        self._save_mtls(ibanity_private_key="")
        cache = frappe.cache()
        cache.set_value(PontoOAuth2Service.CODE_VERIFIER_CACHE_KEY, "verifier-for-test")
        for label, call in (
            ("exchange", lambda s: s.exchange_authorization_code("code")),
            ("refresh", lambda s: s._refresh_access_token("refresh-token")),
        ):
            with self.subTest(label), transport_edge() as edge:
                with self.assertRaises(PontoMTLSConfigurationError):
                    call(PontoOAuth2Service())
                self.assertEqual(edge.call_count, 0)
        self.assertTrue(
            cache.get_value(PontoOAuth2Service.CODE_VERIFIER_CACHE_KEY),
            "a refusal must not burn the one-time PKCE session",
        )
        cache.delete_value(PontoOAuth2Service.CODE_VERIFIER_CACHE_KEY)

    def test_refusal_is_not_swallowed_by_the_token_managers_broad_handler(self):
        """Even if reading the setting later misbehaves, the refusal raised first still escapes."""
        self._save_mtls(ibanity_private_key="")
        with patch.object(PontoClient, "_get_headers", side_effect=RuntimeError("must not be reached")):
            with self.assertRaises(PontoMTLSConfigurationError):
                PontoClient(token_manager=MagicMock())

    def test_the_settings_form_warning_says_connections_are_refused(self):
        self._save_mtls(ibanity_private_key="")
        frappe.local.message_log = []
        self._save_mtls(ibanity_private_key="")
        text = " ".join(str(m) for m in frappe.local.message_log)
        self.assertIn("mTLS key missing", text)
        self.assertIn("REFUSED", text)
        self.assertNotIn("WITHOUT client certificates", text)

    def test_saving_in_that_state_still_works(self):
        """The warning stays a warning: revoke_tokens (an operator's recovery step) saves this doctype."""
        self._save_mtls(ibanity_private_key="")
        PontoOAuth2Service().revoke_tokens()  # saves Ponto Settings with ignore_permissions
        self.assertTrue(frappe.get_single(DT).use_ibanity_mtls)


class TestUnreadableFlagIsNotOff(_MtlsOnBase):
    """A failed read of the mTLS flag must not switch mTLS off (review R9).

    The first read of `Ponto Settings` made by `_setup_mtls` fails once. Both constructors used to
    swallow that and carry on as "mTLS off": the token manager then sent the client-credentials POST,
    Authorization header and all, to the plain token URL with no certificate, even with a usable key.
    Now the failure propagates as itself, before any request.
    """

    FAILURES = (RuntimeError("transient db error"), frappe.QueryDeadlockError("deadlock"), frappe.QueryTimeoutError())

    def _fail_nth_setup(self, nth, error):
        """A `frappe.get_single` that raises `error` on the `nth` call made from a `_setup_mtls`."""
        import inspect

        real, seen = frappe.get_single, {"n": 0}

        def flaky(doctype, *args, **kwargs):
            if doctype == DT and inspect.stack()[1].function == "_setup_mtls":
                seen["n"] += 1
                if seen["n"] == nth:
                    raise error
            return real(doctype, *args, **kwargs)

        return patch.object(frappe, "get_single", flaky), seen

    def _states(self):
        return (("usable key", {}), ("unusable key", dict(ibanity_private_key="")))

    def test_token_manager_flag_read_failure_propagates_and_sends_nothing(self):
        for label, overrides in self._states():
            self._save_mtls(**overrides)
            for error in self.FAILURES:
                with self.subTest(f"{label} / {type(error).__name__}"):
                    flaky, seen = self._fail_nth_setup(1, error)
                    with flaky, transport_edge() as edge, self.assertRaises(type(error)):
                        PontoTokenManager()
                    self.assertEqual(seen["n"], 1, "the injected failure did not fire where intended")
                    self.assertEqual(edge.call_count, 0, "a request left after a failed flag read")

    def test_client_flag_read_failure_propagates_and_sends_nothing(self):
        """Fail the client's own read (the 2nd `_setup_mtls` read when it builds its token manager)."""
        for label, overrides in self._states():
            self._save_mtls(**overrides)
            for error in self.FAILURES:
                # with an unusable key the client's own token manager refuses first, so the client's read is
                # only reachable with a usable one
                if not overrides:
                    with self.subTest(f"{label} / {type(error).__name__} / own token manager"):
                        flaky, seen = self._fail_nth_setup(2, error)
                        with flaky, transport_edge() as edge, self.assertRaises(type(error)):
                            PontoClient()
                        self.assertEqual(seen["n"], 2, "the injected failure did not fire where intended")
                        self.assertEqual(edge.call_count, 0)
                with self.subTest(f"{label} / {type(error).__name__} / injected token manager"):
                    flaky, seen = self._fail_nth_setup(1, error)
                    with flaky, transport_edge() as edge, self.assertRaises(type(error)):
                        PontoClient(token_manager=MagicMock())
                    self.assertEqual(seen["n"], 1)
                    self.assertEqual(edge.call_count, 0)

    def test_control_without_a_failure_a_usable_key_still_connects_with_certificates(self):
        self._save_mtls()
        flaky, seen = self._fail_nth_setup(99, RuntimeError("never"))  # counts reads, fails none
        with flaky, transport_edge() as edge:
            client = PontoClient(token_manager=MagicMock(get_valid_token=MagicMock(return_value="t")))
            try:
                client.get("/accounts")
            finally:
                client.__del__()
        self.assertGreaterEqual(seen["n"], 1, "control: the flaky seam never saw a read")
        self.assertEqual(edge.call_count, 1)
        self.assertTrue(edge.call_args.kwargs.get("cert"))

    def test_webhook_flag_read_failure_rejects_instead_of_choosing_the_plain_transport(self):
        from verenigingen.verenigingen_payments.ponto.exceptions import PontoWebhookError
        from verenigingen.verenigingen_payments.ponto.utils.webhook_security import PontoWebhookVerifier

        self._save_mtls()
        real = frappe.get_single

        def flaky(doctype, *args, **kwargs):
            if doctype == DT:
                raise RuntimeError("transient db error")
            return real(doctype, *args, **kwargs)

        import jwt

        token = jwt.encode({"a": 1}, "k", algorithm="HS256", headers={"kid": "kid-1"})
        plain_client = MagicMock(name="plain PyJWKClient")
        with patch.object(frappe, "get_single", flaky), transport_edge() as edge, patch.object(
            PontoWebhookVerifier, "_get_jwks_client", return_value=plain_client
        ):
            with self.assertRaises(PontoWebhookError):
                PontoWebhookVerifier("application-id-for-test")._fetch_signing_key(token)
        # PyJWKClient fetches with urllib, which the transport stub does not see: assert the branch itself
        plain_client.get_signing_key_from_jwt.assert_not_called()
        self.assertEqual(edge.call_count, 0)


class TestClientAndTokenManagerDecideTogether(_MtlsOnBase):
    """The client and its token manager must never act on different mTLS decisions (review R9d, A).

    Each reads the flag itself. If the setting changes between the two reads, or a token manager is
    injected that was built under another setting, one would use client certificates and the other
    not: the OAuth POST would go to the plain token URL without a certificate while the client itself
    used mTLS. Now such a pair is refused before any request.
    """

    def _read_flag_as_off_on(self, nth):
        """A `frappe.get_single` whose `nth` read from a `_setup_mtls` returns a settings object with the flag off."""
        import inspect
        import types

        real, seen = frappe.get_single, {"n": 0}

        def stale_off(doctype, *args, **kwargs):
            if doctype == DT and inspect.stack()[1].function == "_setup_mtls":
                seen["n"] += 1
                if seen["n"] == nth:
                    return types.SimpleNamespace(use_ibanity_mtls=0)
            return real(doctype, *args, **kwargs)

        return patch.object(frappe, "get_single", stale_off), seen

    TOKEN_BODY = {"access_token": "throwaway-token", "expires_in": 3600, "data": []}

    def _forget_token(self):
        frappe.cache().delete_value("ponto_access_token")
        frappe.cache().delete_value("ponto_token_expiry")

    def test_token_manager_sees_off_and_client_sees_on_is_refused(self):
        self._save_mtls()
        self._forget_token()
        stale, seen = self._read_flag_as_off_on(1)  # read 1 is the token manager's
        with stale, transport_edge(self.TOKEN_BODY) as edge, self.assertRaises(PontoMTLSConfigurationError) as ctx:
            PontoClient().get("/accounts")
        self.assertEqual(seen["n"], 2, "both reads must have happened for the pair to disagree")
        self.assertEqual(ctx.exception.reason, "token_manager_mismatch")
        self.assertEqual(edge.call_count, 0, "a request left although the two decisions differed")

    def test_token_manager_sees_on_and_client_sees_off_is_refused(self):
        self._save_mtls()
        self._forget_token()
        stale, seen = self._read_flag_as_off_on(2)  # read 2 is the client's own
        with stale, transport_edge(self.TOKEN_BODY) as edge, self.assertRaises(PontoMTLSConfigurationError):
            PontoClient().get("/accounts")
        self.assertEqual(seen["n"], 2)
        self.assertEqual(edge.call_count, 0)

    def test_an_injected_token_manager_built_under_the_other_setting_is_refused(self):
        for label, built_on, now_on in (("built off, now on", 0, 1), ("built on, now off", 1, 0)):
            with self.subTest(label):
                self._save_mtls(use_ibanity_mtls=built_on)
                self._forget_token()
                token_manager = PontoTokenManager()
                self.assertEqual(token_manager._use_mtls, bool(built_on), "precondition: how it was built")
                self._save_mtls(use_ibanity_mtls=now_on)
                with transport_edge(self.TOKEN_BODY) as edge, self.assertRaises(PontoMTLSConfigurationError):
                    PontoClient(token_manager=token_manager).get("/accounts")
                self.assertEqual(edge.call_count, 0)

    def test_control_a_consistent_pair_is_built_in_both_modes(self):
        for label, flag in (("mTLS on", 1), ("mTLS off", 0)):
            with self.subTest(label):
                self._save_mtls(use_ibanity_mtls=flag)
                self._forget_token()
                with transport_edge(self.TOKEN_BODY) as edge:
                    client = PontoClient()
                    try:
                        self.assertEqual(client._use_mtls, bool(flag))
                        self.assertEqual(client._token_manager._use_mtls, bool(flag))
                        if not flag:
                            # mTLS on needs a stored authorization (not part of this fixture); off needs none
                            client.get("/accounts")
                            self.assertGreaterEqual(edge.call_count, 2, "token POST and the API call")
                            self.assertFalse(any(call.kwargs.get("cert") for call in edge.call_args_list))
                    finally:
                        client.__del__()

class TestUsableKeyAndPlainPathAreUnchanged(_MtlsOnBase):
    """Controls: the refusal is not over-broad."""

    def test_mtls_off_with_no_key_uses_the_plain_endpoint_without_certificates(self):
        self._save_mtls(use_ibanity_mtls=0, ibanity_private_key="", ibanity_certificate="")
        token_manager = MagicMock()
        token_manager.get_valid_token.return_value = "stub-token"
        client = PontoClient(token_manager=token_manager)
        try:
            self.assertFalse(client._use_mtls)
            with transport_edge() as edge:
                client.get("/accounts")
            self.assertEqual(edge.call_count, 1)
            request = edge.call_args.args[0]
            # plain endpoint, compared on the parsed host (not a substring or prefix of the URL)
            self.assertEqual(urlparse(request.url).hostname, "api.myponto.com", request.url)
            self.assertFalse(edge.call_args.kwargs.get("cert"))
        finally:
            client.__del__()

    def test_mtls_off_token_manager_and_oauth_service_are_plain(self):
        self._save_mtls(use_ibanity_mtls=0, ibanity_private_key="")
        manager = PontoTokenManager()
        self.assertFalse(manager._use_mtls)
        self.assertIsNone(PontoOAuth2Service()._get_cert_files())

    def test_a_usable_key_still_connects_with_the_certificates(self):
        self._save_mtls()
        client = PontoClient(token_manager=MagicMock(get_valid_token=MagicMock(return_value="stub-token")))
        try:
            with transport_edge() as edge:
                client.get("/accounts")
            self.assertEqual(edge.call_count, 1)
            # the mTLS endpoint, compared on the parsed host
            self.assertEqual(urlparse(edge.call_args.args[0].url).hostname, "api.ibanity.com")
            cert = edge.call_args.kwargs["cert"]
            self.assertEqual(len(cert), 2)
        finally:
            client.__del__()

    def test_an_encrypted_key_with_the_right_passphrase_is_usable(self):
        enc_cert, enc_key = _generate_cert_and_key(PASSPHRASE.encode())
        self._save_mtls(
            ibanity_certificate=enc_cert, ibanity_private_key=enc_key, ibanity_key_passphrase=PASSPHRASE
        )
        manager = SecureCertManager()
        try:
            self.assertTrue(manager.setup_from_settings())
            self.assertIsNone(manager.failure_reason)
        finally:
            manager._cleanup()

    def test_a_passphrase_set_for_an_unencrypted_key_is_tolerated(self):
        """As before this change: the passphrase is ignored when the key is not encrypted."""
        self._save_mtls(ibanity_key_passphrase="unneeded-passphrase")
        manager = SecureCertManager()
        try:
            self.assertTrue(manager.setup_from_settings())
        finally:
            manager._cleanup()


class TestEntryPointsRefuseVisibly(_PollBase):
    """What each way into the client shows after the change, with the real client and a stubbed edge."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        require_password_key_fields()
        # Built here, never borrowed from the site: a runner with no Bank Account stops the import job
        # at "No Bank Account linked" before it reaches the refusal. On a bare runner the helper
        # commits while building, so it runs before the snapshot and before any per-test setUp.
        cls.mapped_bank_account = get_eur_bank_account(get_eur_test_company())
        from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackup

        # Committing flavour: the poll, the settings saves and the Payment Link submit commit inside
        # this window (stated, #2160), so a rolled-back restore would leave the site changed.
        cls._snapshot = CommittingSingletonBackup(DT)
        cls._snapshot.backup()
        cls.addClassCleanup(cls._snapshot.restore)  # not tearDownClass: the harness-logger census counts those
        cls.cert_pem, cls.key_pem = _generate_cert_and_key()

    def _break_the_key(self):
        settings = frappe.get_single(DT)
        settings.use_ibanity_mtls = 1
        settings.ibanity_certificate = self.cert_pem
        settings.ibanity_private_key = ""
        settings.flags.ignore_validate = True
        settings.flags.ignore_links = True
        settings.flags.ignore_mandatory = True
        settings.save()
        frappe.clear_document_cache(DT, DT)

    def _error_rows(self, started):
        return frappe.get_all(
            "Error Log", filters={"creation": [">=", started]}, fields=["method", "error"]
        )

    def test_scheduled_status_poll_fails_visibly_and_stops_after_three(self):
        self.expectErrorLog(
            "Ponto status poll failed", "Ponto status poll stopped early", "Ponto status refresh failed"
        )
        self._break_the_key()
        rows = [self._make_poll_request("Pending") for _ in range(6)]
        started = now_datetime()
        with transport_edge() as edge:
            frappe.get_attr(
                "verenigingen.verenigingen_payments.ponto.services.status_poll_service."
                "poll_open_ponto_payment_statuses"
            )()
        self.assertEqual(edge.call_count, 0, "the poll connected without a usable key")
        errors = self._error_rows(started)
        failed = [e for e in errors if (e.method or "").startswith("Ponto status poll failed")]
        self.assertEqual(
            len(failed), 3, f"the poll must stop at the outage limit, not work through {len(rows)} rows"
        )
        self.assertTrue(all("use_ibanity_mtls" in (e.error or "") or "mTLS" in (e.error or "") for e in failed))
        self.assertTrue(any("stopped early" in (e.method or "") for e in errors), "no 'stopped early' row")
        self.assertTrue(all(self._poll_row_status(r) == "Pending" for r in rows), "a row changed status")

    def test_payment_start_by_someone_who_cannot_edit_settings_shows_a_generic_message(self):
        """A paying user (not allowed to edit Ponto Settings): no setting names, no key detail.

        Probe shortcut, stated: the Guest donation page cannot be driven here (the elevated
        insert is refused for Guest in this harness), so the caller is a logged-in staff user who
        may start the payment but may NOT write Ponto Settings; the message depends on exactly that.
        """
        import types

        from verenigingen.verenigingen_payments.utils import payment_gateways as pg

        self._break_the_key()
        payer = self.create_test_user_with_roles(roles=["Verenigingen Staff", "Accounts Manager"])
        donor = self.create_test_donor(donor_name="Ponto mtls donor")
        donation = self.create_test_donation(
            amount=12.0, mode_of_payment="Bank Transfer", donor=donor.name, paid=0
        )
        self.expectErrorLog("Ponto payment link creation failed", "Ponto Gateway Error", "mtls")
        settings = types.SimpleNamespace(company_account_holder="Org", company_iban="NL39RABO0300065264")
        started = now_datetime()
        original_user = frappe.session.user
        self.addCleanup(frappe.set_user, original_user)
        frappe.set_user(payer.name)
        frappe.local.message_log = []
        self.assertFalse(frappe.has_permission(DT, "write"), "precondition: the payer can edit Ponto Settings")
        with patch.object(pg, "get_payments_settings", return_value=settings), transport_edge() as edge:
            result = pg.PontoGateway().process_payment(donation, {})
        # frappe.throw writes to message_log before raising; the response carries it to the browser
        shown = json.dumps(frappe.local.message_log, default=str) + " " + result["message"]
        frappe.set_user(original_user)
        for name in frappe.get_all("Ponto Payment Link", filters={"reference_name": donation.name}, pluck="name"):
            self.track_doc("Ponto Payment Link", name)
        self.assertEqual(edge.call_count, 0)
        self.assertEqual(result["status"], "error")
        self.assertIn("temporarily unavailable", shown)
        for detail in ("mTLS", "certificate", "private key", "use_ibanity_mtls", "Ibanity"):
            self.assertNotIn(detail, shown)
        logged = " ".join(f"{e.method} {e.error}" for e in self._error_rows(started))
        self.assertIn("use_ibanity_mtls", logged, "the detail must be in the Error Log for staff")

    def test_staff_who_can_edit_ponto_settings_see_what_is_wrong(self):
        """The desk user who can fix the setting gets the specific reason, not the generic text."""
        self._break_the_key()
        link = frappe.new_doc("Ponto Payment Link")
        link.update(
            dict(
                payment_type="One-Time",
                amount=10.0,
                currency="EUR",
                description="mtls staff probe",
                creditor_name="Vereniging",
                creditor_iban="NL91ABNA0417164300",
            )
        )
        link.insert()
        self.expectErrorLog("Ponto payment link creation failed", "mtls")
        with transport_edge() as edge, self.assertRaises(frappe.ValidationError) as raised:
            link.submit()
        self.assertEqual(edge.call_count, 0)
        self.assertIn("mTLS", str(raised.exception))
        self.assertIn("private key", str(raised.exception))

    def _request_creation_message(self, roles):
        """Run Payment Request creation as a user with `roles`; (user can write settings, message log text)."""
        self._break_the_key()
        user = self.create_test_user_with_roles(roles=roles)
        request = self._make_poll_request("Pending", ponto_id=False)
        self.expectErrorLog("Ponto payment creation failed")
        original_user = frappe.session.user
        self.addCleanup(frappe.set_user, original_user)
        frappe.set_user(user.name)
        frappe.local.message_log = []
        can_write = bool(frappe.has_permission(DT, "write"))
        with transport_edge() as edge, self.assertRaises(frappe.ValidationError) as raised:
            request.create_ponto_payment()
        frappe.set_user(original_user)
        self.assertEqual(edge.call_count, 0)
        return can_write, json.dumps(frappe.local.message_log, default=str) + " " + str(raised.exception)

    def test_payment_request_creation_shows_a_generic_message_without_write_on_settings(self):
        can_write, shown = self._request_creation_message(["Verenigingen Staff", "Accounts Manager"])
        self.assertFalse(can_write, "precondition: this user can edit Ponto Settings")
        self.assertIn("temporarily unavailable", shown)
        for detail in ("mTLS", "certificate", "private key", "use_ibanity_mtls"):
            self.assertNotIn(detail, shown)

    def test_payment_request_creation_shows_the_detail_with_write_on_settings(self):
        can_write, shown = self._request_creation_message(["Verenigingen Administrator"])
        self.assertTrue(can_write, "precondition: this user cannot edit Ponto Settings")
        self.assertIn("mTLS", shown)
        self.assertNotIn("temporarily unavailable", shown)

    def _usable_key_with_failing_flag_read(self, error):
        """mTLS ticked with a usable key; the first flag read made by a `_setup_mtls` raises `error`."""
        import inspect

        settings = frappe.get_single(DT)
        settings.use_ibanity_mtls = 1
        settings.ibanity_certificate = self.cert_pem
        settings.ibanity_private_key = self.key_pem
        settings.flags.ignore_validate = True
        settings.flags.ignore_links = True
        settings.flags.ignore_mandatory = True
        settings.save()
        frappe.clear_document_cache(DT, DT)
        real, seen = frappe.get_single, {"n": 0}

        def flaky(doctype, *args, **kwargs):
            if doctype == DT and inspect.stack()[1].function == "_setup_mtls":
                seen["n"] += 1
                if seen["n"] == 1:
                    raise error
            return real(doctype, *args, **kwargs)

        return patch.object(frappe, "get_single", flaky), seen

    def _member_facing_payment_start(self, roles, error, detail):
        """`PontoGateway.process_payment` as a user with `roles` while the flag read fails with `error`.

        Returns (can write Ponto Settings, text the browser would show, Error Log text).
        """
        import types

        from verenigingen.verenigingen_payments.utils import payment_gateways as pg

        failing, seen = self._usable_key_with_failing_flag_read(error)
        payer = self.create_test_user_with_roles(roles=roles)
        donor = self.create_test_donor(donor_name="Ponto flag read donor")
        donation = self.create_test_donation(
            amount=12.0, mode_of_payment="Bank Transfer", donor=donor.name, paid=0
        )
        self.expectErrorLog("Ponto payment link creation failed", "Ponto Gateway Error", detail)
        payments_settings = types.SimpleNamespace(company_account_holder="Org", company_iban="NL39RABO0300065264")
        started = now_datetime()
        original_user = frappe.session.user
        self.addCleanup(frappe.set_user, original_user)
        frappe.set_user(payer.name)
        frappe.local.message_log = []
        can_write = bool(frappe.has_permission(DT, "write"))
        with patch.object(pg, "get_payments_settings", return_value=payments_settings), failing, transport_edge() as edge:
            result = pg.PontoGateway().process_payment(donation, {})
        shown = json.dumps(frappe.local.message_log, default=str) + " " + result["message"]
        frappe.set_user(original_user)
        for name in frappe.get_all("Ponto Payment Link", filters={"reference_name": donation.name}, pluck="name"):
            self.track_doc("Ponto Payment Link", name)
        self.assertEqual(seen["n"], 1, "the injected failure did not fire where intended")
        self.assertEqual(edge.call_count, 0)
        self.assertEqual(result["status"], "error")
        logged = " ".join(f"{e.method} {e.error}" for e in self._error_rows(started))
        return can_write, shown, logged

    def test_payment_start_flag_read_failure_shows_a_member_no_database_text(self):
        """A flag read that fails with a database error must not put its text in front of a payer.

        Probe shortcut, stated: the payer is a logged-in staff user who may start the payment but
        may not write Ponto Settings (the Guest page cannot be driven here, as above).
        """
        for error in (RuntimeError("transient db error"), frappe.QueryDeadlockError("deadlock detail")):
            with self.subTest(type(error).__name__):
                can_write, shown, logged = self._member_facing_payment_start(
                    ["Verenigingen Staff", "Accounts Manager"], error, str(error)
                )
                self.assertFalse(can_write, "precondition: this user can edit Ponto Settings")
                self.assertIn("temporarily unavailable", shown)
                self.assertNotIn(str(error), shown, "database error text reached the payer")
                self.assertIn(str(error), logged, "the detail must still be in the Error Log for staff")

    def test_payment_start_flag_read_failure_keeps_the_detail_for_whoever_can_edit_settings(self):
        error = RuntimeError("transient db error")
        can_write, shown, _logged = self._member_facing_payment_start(
            ["Verenigingen Administrator"], error, str(error)
        )
        self.assertTrue(can_write, "precondition: this user cannot edit Ponto Settings")
        self.assertIn(str(error), shown)
        self.assertNotIn("temporarily unavailable", shown)

    def test_payment_request_creation_hides_any_failure_text_from_a_user_without_write(self):
        """Same rule on the Payment Request path, for a failure that is not an mTLS refusal at all."""
        failing, seen = self._usable_key_with_failing_flag_read(RuntimeError("transient db error"))
        user = self.create_test_user_with_roles(roles=["Verenigingen Staff", "Accounts Manager"])
        request = self._make_poll_request("Pending", ponto_id=False)
        self.expectErrorLog("Ponto payment creation failed")
        original_user = frappe.session.user
        self.addCleanup(frappe.set_user, original_user)
        frappe.set_user(user.name)
        frappe.local.message_log = []
        self.assertFalse(frappe.has_permission(DT, "write"), "precondition: this user can edit Ponto Settings")
        with failing, transport_edge() as edge, self.assertRaises(frappe.ValidationError) as raised:
            request.create_ponto_payment()
        shown = json.dumps(frappe.local.message_log, default=str) + " " + str(raised.exception)
        frappe.set_user(original_user)
        self.assertEqual(seen["n"], 1)
        self.assertEqual(edge.call_count, 0)
        self.assertIn("temporarily unavailable", shown)
        self.assertNotIn("transient db error", shown)

    def test_test_connection_button_reports_the_refusal_without_connecting(self):
        self._break_the_key()
        settings = frappe.get_single(DT)
        settings.sandbox_mode = 1
        with transport_edge() as edge:
            result = settings.test_connection()
        self.assertEqual(edge.call_count, 0)
        self.assertFalse(result["success"])
        self.assertIn("mTLS", result["message"])
        self.assertNotIn(self.key_pem.splitlines()[1], result["message"])

    def test_authorization_status_endpoint_says_what_is_wrong_instead_of_not_authorized(self):
        from frappe.utils.password import set_encrypted_password

        from verenigingen.verenigingen_payments.ponto.api import oauth2_callback

        self._break_the_key()
        for key in (PontoOAuth2Service.ACCESS_TOKEN_CACHE_KEY, PontoOAuth2Service.TOKEN_EXPIRY_CACHE_KEY):
            frappe.cache().delete_value(key)
        # No access token anywhere and a refresh token stored: the refresh is what needs certificates.
        set_encrypted_password(DT, DT, "refresh-token-for-test", "ibanity_refresh_token")
        with transport_edge() as edge:
            result = oauth2_callback.check_authorization_status()
        self.assertEqual(edge.call_count, 0)
        self.assertFalse(result["success"])
        self.assertFalse(result["is_authorized"])
        self.assertIn("mTLS", result["error"])

    def test_debug_page_probe_reports_the_refusal(self):
        from verenigingen.templates.pages import ponto_api_debug

        self._break_the_key()
        with transport_edge() as edge:
            result = ponto_api_debug.test_mtls_connection()
        self.assertEqual(edge.call_count, 0)
        self.assertFalse(result["success"])

    def test_webhook_transaction_import_job_fails_visibly(self):
        """import_new_transactions turns any failure into an Error Log row plus a failure dict."""
        from verenigingen.verenigingen_payments.ponto.api import webhook_handlers
        from verenigingen.verenigingen_payments.ponto.services.configuration_service import (
            PontoConfigurationService,
        )

        self.expectErrorLog("Ponto transaction import failed")
        self._break_the_key()
        settings = frappe.get_single(DT)
        settings.set("bank_account_mappings", [])
        settings.append(
            "bank_account_mappings",
            {"ponto_account_id": "acct-mtls", "enabled": 1, "bank_account": self.mapped_bank_account},
        )
        settings.flags.ignore_validate = True
        settings.flags.ignore_links = True
        settings.save()
        PontoConfigurationService.clear_cache()
        started = now_datetime()
        with patch.object(webhook_handlers, "_get_webhook_user", return_value="Administrator"):
            with transport_edge() as edge:
                result = webhook_handlers.import_transactions_job("acct-mtls")
        self.assertEqual(edge.call_count, 0)
        self.assertFalse(result["success"])
        self.assertIn("mTLS", " ".join(result["errors"]), "the job result must say why")
        titles = [e.method for e in self._error_rows(started)]
        self.assertIn("Ponto transaction import failed: acct-mtls", titles)

    def test_plain_path_poll_still_polls_when_mtls_is_off(self):
        """Control for the poll test: the same rows are polled over the plain endpoint when mTLS is off."""
        self._configure_ponto(True, mtls=False)
        settings = frappe.get_single(DT)
        settings.ibanity_private_key = ""
        settings.flags.ignore_validate = True
        settings.save()
        [self._make_poll_request("Pending") for _ in range(2)]
        with patch(
            "verenigingen.verenigingen_payments.ponto.core.ponto_client.PontoTokenManager"
        ) as token_manager, transport_edge({"data": {"attributes": {"status": "pending"}}}) as edge:
            token_manager.return_value.get_valid_token.return_value = "token"
            frappe.get_attr(
                "verenigingen.verenigingen_payments.ponto.services.status_poll_service."
                "poll_open_ponto_payment_statuses"
            )()
        self.assertGreaterEqual(edge.call_count, 2, "the plain path must still reach the transport")
