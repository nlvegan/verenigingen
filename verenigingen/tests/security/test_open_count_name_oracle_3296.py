"""#3296 item 1: the main-doc `name` of `get_open_count` must not be an existence oracle.

Core loads the document with `get_lazy_doc(check_permission=True)`: a forbidden-but-existing
name raised PermissionError (403, "Not allowed for ...") and an unknown one DoesNotExistError
(404, "... not found"). Same class as `core_client_permission_oracle` (#1411).

Real flow: a logged-in session over a werkzeug Client in a SUBPROCESS (frappe.app resets
frappe.local per request, so it cannot run inside this test's own process), as a real
Verenigingen Staff user whose User Permission restricts SEPA Mandate to one mandate. Fixtures
are committed for that reason (see `_create_committed_login_password`). The response is compared on
every channel except the dev-mode-only `exc` / `_debug_messages` traceback keys (the probe
site may run developer_mode=1).
"""

import json
import os
import subprocess
import sys
import textwrap

import frappe
from frappe.utils import get_bench_path

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

DEV_ONLY_KEYS = ("exc", "_debug_messages")


class TestOpenCountNameOracle3296(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.allowed = self._create_oc3296_mandate()
        self.forbidden = self._create_oc3296_mandate()
        self.unknown = f"NO-SUCH-MANDATE-{frappe.generate_hash(length=10)}"
        self.staff = f"oc3296-{frappe.generate_hash(length=8)}@example.com"
        self.create_test_user_with_roles(email=self.staff, roles=["Verenigingen Staff"])
        up = frappe.get_doc(
            {
                "doctype": "User Permission",
                "user": self.staff,
                "allow": "SEPA Mandate",
                "for_value": self.allowed.name,
            }
        ).insert(ignore_permissions=True)
        self.track_doc("User Permission", up.name)
        self.password = self._create_committed_login_password(self.staff)

    def _create_committed_login_password(self, user):
        """Set a real password and COMMIT. Load-bearing: the probe subprocess has its own DB
        connection and must see the users, mandates and User Permission written so far in
        this still-open transaction. (`_create_*` helper: recognised as a fixture commit.)"""
        from frappe.utils.password import update_password

        password = f"Probe-{frappe.generate_hash()[:12]}!"
        update_password(user, password)
        frappe.db.commit()
        return password

    def _create_oc3296_mandate(self):
        return frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "mandate_id": f"TEST-OC3296-{frappe.generate_hash(length=8)}",
                "account_holder_name": "Open Count Oracle Holder",
                "iban": "NL91ABNA0417164300",
                "sign_date": frappe.utils.today(),
            }
        ).insert(ignore_permissions=True)

    def _http_open_count_probe(self, user, password, names, doctype="SEPA Mandate"):
        site = frappe.local.site
        script = textwrap.dedent(
            f"""
            import json
            import frappe
            frappe.init(site={site!r})
            frappe.connect()
            frappe.clear_cache()
            frappe.destroy()
            import frappe.app
            from werkzeug.test import Client
            client = Client(frappe.app.application)
            headers = {{"X-Frappe-Site-Name": {site!r}}}
            login = client.post("/api/method/login",
                data={{"usr": {user!r}, "pwd": {password!r}}}, headers=headers)
            assert login.status_code == 200, login.get_data(as_text=True)
            cookie = "; ".join(c.split(";")[0] for c in login.headers.get_all("Set-Cookie"))
            out = {{}}
            for name in {list(names)!r}:
                r = client.get("/api/method/frappe.desk.notifications.get_open_count",
                    query_string={{"doctype": {doctype!r}, "name": name}},
                    headers={{**headers, "Cookie": cookie}})
                out[name] = {{"status": r.status_code, "body": r.get_data(as_text=True),
                    "content_type": r.headers.get("Content-Type")}}
            print(json.dumps(out))
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=os.path.join(get_bench_path(), "sites"),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    @staticmethod
    def _response_shape(resp):
        body = json.loads(resp["body"])
        for key in DEV_ONLY_KEYS:
            body.pop(key, None)
        return {"status": resp["status"], "content_type": resp["content_type"], "body": body}

    def _oc3296_error_log_count(self):
        # Error Log is MyISAM (non-transactional): the count is current without a commit.
        return frappe.db.count("Error Log")

    def test_unknown_and_forbidden_names_are_indistinguishable_over_http(self):
        before = self._oc3296_error_log_count()
        out = self._http_open_count_probe(self.staff, self.password, [self.forbidden.name, self.unknown])
        after_both = self._oc3296_error_log_count()

        forbidden = self._response_shape(out[self.forbidden.name])
        unknown = self._response_shape(out[self.unknown])

        # Control with a real row: the forbidden one really exists and really is refused.
        self.assertTrue(frappe.db.exists("SEPA Mandate", self.forbidden.name))
        self.assertGreaterEqual(forbidden["status"], 400, forbidden)

        self.assertEqual(unknown["status"], forbidden["status"])
        self.assertEqual(unknown["body"].get("exc_type"), forbidden["body"].get("exc_type"))
        # Names differ by construction, so compare the channels with the name masked out.
        self.assertEqual(
            self._mask_oc3296_name(unknown, self.unknown), self._mask_oc3296_name(forbidden, self.forbidden.name), (unknown, forbidden)
        )
        self.assertNotIn("_server_messages", unknown["body"])
        self.assertNotIn("_server_messages", forbidden["body"])
        self.assertEqual(after_both - before, 0, "Error Log must not grow for either probe")

    @staticmethod
    def _mask_oc3296_name(shape, name):
        return json.loads(json.dumps(shape).replace(name, "<NAME>"))

    def test_control_an_allowed_mandate_still_returns_counts(self):
        out = self._http_open_count_probe(self.staff, self.password, [self.allowed.name])
        resp = out[self.allowed.name]
        self.assertEqual(resp["status"], 200, resp)
        message = json.loads(resp["body"])["message"]
        self.assertIn("external_links_found", message["count"])

    def test_control_administrator_is_unaffected(self):
        admin_pwd = self._create_committed_login_password("Administrator")
        out = self._http_open_count_probe("Administrator", admin_pwd, [self.forbidden.name, self.unknown])
        self.assertEqual(out[self.forbidden.name]["status"], 200, out)
        unknown = out[self.unknown]
        # Administrator has no "forbidden" state to hide behind: keeps core's own 404.
        self.assertEqual(unknown["status"], 404, unknown)
