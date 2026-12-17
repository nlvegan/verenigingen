"""#2129: the guest income-suggestion endpoint, driven over the real WSGI app as a Guest.

`get_income_contribution_suggestion` is `allow_guest=True` so /word-lid and the application form can show
the SERVER's number. Three properties are measured over HTTP (`werkzeug.test.Client(frappe.app.application)`,
no login, no CSRF token, the way an anonymous browser calls it):

1. a public Income-Based template answers with the server amount (the template's own band);
2. a template that is NOT public (inactive type, Fixed mode, not a template, unknown name) is refused
   exactly like an unknown name: same HTTP status, same body, same Error Log delta;
3. one visitor IP is rate limited, another is not.

The WSGI half runs as a SUBPROCESS (`frappe.app.application` re-inits `frappe.local` per request; same
approach as test_load_unpaid_invoices_limit_2843). The subprocess COMMITS its fixtures (a Membership Type per
case, with its auto-created template) and deletes them in a `finally`; row counts are compared before/after.
If the subprocess is KILLED, the "WSGI2129-*" types stay and are removed by the next run's setup.
"""

import json
import os
import subprocess
import sys
import textwrap

import frappe
from frappe.utils import get_bench_path

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

CMD = "/api/method/verenigingen.api.membership_application.get_income_contribution_suggestion"

SCRIPT = textwrap.dedent(
    """
    import json
    import frappe

    SITE = {site!r}
    PREFIX = "WSGI2129-"
    TABLES = ("Membership Type", "Membership Dues Schedule")
    out = {{"responses": {{}}}}

    frappe.init(site=SITE)
    frappe.connect()
    frappe.set_user("Administrator")

    def purge():
        for mt in frappe.get_all("Membership Type", filters={{"membership_type_name": ["like", PREFIX + "%"]}}, pluck="name"):
            for sch in frappe.get_all("Membership Dues Schedule", filters={{"membership_type": mt}}, pluck="name"):
                frappe.delete_doc("Membership Dues Schedule", sch, force=True, ignore_permissions=True)
            frappe.delete_doc("Membership Type", mt, force=True, ignore_permissions=True)

    def make(tag, mode="Income-Based", active=1, min_pct=0.8, max_pct=2.5, reference=3500, lower=2200, broken=False):
        mt = frappe.new_doc("Membership Type")
        mt.membership_type_name = PREFIX + tag
        mt.is_active = 1
        mt.minimum_amount = 5
        mt.role_profile = "Verenigingen Member"
        mt.insert(ignore_permissions=True)
        tpl = frappe.get_doc("Membership Dues Schedule", mt.dues_schedule_template)
        tpl.contribution_mode = mode
        tpl.income_calculation_type = "Progressive"
        tpl.billing_frequency = "Annual"
        tpl.progressive_reference_income = reference
        tpl.progressive_lower_threshold = lower
        tpl.progressive_min_percentage = min_pct
        tpl.progressive_max_percentage = max_pct
        tpl.suggested_amount = 30
        tpl._skip_template_validation = True
        tpl.save(ignore_permissions=True)
        if broken:
            # #3715: save now refuses lower > reference on a template, so write the broken band raw
            # (probe shortcut: the endpoint must still answer a persisted bad template with a refusal).
            frappe.db.set_value("Membership Dues Schedule", tpl.name, {{"progressive_reference_income": 1000, "progressive_lower_threshold": 2000}})
        if not active:
            frappe.db.set_value("Membership Type", mt.name, "is_active", 0)
        return tpl.name

    purge()
    frappe.db.commit()
    started = frappe.utils.now_datetime()
    out["before"] = {{t: frappe.db.count(t) for t in TABLES}}
    try:
        public = make("public")
        inactive = make("inactive", active=0)
        fixed = make("fixed", mode="Fixed")
        broken = make("broken", broken=True)
        frappe.db.commit()
        out["public"] = public

        import frappe.app
        from werkzeug.test import Client
        client = Client(frappe.app.application)
        headers = {{"X-Frappe-Site-Name": SITE}}

        def call(schedule, ip, income="2000", frequency=None):
            data = {{"schedule": schedule, "monthly_income": income}}
            if frequency:
                data["billing_frequency"] = frequency
            frappe.db.rollback()  # fresh snapshot: the app ran on its own connection
            errors_before = frappe.db.count("Error Log")
            resp = client.post({cmd!r}, data=data, headers=headers, environ_base={{"REMOTE_ADDR": ip}})
            frappe.db.rollback()
            return {{
                "status": resp.status_code,
                "body": resp.get_data(as_text=True),
                "error_logs": frappe.db.count("Error Log") - errors_before,
            }}

        out["responses"]["public"] = call(public, "10.21.29.1")
        out["responses"]["public_high"] = call(public, "10.21.29.1", income="5000")
        out["responses"]["weekly"] = call(public, "10.21.29.1", frequency="Weekly")
        out["responses"]["unknown"] = call("NO-SUCH-TEMPLATE-2129", "10.21.29.2")
        out["responses"]["inactive"] = call(inactive, "10.21.29.3")
        out["responses"]["fixed"] = call(fixed, "10.21.29.4")
        for label, income in (("inf", "inf"), ("nan", "nan"), ("huge", "1e999"), ("big", "1e308")):
            out["responses"]["income_" + label] = call(public, "10.21.29.6", income=income)
        out["responses"]["broken"] = call(broken, "10.21.29.7")
        out["responses"]["not_a_template"] = call("Administrator", "10.21.29.5")

        # rate limit: hammer one IP until it is refused, then show a second IP is unaffected
        # fresh addresses per run: the counter lives in redis for the window, so a fixed IP would
        # carry over from the previous run
        import random
        octets = [random.randint(1, 254) for _ in range(3)]
        flooder = "10.{{}}.{{}}.{{}}".format(*octets)
        statuses = []
        for _ in range(130):
            statuses.append(call(public, flooder)["status"])
        out["flood_statuses"] = statuses
        out["other_visitor_after_flood"] = call(public, "10.{{}}.{{}}.{{}}".format(octets[0], octets[1], 255 - octets[2] % 254))
    finally:
        frappe.init(site=SITE)
        frappe.connect()
        frappe.set_user("Administrator")
        purge()
        frappe.db.commit()
        out["after"] = {{t: frappe.db.count(t) for t in TABLES}}
    print("RESULT" + json.dumps(out, default=str))
    """
)


