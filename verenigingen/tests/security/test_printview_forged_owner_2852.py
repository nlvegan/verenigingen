"""#2852: ``frappe.www.printview.get_html_and_style`` / ``get_rendered_raw_commands`` build a
document from a CLIENT-posted dict (``frappe.get_doc(parse_json(doc), check_permission=True)``), the
sibling of #2562's ``run_doc_method(docs=...)``. #2562's guard (``has_unforged_owner``) compares a
NAMED document's claimed owner with the stored row everywhere, but stands down for a NAMELESS one
outside run_doc_method (server-built ``new_doc``), so a posted ``{"doctype": ..., "owner": <me>}``
without a name satisfied an ``if_owner`` row on these routes.

Measured on develop (real WSGI POST, API-key user holding only if_owner roles, test_site_8): Donation
Campaign nameless forged owner -> 200 (body echoed the posted values); named forged / unknown /
honest-foreign -> 403. Member nameless was already 403 (its own permission layer). Query count is not
compared over WSGI. PROBE SHORTCUT: the own-row control sets the owner with ``db.set_value`` (a stored
row owned by the caller is exactly what that control needs; no flow creates one for this role).
"""

import json
import os
import subprocess
import sys

import frappe
from frappe.utils import get_bench_path

from verenigingen.permissions import _is_run_doc_method_dispatch
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

_PROBE = r"""
import json, sys, uuid, frappe
from werkzeug.test import Client
SITE=sys.argv[1]
frappe.init(site=SITE); frappe.connect(); frappe.clear_cache()
frappe.set_user("Administrator")
tag=uuid.uuid4().hex[:6]; made=[]
def mk(doc, **flags):
    d=frappe.get_doc(doc); d.flags.ignore_permissions=True
    for k in flags: setattr(d.flags,k,True)
    d.insert(); made.append((d.doctype,d.name)); return d
def user(email, roles):
    u=frappe.get_doc({"doctype":"User","email":email,"first_name":"P","send_welcome_email":0,"roles":[{"role":r} for r in roles]}).insert()
    made.append(("User",email)); u.api_key=frappe.generate_hash(length=15); sec=frappe.generate_hash(length=15); u.api_secret=sec; u.save()
    return {"email":email,"hdr":{"Authorization":f"token {u.api_key}:{sec}","X-Frappe-Site-Name":SITE}}
out={}
try:
    att=user(f"pv-a-{tag}@test.invalid",["Verenigingen Volunteer","Verenigingen Member"])
    staff=user(f"pv-s-{tag}@test.invalid",["System Manager","Accounts User","Verenigingen Administrator"])
    camp=mk({"doctype":"Donation Campaign","campaign_name":"PV "+tag,"campaign_type":"Other","status":"Active","start_date":"2026-01-01"})
    owned=mk({"doctype":"Donation Campaign","campaign_name":"PVO "+tag,"campaign_type":"Other","status":"Active","start_date":"2026-01-01"})
    frappe.db.set_value("Donation Campaign",owned.name,"owner",att["email"],update_modified=False)
    frappe.db.commit(); frappe.destroy()
    import frappe.app
    c=Client(frappe.app.application,use_cookies=False)
    def call(who, dt, name, owner, fn="get_html_and_style", detail=False):
        doc={"doctype":dt,"owner":owner,"campaign_name":"SECRET-CLIENT","first_name":"X","last_name":"Y","email":"a@b.invalid"}
        if name is not None: doc["name"]=name
        data={"doc":json.dumps(doc)}
        r=c.post("/api/method/frappe.www.printview."+fn,data=data,headers=who["hdr"])
        if not detail: return r.status_code
        j=json.loads(r.get_data(as_text=True) or "{}")
        return {"status":r.status_code,"exc_type":j.get("exc_type"),"messages":j.get("_server_messages"),"keys":sorted(j.get("message",{}) if isinstance(j.get("message"),dict) else []), "excerpt": r.get_data(as_text=True)[:0]}
    for fn in ("get_html_and_style","get_rendered_raw_commands"):
        n=camp.name; dt="Donation Campaign"
        out[fn]={"forged_named":call(att,dt,n,att["email"],fn),"forged_nameless":call(att,dt,None,att["email"],fn),
          "unknown_named":call(att,dt,n+"-nope",att["email"],fn),"honest_foreign":call(att,dt,n,"Administrator",fn),
          "own_row_named":call(att,dt,owned.name,att["email"],fn),
          "staff_named":call(staff,dt,n,"Administrator",fn),"staff_nameless":call(staff,dt,None,staff["email"],fn)}
    # channels: forged vs unknown (named)
    def ch(dt,name,owner):
        frappe.init(site=SITE); frappe.connect(); b=frappe.db.count("Error Log"); frappe.destroy()
        r=call(att,dt,name,owner,detail=True)
        frappe.init(site=SITE); frappe.connect(); d=frappe.db.count("Error Log")-b; frappe.destroy()
        r["error_logs"]=d; return r
    out["oracle.forged"]=ch("Donation Campaign",camp.name,att["email"])
    out["oracle.unknown"]=ch("Donation Campaign",camp.name+"-nope",att["email"])
    out["oracle.nameless"]=ch("Donation Campaign",None,att["email"])
finally:
    frappe.init(site=SITE); frappe.connect(); frappe.set_user("Administrator")
    for dt,n in reversed(made):
        try: frappe.delete_doc(dt,n,force=1,ignore_permissions=True)
        except Exception as e: sys.stderr.write("cleanup %s %s %r\n"%(dt,n,e))
    frappe.db.commit(); frappe.clear_cache()
print("RESULT"+json.dumps(out,indent=1))
"""


