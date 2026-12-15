"""#3067: the dormant-volunteer re-application through the REAL WSGI app.

Run as a SUBPROCESS (``frappe.app.application`` destroys/re-inits frappe.local per request, which would tear
down this test's own local; same reason and approach as test_ponto_callback_wsgi). The test process commits
nothing. The subprocess owns the rows it commits and removes them in a ``finally``. Every request carries its
own REMOTE_ADDR so the per-IP rate-limit buckets are never shared between runs. Persistence is read back on a
FRESH connection (a new init + connect), which cannot see uncommitted data.

Proves what the in-process tests cannot: the submit POST persists nothing to the volunteer; a GET of the
emailed link (what a mail scanner does) changes nothing; the confirm POST persists the reactivation, once.
"""

import json
import os
import subprocess
import sys
import textwrap

import frappe
from frappe.utils import get_bench_path

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

SCRIPT = textwrap.dedent(
    """
    import json, re, uuid, itertools
    from email import message_from_string
    import frappe

    SITE = {site!r}
    frappe.init(site=SITE)
    frappe.connect()
    frappe.set_user("Administrator")

    EMAIL = "wsgi-3067-" + uuid.uuid4().hex[:8] + "@example.com"
    out = {{}}
    vol_name = None

    def fresh():
        frappe.destroy()
        frappe.init(site=SITE)
        frappe.connect()

    def row():
        fresh()
        return frappe.db.get_value("Volunteer", vol_name, ["status", "volunteer_name", "commitment_level"], as_dict=True)

    try:
        vol = frappe.new_doc("Volunteer")
        vol.volunteer_name = "Dormant Wsgi"
        vol.email = EMAIL
        vol.status = "Inactive"
        vol.start_date = frappe.utils.today()
        vol.insert()
        vol_name = vol.name
        frappe.db.commit()
        frappe.destroy()

        import frappe.app
        from werkzeug.test import Client

        client = Client(frappe.app.application)
        headers = {{"X-Frappe-Site-Name": SITE}}
        base = uuid.uuid4().int
        seq = itertools.count(1)

        def addr():
            n = base + next(seq)
            return f"10.{{(n >> 16) % 250 + 1}}.{{(n >> 8) % 250 + 1}}.{{n % 250 + 1}}"

        SUBMIT = "/api/method/verenigingen.api.volunteer_application.submit_volunteer_application"
        CONFIRM = "/api/method/verenigingen.api.volunteer_application.confirm_volunteer_reapplication"
        form = dict(first_name="Wsgi", last_name="Returner", email=EMAIL, birth_date="1990-05-01",
                    motivation="wsgi-3067", time_commitment="11-20")

        r = client.post(SUBMIT, data=form, headers=headers, environ_base={{"REMOTE_ADDR": addr()}})
        out["submit_code"] = r.status_code
        out["submit_data"] = (r.get_json() or {{}}).get("message", {{}}).get("data")
        out["after_submit"] = row()

        frappe.destroy(); frappe.init(site=SITE); frappe.connect()
        queues = frappe.get_all("Email Queue Recipient", {{"recipient": EMAIL}}, pluck="parent")
        text = ""
        for raw in frappe.get_all("Email Queue", {{"name": ["in", queues or [""]]}}, pluck="message"):
            for part in message_from_string(raw).walk():
                body = part.get_payload(decode=True) if not part.is_multipart() else None
                text += body.decode(part.get_content_charset() or "utf-8", "replace") if body else ""
        links = re.findall(r"/volunteer-bevestig\\?[^'\\"\\s<>)]+", text)
        links = [x.replace("&amp;", "&") for x in links]
        out["links"] = len(set(links))
        link = links[0]
        request_name = re.search(r"request=([^&]+)", link).group(1)
        token = re.search(r"token=([^&]+)", link).group(1)
        frappe.destroy()

        g = client.get(link, headers=headers, environ_base={{"REMOTE_ADDR": addr()}})
        out["page_code"] = g.status_code
        out["page_has_button"] = b"confirm-button" in g.data
        out["after_get"] = row()
        frappe.destroy()

        bad = client.post(CONFIRM, data=dict(request=request_name, token="0" * 64), headers=headers,
                          environ_base={{"REMOTE_ADDR": addr()}})
        out["bad_token"] = (bad.get_json() or {{}}).get("message", {{}}).get("success")
        out["after_bad"] = row()
        frappe.destroy()

        ok = client.post(CONFIRM, data=dict(request=request_name, token=token), headers=headers,
                         environ_base={{"REMOTE_ADDR": addr()}})
        out["confirm_code"] = ok.status_code
        out["confirm_success"] = (ok.get_json() or {{}}).get("message", {{}}).get("success")
        out["after_confirm"] = row()
        frappe.destroy()

        again = client.post(CONFIRM, data=dict(request=request_name, token=token), headers=headers,
                            environ_base={{"REMOTE_ADDR": addr()}})
        out["replay_success"] = (again.get_json() or {{}}).get("message", {{}}).get("success")
    finally:
        def cleanup():
            fresh()
            frappe.set_user("Administrator")
            if vol_name and frappe.db.exists("Volunteer", vol_name):
                frappe.delete_doc("Volunteer", vol_name, force=True, ignore_permissions=True)
            for parent in frappe.get_all("Email Queue Recipient", {{"recipient": EMAIL}}, pluck="parent"):
                frappe.db.delete("Email Queue Recipient", {{"parent": parent}})
                frappe.db.delete("Email Queue", {{"name": parent}})
            if vol_name:
                frappe.db.delete("Version", {{"docname": vol_name}})
                frappe.db.delete("Comment", {{"reference_name": vol_name}})
            frappe.db.commit()

        # a worker handling the volunteer's own Account Creation Request can hold its row (a 1205 on the
        # delete) or the Version index (a 1213); retry on a new connection
        import time

        for attempt in range(8):
            try:
                cleanup()
                break
            except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
                time.sleep(2)
        frappe.destroy()
    print("RESULT:" + json.dumps(out, default=str))
    """
)


class TestVolunteerReapplicationWsgi3067(EnhancedTestCase):
    def test_the_link_flow_through_the_real_app(self):
        script = SCRIPT.format(site=frappe.local.site)
        bench = get_bench_path()
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=os.path.join(bench, "sites"),
            capture_output=True,
            text=True,
            timeout=300,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        )
        line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT:")), None)
        self.assertIsNotNone(line, f"subprocess failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-3000:]}")
        out = json.loads(line[len("RESULT:") :])

        self.assertEqual(out["submit_code"], 200, out)
        self.assertEqual(out["submit_data"]["volunteer_name"], None)
        self.assertEqual(out["after_submit"]["status"], "Inactive", "the submit POST must write nothing")
        self.assertEqual(out["after_submit"]["volunteer_name"], "Dormant Wsgi")
        self.assertEqual(out["links"], 1)
        self.assertEqual((out["page_code"], out["page_has_button"]), (200, True))
        self.assertEqual(out["after_get"]["status"], "Inactive", "a GET (mail scanner) must change nothing")
        self.assertFalse(out["bad_token"])
        self.assertEqual(out["after_bad"]["status"], "Inactive")
        self.assertTrue(out["confirm_success"], out)
        self.assertEqual(out["after_confirm"]["status"], "New", "the confirm POST must persist")
        self.assertEqual(out["after_confirm"]["volunteer_name"], "Wsgi Returner")
        self.assertEqual(out["after_confirm"]["commitment_level"], "Weekly")
        self.assertFalse(out["replay_success"], "the link is single use")
