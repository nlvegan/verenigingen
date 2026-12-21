"""#4508: this app's desk/web includes carry a per-content version token.

nginx serves ``/assets`` with ``Cache-Control: max-age=31536000`` and Frappe's
``bundled_asset()`` passes a plain ``/assets/...`` path through unchanged, so an
unversioned include stays in a browser's cache for a year after a deploy changes it.
Templates call helpers added later to ``operation-result-helpers.js`` (``escapeHtml``,
``localDateString``), and a stale copy throws ``... is not a function``.

These tests read the URLs Frappe actually emits: the served ``/login`` page (web
includes) and the desk context passed through ``include_script``/``include_style``,
exactly as ``desk.html`` renders it. Each URL must carry ``?v=`` + a prefix of the
SHA-256 of the file it points at, so a deploy that changes the file changes the URL.
"""

import hashlib
import re
import tempfile
from pathlib import Path
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils.jinja_globals import include_script, include_style
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

import verenigingen.hooks.assets as assets

HELPER = "/assets/verenigingen/js/utils/operation-result-helpers.js"
PUBLIC_DIR_4508 = Path(frappe.get_app_path("verenigingen", "public"))
_OWN_ASSET_URL_4508 = re.compile(r'(?:src|href)="(/assets/verenigingen/[^"]+)"')


def _content_digest_4508(asset_path):
    rel = asset_path.removeprefix("/assets/verenigingen/")
    return hashlib.sha256((PUBLIC_DIR_4508 / rel).read_bytes()).hexdigest()


class TestAssetIncludeVersioning4508(IntegrationTestCase):
    def setUp(self):
        super().setUp()
        self._user = frappe.session.user
        self._request = getattr(frappe.local, "request", None)
        # Hooks are cached site-wide in redis; read this code's hooks, not a cached copy.
        frappe.client_cache.delete_value("app_hooks")

    def tearDown(self):
        frappe.set_user(self._user)
        frappe.local.request = self._request
        frappe.client_cache.delete_value("app_hooks")
        super().tearDown()

    def assert_content_versioned_4508(self, url):
        path, sep, query = url.partition("?")
        self.assertEqual(sep, "?", f"{url} is emitted without a version token")
        match = re.fullmatch(r"v=([0-9a-f]{8,64})", query)
        self.assertIsNotNone(match, f"{url}: expected ?v=<hex digest>")
        self.assertTrue(
            _content_digest_4508(path).startswith(match.group(1)),
            f"{url}: the token is not derived from the file's current content",
        )

    def _served_login_urls_4508(self):
        from frappe.website.serve import get_response

        frappe.local.request = Request(EnvironBuilder(path="/login").get_environ())
        frappe.set_user("Guest")
        response = get_response("login")
        self.assertEqual(response.status_code, 200)
        return _OWN_ASSET_URL_4508.findall(response.get_data(as_text=True))

    def _desk_urls_4508(self):
        from frappe.www import desk

        frappe.local.request = Request(EnvironBuilder(path="/desk").get_environ())
        # The include list does not depend on the user; the runner's desk session is enough.
        context = frappe._dict()
        desk.get_context(context)
        tags = [include_script(p) for p in context.app_include_js]
        tags += [include_style(p) for p in context.app_include_css]
        return _OWN_ASSET_URL_4508.findall("".join(tags))

    def test_web_page_emits_the_helper_with_a_content_version(self):
        urls = self._served_login_urls_4508()
        helper_urls = [u for u in urls if u.startswith(HELPER)]
        self.assertEqual(len(helper_urls), 1, urls)
        for url in urls:  # the helper and every other web include of this app
            self.assert_content_versioned_4508(url)

    def test_desk_emits_the_helper_with_a_content_version(self):
        urls = self._desk_urls_4508()
        self.assertEqual(len([u for u in urls if u.startswith(HELPER)]), 1, urls)
        # 6 scripts + 2 stylesheets on develop; a vanished include is not "versioned".
        self.assertGreaterEqual(len(urls), 8, urls)
        for url in urls:
            self.assert_content_versioned_4508(url)

    def test_the_token_changes_when_the_file_content_changes(self):
        """A constant or path-derived token would not invalidate a deploy."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "js" / "probe_4508.js"
            target.parent.mkdir()
            # Mock justified: points the versioner at a scratch public dir so a real file can change.
            with patch.object(assets, "_PUBLIC_DIR", Path(tmp)):
                target.write_text("window.a = 1;\n")
                first = assets._versioned("/assets/verenigingen/js/probe_4508.js")
                target.write_text("window.a = 2;\n")
                second = assets._versioned("/assets/verenigingen/js/probe_4508.js")
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("/assets/verenigingen/js/probe_4508.js?v="))
        self.assertTrue(
            hashlib.sha256(b"window.a = 2;\n").hexdigest().startswith(second.partition("?v=")[2])
        )

    def test_a_missing_include_file_falls_back_to_the_bare_url(self):
        """One wrong include path must not make every hooks read raise (migrate included)."""
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "js").mkdir()
            # Mock justified: points the versioner at a scratch public dir with no such file.
            with patch.object(assets, "_PUBLIC_DIR", Path(tmp)):
                missing = assets._versioned("/assets/verenigingen/js/missing_4508.js")
                directory = assets._versioned("/assets/verenigingen/js")
        self.assertEqual(missing, "/assets/verenigingen/js/missing_4508.js")
        self.assertEqual(directory, "/assets/verenigingen/js")

    def test_every_include_entry_names_an_existing_versioned_file(self):
        """The fallback is silent at runtime, so CI is where a wrong include path must fail."""
        entries = (
            assets.app_include_css + assets.app_include_js + assets.web_include_js + assets.web_include_css
        )
        self.assertGreaterEqual(len(entries), 10, entries)
        for url in entries:
            path = url.partition("?")[0]
            rel = path.removeprefix("/assets/verenigingen/")
            self.assertNotEqual(rel, path, f"{url} is not an /assets/verenigingen/ include")
            self.assertTrue((PUBLIC_DIR_4508 / rel).is_file(), f"{url} names no file under public/")
            self.assert_content_versioned_4508(url)

    def test_email_css_stays_a_plain_file_path(self):
        """Control: Frappe's premailer reads email_css from disk and silently drops a path
        that does not exist, so a query string there would strip all email styling."""
        email_css = frappe.get_hooks("email_css", app_name="verenigingen")
        self.assertIn("/assets/verenigingen/css/email_brand.css", email_css)
        for path in email_css:
            self.assertNotIn("?", path)
