# verenigingen/hooks/assets.py
"""Asset include configuration for CSS and JavaScript.

These assets are loaded globally across the application:
- app_include_css/js: Loaded in the Frappe Desk (backend UI)
- web_include_js: Loaded on website/portal pages
- email_css: Inlined into emails by Frappe's premailer

Desk and web includes carry ``?v=<content hash>`` (#4508). nginx caches /assets for a
year and Frappe adds no version to a plain /assets path (only *.bundle.* files get a
hashed name), so without it a browser keeps an old copy after a deploy. The hash is
computed once, when this module is imported, and lives for the process: a
``frappe.clear_cache()`` alone does NOT change it. A new token takes effect after a
process restart (bench restart / deploy); a clear-cache after that restart guarantees the
redis ``app_hooks`` copy is refreshed too.
"""

import hashlib
from pathlib import Path

_PUBLIC_DIR = Path(__file__).resolve().parent.parent / "public"


def _versioned(asset_url):
    """Append a content-hash query string to an /assets/verenigingen/ URL.

    A missing file keeps the bare URL: raising here would break every hooks read
    (frappe re-raises only ImportError), migrate included. A test keeps that loud in CI.
    """
    file_path = _PUBLIC_DIR / asset_url.removeprefix("/assets/verenigingen/")
    if not file_path.is_file():
        return asset_url
    return f"{asset_url}?v={hashlib.sha256(file_path.read_bytes()).hexdigest()[:12]}"


# CSS files loaded in Frappe Desk
app_include_css = [
    "/assets/verenigingen/css/verenigingen_custom.css",
    "/assets/verenigingen/css/iban-validation.css",
    # Note: brand_colors.css loaded per-template to avoid 404 errors
]

# JavaScript files loaded in Frappe Desk
app_include_js = [
    # OperationResult helpers - must load first for API response handling
    "/assets/verenigingen/js/utils/operation-result-helpers.js",
    "/assets/verenigingen/js/utils/saved-form-guard.js",
    "/assets/verenigingen/js/member_portal_redirect.js",
    "/assets/verenigingen/js/utils/iban-validator.js",
    "/assets/verenigingen/js/utils/iban-masking.js",
    "/assets/verenigingen/js/utils/password_autofill_suppression.js",
    "/assets/verenigingen/js/member_age_chart.js",
]

# JavaScript files loaded on web pages (www/ and templates/pages/)
web_include_js = [
    "/assets/verenigingen/js/utils/operation-result-helpers.js",
]

# CSS files loaded on web pages (www/ and templates/pages/).
# NOTE: injected on EVERY website page — portal_base.css is bleed-safe by
# construction (portal-unique class selectors only). See the file header.
web_include_css = [
    "/assets/verenigingen/css/portal_base.css",
]

# Version every desk/web include (#4508). NOT email_css: premailer reads it from disk
# and silently drops a path that does not exist, which a query string would make it.
app_include_css = [_versioned(url) for url in app_include_css]
app_include_js = [_versioned(url) for url in app_include_js]
web_include_js = [_versioned(url) for url in web_include_js]
web_include_css = [_versioned(url) for url in web_include_css]

# Email CSS - Frappe's premailer inlines these at send time
# Uses literal hex values (not CSS variables) for email client compatibility
# Path must be in /assets/ for premailer to find it
email_css = ["/assets/verenigingen/css/email_brand.css"]