class TestIncomeSuggestionGuestWsgi2129(EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        script = SCRIPT.format(site=frappe.local.site, cmd=CMD)
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=os.path.join(get_bench_path(), "sites"),
            capture_output=True,
            text=True,
            timeout=500,
        )
        lines = [line for line in result.stdout.splitlines() if line.startswith("RESULT")]
        assert lines, result.stdout[-3000:] + "\n" + result.stderr[-3000:]
        cls.out = json.loads(lines[-1][len("RESULT") :])

    @staticmethod
    def _strip_clock_2129(value):
        if isinstance(value, dict):
            return {k: TestIncomeSuggestionGuestWsgi2129._strip_clock_2129(v) for k, v in value.items() if k != "timestamp"}
        if isinstance(value, list):
            return [TestIncomeSuggestionGuestWsgi2129._strip_clock_2129(v) for v in value]
        return value

    def _reply_2129(self, key):
        """Every channel a Guest can see, minus the per-request clock."""
        resp = self.out["responses"][key]
        return {
            "status": resp["status"],
            "body": self._strip_clock_2129(json.loads(resp["body"])),
            "error_logs": resp["error_logs"],
        }

    def _body_2129(self, key):
        resp = self.out["responses"][key]
        return resp["status"], json.loads(resp["body"])

    def test_a_guest_gets_the_servers_number_from_the_templates_band(self):
        status, body = self._body_2129("public")
        self.assertEqual(status, 200, body)
        data = body["message"]["data"]
        self.assertAlmostEqual(data["amount"], 2000 * 0.8 / 100 * 12, places=2)  # at/below the lower threshold
        _status, high = self._body_2129("public_high")
        self.assertAlmostEqual(high["message"]["data"]["amount"], 5000 * 2.5 / 100 * 12, places=2)

    def test_the_response_carries_nothing_beyond_the_suggestion(self):
        _status, body = self._body_2129("public")
        self.assertEqual(set(body["message"]["data"]), {"amount", "percentage", "position", "billing_frequency"})

    def test_an_unsupported_frequency_is_not_priced(self):
        _status, body = self._body_2129("weekly")
        self.assertFalse(body["message"]["success"], body)

    def test_a_non_public_template_is_refused_exactly_like_an_unknown_one(self):
        unknown = self._reply_2129("unknown")
        self.assertFalse(unknown["body"]["message"]["success"], "control: unknown is a refusal")
        for case in ("inactive", "fixed", "not_a_template"):
            with self.subTest(case=case):
                self.assertEqual(self._reply_2129(case), unknown)

    def test_a_non_finite_or_absurd_income_is_a_refusal_with_valid_json(self):
        def _refuse_constant(name):
            raise AssertionError(f"body contains the non-JSON constant {name}")

        unknown = self._reply_2129("unknown")
        for label in ("inf", "nan", "huge", "big"):
            with self.subTest(income=label):
                resp = self.out["responses"]["income_" + label]
                json.loads(resp["body"], parse_constant=_refuse_constant)  # strict: Infinity/NaN fail
                self.assertEqual(self._reply_2129("income_" + label), unknown)

    def test_a_misconfigured_public_template_refuses_like_the_rest_but_leaves_a_trace(self):
        unknown = self._reply_2129("unknown")
        broken = self._reply_2129("broken")
        self.assertEqual(unknown["error_logs"], 0, "control: the other refusals write no Error Log")
        self.assertEqual(broken["error_logs"], 1)
        self.assertEqual({**broken, "error_logs": 0}, unknown)  # same status and body for the guest

    def test_the_fixtures_were_removed(self):
        self.assertEqual(self.out["before"], self.out["after"])

    def test_one_visitor_is_rate_limited_and_another_is_not(self):
        statuses = self.out["flood_statuses"]
        self.assertEqual(statuses[0], 200)
        self.assertIn(429, statuses, "the flooding IP was never refused")
        other = self.out["other_visitor_after_flood"]
        self.assertEqual(other["status"], 200, other)