class TestPrintviewForgedOwner2852(EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        result = subprocess.run(
            [sys.executable, "-c", _PROBE, frappe.local.site],
            cwd=os.path.join(get_bench_path(), "sites"),
            capture_output=True,
            text=True,
            timeout=400,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)},
        )
        line = next((x for x in result.stdout.splitlines() if x.startswith("RESULT")), None)
        if result.returncode != 0 or line is None:
            raise AssertionError(result.stdout + "\n" + result.stderr)
        cls.out = json.loads(result.stdout[result.stdout.index("RESULT") + len("RESULT") :])

    def test_a_nameless_posted_owner_does_not_satisfy_if_owner_on_either_printview_route(self):
        for route in ("get_html_and_style", "get_rendered_raw_commands"):
            with self.subTest(route=route):
                self.assertEqual(self.out[route]["forged_nameless"], 403)

    def test_named_forged_unknown_and_foreign_owner_stay_refused(self):
        for route in ("get_html_and_style", "get_rendered_raw_commands"):
            for variant in ("forged_named", "unknown_named", "honest_foreign"):
                with self.subTest(route=route, variant=variant):
                    self.assertEqual(self.out[route][variant], 403)

    def test_the_real_owner_of_a_stored_row_and_staff_still_render(self):
        """Controls with real rows: a refuse-everything fix reddens these. get_rendered_raw_commands
        answers 417 ('not a raw printing format') once permission has passed, so 417 is the pass there."""
        self.assertEqual(self.out["get_html_and_style"]["own_row_named"], 200)
        self.assertEqual(self.out["get_html_and_style"]["staff_named"], 200)
        self.assertEqual(self.out["get_html_and_style"]["staff_nameless"], 200)
        self.assertEqual(self.out["get_rendered_raw_commands"]["own_row_named"], 417)
        self.assertEqual(self.out["get_rendered_raw_commands"]["staff_nameless"], 417)

    def test_a_nameless_forgery_is_refused_identically_to_a_forbidden_and_an_unknown_id(self):
        """Every compared channel: status, exc_type, _server_messages, Error Log delta."""
        self.assertEqual(self.out["oracle.nameless"], self.out["oracle.forged"])
        self.assertEqual(self.out["oracle.unknown"], self.out["oracle.forged"])
        self.assertEqual(self.out["oracle.forged"]["status"], 403)

    def test_the_printview_dispatch_is_recognised_and_other_cmds_are_not(self):
        for cmd in ("frappe.www.printview.get_html_and_style", "frappe.www.printview.get_rendered_raw_commands"):
            with self.subTest(cmd=cmd):
                frappe.form_dict["cmd"] = cmd
                try:
                    self.assertTrue(_is_run_doc_method_dispatch())
                finally:
                    frappe.form_dict.pop("cmd", None)
        frappe.form_dict["cmd"] = "frappe.client.get"
        try:
            self.assertFalse(_is_run_doc_method_dispatch())
        finally:
            frappe.form_dict.pop("cmd", None)
