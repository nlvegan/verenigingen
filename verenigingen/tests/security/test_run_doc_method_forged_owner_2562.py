"""#2562: ``run_doc_method(docs=...)`` must not let a caller satisfy an ``if_owner`` row by
posting ``owner=<themselves>``.

``frappe.handler.run_doc_method`` with ``docs`` builds the document from the CLIENT's dict and
checks permission on it, so the owner Frappe compared with the session user was whatever the client
posted. The four doctypes with an ``if_owner`` row (Donation Campaign, Member, Membership,
Contribution Amendment Request) are probed here through a real WSGI POST (v1 ``/api/method`` and v2
``/api/v2/method``) as an API-key user who holds only the if_owner roles, in a subprocess with its
own DB connection and committed fixtures (removed again in its ``finally``).

Measured on develop (c843d212e), same probe: Donation Campaign methods 200 on v1 (v2 refuses:
POST needs write); ``Member.get_current_membership_fee`` 200 on v1 AND v2; an unknown name 404 while
an honest foreign owner 403. ``Member`` is a separate path: its ``has_permission()`` controller
method calls ``has_member_permission`` directly, so Frappe's hook list never runs for it.

PROBE SHORTCUTS: Membership and Contribution Amendment Request rows are inserted with ignore flags;
their ``get_billing_amount`` / ``get_impact_preview`` are ``high_security_api`` and refused this
caller at the decorator on develop too, so for those two the guard is asserted at the permission
layer (``frappe.has_permission`` on a forged doc), not through a method that ran. Query count is not
compared over WSGI.
"""

import contextlib
import json
import os
import subprocess
import sys

import frappe
from frappe.utils import get_bench_path
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.permissions import _is_run_doc_method_dispatch
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

_PROBE = r"""
import json, sys, uuid, frappe
from frappe.utils import add_days, today
from werkzeug.test import Client
SITE=sys.argv[1]
frappe.init(site=SITE); frappe.connect(); frappe.clear_cache()
import verenigingen; sys.stderr.write("PKG %s\n"%verenigingen.__file__)
frappe.set_user("Administrator")
tag=uuid.uuid4().hex[:6]
made=[]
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
    attacker=user(f"forge-a-{tag}@example.org",["Verenigingen Volunteer","Verenigingen Member"])
    staff=user(f"forge-s-{tag}@example.org",["System Manager","Accounts User","Verenigingen Administrator"])
    vstaff=user(f"forge-v-{tag}@example.org",["Verenigingen Staff"])
    sysmgr=user(f"forge-m-{tag}@example.org",["System Manager"])
    camp=mk({"doctype":"Donation Campaign","campaign_name":"Forge "+tag,"campaign_type":"Other","status":"Active","start_date":"2026-01-01"})
    member=mk({"doctype":"Member","first_name":"Forge","last_name":tag,"email":f"fm-{tag}@test.invalid"}, ignore_customer_sync=True)
    mt=frappe.db.get_value("Membership Type",{}) or mk({"doctype":"Membership Type","membership_type_name":"Forge "+tag,"amount":10,"billing_period":"Annual"},ignore_mandatory=True,ignore_links=True).name
    cases={"Donation Campaign":(camp.name,["get_project_summary","get_recent_donations","get_top_donors"]),
           "Member":(member.name,["get_current_membership_fee","get_address_members_html"])}
    try:
        ms=mk({"doctype":"Membership","member":member.name,"membership_type":mt,"start_date":"2026-01-01","status":"Active"},ignore_mandatory=True,ignore_links=True,ignore_validate=True)
        cases["Membership"]=(ms.name,["get_billing_amount"])
        car=mk({"doctype":"Contribution Amendment Request","membership":ms.name,"amendment_type":"Fee Change","status":"Draft","requested_date":today(),"effective_date":add_days(today(),30)},ignore_mandatory=True,ignore_links=True,ignore_validate=True)
        cases["Contribution Amendment Request"]=(car.name,["get_impact_preview"])
    except Exception as e:
        out["setup_error"]=repr(e)[:300]
    for dt,(name,_m) in cases.items():
        forged=frappe.get_doc({"doctype":dt,"name":name,"owner":attacker["email"]})
        honest=frappe.get_doc({"doctype":dt,"name":name,"owner":"Administrator"})
        unknown=frappe.get_doc({"doctype":dt,"name":name+"-nope","owner":attacker["email"]})
        out["perm."+dt]={"forged":bool(frappe.has_permission(dt,"read",doc=forged,user=attacker["email"])),
            "unknown":bool(frappe.has_permission(dt,"read",doc=unknown,user=attacker["email"]))}
    frappe.db.commit(); frappe.destroy()
    import frappe.app
    c=Client(frappe.app.application,use_cookies=False)
    # in-process query counter over the WSGI client: count Database.sql calls made while the request runs
    import frappe.database.database as _dbmod
    _cnt=[0]; _last_q=[0]; _orig_sql=_dbmod.Database.sql
    def _counting_sql(self,*a,**k):
        _cnt[0]+=1; return _orig_sql(self,*a,**k)
    _dbmod.Database.sql=_counting_sql
    def call(who, dt, name, m, owner, v2=False, detail=False, extra=None):
        frappe.init(site=SITE); frappe.connect()
        mod=frappe.db.get_value(dt,name,"modified") if frappe.db.exists(dt,name) else None
        frappe.destroy()
        doc={"doctype":dt,"name":name,"owner":owner,"modified":str(mod) if mod else "2026-01-01 00:00:00"}
        for k,v in (extra or {}).items():
            if v is None: doc.pop(k,None)
            else: doc[k]=v
        _cnt[0]=0
        if v2:
            r=c.post("/api/v2/method/run_doc_method",json={"method":m,"document":doc},headers=who["hdr"])
        else:
            r=c.post("/api/method/run_doc_method",data={"method":m,"docs":json.dumps(doc)},headers=who["hdr"])
        _last_q[0]=_cnt[0]
        return r.status_code if not detail else (r, name)
    def channels(dt, name, m, extra=None, v2=False, who=None, warm=False):
        if warm:  # two uncounted requests first: the third sees warm caches, so the query count is comparable
            for _i in range(2): call(who or attacker,dt,name,m,(who or attacker)["email"],v2=v2,extra=extra)
        frappe.init(site=SITE); frappe.connect(); before=frappe.db.count("Error Log"); frappe.destroy()
        r,_n=call(who or attacker,dt,name,m,(who or attacker)["email"],v2=v2,detail=True,extra=extra)
        frappe.init(site=SITE); frappe.connect(); delta=frappe.db.count("Error Log")-before; frappe.destroy()
        body=r.get_data(as_text=True).replace(name,"<NAME>")
        j=json.loads(body)
        errs=[{k:e.get(k) for k in ("type","message")} for e in (j.get("errors") or [])]  # v2 body; v1 has none
        res={"status":r.status_code,"exc_type":j.get("exc_type"),"messages":j.get("_server_messages"),"errors":errs,"keys":sorted(j),"error_logs":delta}
        if warm: res["queries"]=_last_q[0]
        return res
    if "Donation Campaign" in cases:
        n=cases["Donation Campaign"][0]
        out["oracle.forged"]=channels("Donation Campaign",n,"get_project_summary")
        out["oracle.unknown"]=channels("Donation Campaign",n+"-nope","get_project_summary")
    # #3848: a posted __islocal must not change how a forged id and an unknown id are answered
    for dt,(name,methods) in cases.items():
        for ver in ("v1","v2"):
            for kind,n in (("forged",name),("unknown",name+"-nope")):
                out[f"islocal.{dt}.{ver}.{kind}"]=channels(dt,n,methods[0],extra={"__islocal":1},v2=ver=="v2",warm=True)
    # #4357: a plain Verenigingen Member (CAR create if_owner, no write) forges an UNSAVED CAR owned by self
    # for their own member and runs the self_service_api apply_amendment over v2. Without the preflight the
    # method body ran (200); real flow, no field shortcut except the Member.user link made as Administrator.
    frappe.init(site=SITE); frappe.connect(); frappe.set_user("Administrator")
    pm_user=user(f"forge-pm-{tag}@example.org",["Verenigingen Member"])
    own=mk({"doctype":"Member","first_name":"Own","last_name":tag,"email":pm_user["email"],"user":pm_user["email"]}, ignore_customer_sync=True)
    frappe.db.commit(); frappe.destroy()
    out["selfservice.apply_amendment.v2"]=channels("Contribution Amendment Request","new-car-"+tag,"apply_amendment",
        extra={"__islocal":1,"member":own.name,"membership":ms.name},v2=True,who=pm_user)
    out["selfservice.apply_amendment.v2_nameless"]=channels("Contribution Amendment Request","new-car-"+tag,"apply_amendment",
        extra={"__islocal":1,"name":None,"member":own.name,"membership":ms.name},v2=True,who=pm_user)
    for dt,(name,methods) in cases.items():
        for m in methods:
            out[f"{dt}.{m}"]={"forged_v1":call(attacker,dt,name,m,attacker["email"]),
                "forged_v2":call(attacker,dt,name,m,attacker["email"],v2=True),
                "islocal_1_v1":call(attacker,dt,name,m,attacker["email"],extra={"__islocal":1}),
                "islocal_str_v1":call(attacker,dt,name,m,attacker["email"],extra={"__islocal":"1"}),
                "islocal_1_v2":call(attacker,dt,name,m,attacker["email"],v2=True,extra={"__islocal":1}),
                "noname_v1":call(attacker,dt,name,m,attacker["email"],extra={"name":None}),
                "noname_islocal_v1":call(attacker,dt,name,m,attacker["email"],extra={"name":None,"__islocal":1}),
                "honest_foreign_v1":call(attacker,dt,name,m,"Administrator"),
                "noname_v2":call(attacker,dt,name,m,attacker["email"],v2=True,extra={"name":None}),
                "unknown_forged_v1":call(attacker,dt,name+"-nope",m,attacker["email"]),
                "unknown_forged_v2":call(attacker,dt,name+"-nope",m,attacker["email"],v2=True),
                "staff_v1":call(staff,dt,name,m,"Administrator")}
    # F1: a desk form on a NOT-YET-SAVED doc posts owner=<self> with a new-<doctype>-xxx name or none
    for who_label,who in (("vstaff",vstaff),("sysmgr",sysmgr),("staff",staff),("attacker",attacker)):
        for dt,m in (("Member","get_current_membership_fee"),("Donation Campaign","get_recent_donations")):
            for variant,extra in (("named",{"name":"new-"+dt.lower().replace(" ","-")+"-"+tag,"__islocal":1}),("nameless",{"name":None,"__islocal":1})):
                out[f"unsaved.{who_label}.{dt}.{variant}"]=call(who,dt,extra["name"] or "x",m,who["email"],extra=extra)
    # Non-admin holders of a CUSTOM DocPerm on Donation Campaign. LAST on purpose: any Custom DocPerm row
    # replaces the whole standard permission set for the doctype, so the callers above must have run.
    # role_a: full read + write only with if_owner.  role_b: full read + write, no if_owner.
    frappe.init(site=SITE); frappe.connect(); frappe.set_user("Administrator")  # call() destroyed the session
    role_a="Forge A "+tag; role_b="Forge B "+tag
    for r in (role_a, role_b):
        mk({"doctype":"Role","role_name":r,"desk_access":1})
    uno=user(f"forge-ro-{tag}@example.org",[role_a,"Verenigingen Volunteer","Verenigingen Member"]); uall=user(f"forge-rw-{tag}@example.org",[role_b,"Verenigingen Volunteer","Verenigingen Member"])
    def perm_row(role, **rights):
        return mk({"doctype":"Custom DocPerm","parent":"Donation Campaign","parenttype":"DocType","parentfield":"permissions","role":role,"permlevel":0,**rights})
    perm_row(role_a, read=1); perm_row(role_a, write=1, if_owner=1); perm_row(role_b, read=1, write=1)
    role_c="Forge C "+tag
    mk({"doctype":"Role","role_name":role_c,"desk_access":1})
    ucr=user(f"forge-cr-{tag}@example.org",[role_c,"Verenigingen Volunteer","Verenigingen Member"])
    perm_row(role_c, read=1, create=1)
    frappe.db.commit(); frappe.clear_cache()
    for label,who in (("ifowner_write",uno),("unrestricted",uall)):
        n=camp.name; m="get_recent_donations"
        out[f"custom.{label}.v1"]=call(who,"Donation Campaign",n,m,who["email"])
        out[f"custom.{label}.v2"]=call(who,"Donation Campaign",n,m,who["email"],v2=True)
        out[f"custom.{label}.unknown_v2"]=call(who,"Donation Campaign",n+"-nope",m,who["email"],v2=True)
    # a create-grant holder WITHOUT write: v2 asks `create` for an unknown unsaved id, `write` for a stored one
    for kind,nn in (("forged",camp.name),("unknown",camp.name+"-nope")):
        out[f"createonly.v2.{kind}"]=channels("Donation Campaign",nn,"get_recent_donations",extra={"__islocal":1},v2=True,who=ucr,warm=True)
finally:
    frappe.init(site=SITE); frappe.connect(); frappe.set_user("Administrator")
    for dt,n in reversed(made):
        try: frappe.delete_doc(dt,n,force=1,ignore_permissions=True)
        except Exception as e: sys.stderr.write("cleanup %s %s %r\n"%(dt,n,e))
    frappe.db.commit(); frappe.clear_cache()
print("RESULT"+json.dumps(out,indent=1))

"""


class TestRunDocMethodForgedOwner2562(EnhancedTestCase):
    @staticmethod
    @contextlib.contextmanager
    def _dispatching_run_doc_method(cmd="run_doc_method"):
        previous = frappe.form_dict.get("cmd")
        frappe.form_dict["cmd"] = cmd
        try:
            yield
        finally:
            if previous is None:
                frappe.form_dict.pop("cmd", None)
            else:
                frappe.form_dict["cmd"] = previous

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

    def test_probe_set_up_every_doctype(self):
        self.assertNotIn("setup_error", self.out, self.out.get("setup_error"))

    def test_forged_owner_is_refused_on_every_whitelisted_campaign_method(self):
        for method in ("get_project_summary", "get_recent_donations", "get_top_donors"):
            row = self.out[f"Donation Campaign.{method}"]
            with self.subTest(method=method):
                self.assertEqual((row["forged_v1"], row["forged_v2"]), (403, 403))

    def test_a_client_supplied_islocal_or_missing_name_does_not_skip_the_guard(self):
        """The posted dict controls __islocal, so the guard must not honour it (review of 1c27dd655)."""
        for key in ("Donation Campaign.get_recent_donations", "Member.get_current_membership_fee"):
            row = self.out[key]
            for variant in (
                "islocal_1_v1",
                "islocal_str_v1",
                "islocal_1_v2",
                "noname_v1",
                "noname_islocal_v1",
                "noname_v2",
            ):
                with self.subTest(method=key, variant=variant):
                    self.assertEqual(row[variant], 403)

    def test_forged_owner_is_refused_on_a_foreign_member_method_on_both_routes(self):
        row = self.out["Member.get_current_membership_fee"]
        self.assertEqual((row["forged_v1"], row["forged_v2"]), (403, 403))

    def test_an_unknown_name_is_refused_like_a_forbidden_one_on_every_compared_channel(self):
        """No ``__islocal``, the #3174 branch. Here a forged id is refused inside Frappe's handler and an
        unknown id by the preflight, so the traceback frames still differ (#4358, not fixed here). Frappe
        derives the ``_exc_source`` key from those frames, so it is part of #4358 and is excluded from the
        key comparison. Every other response key still has to match. Frappe sets the key only when a
        traceback path reads ``apps/verenigingen/verenigingen/``, as in CI. A worktree on PYTHONPATH never
        matches, which is why local runs never showed it."""
        forged, unknown = dict(self.out["oracle.forged"]), dict(self.out["oracle.unknown"])
        self.assertLessEqual(set(forged.pop("keys")) ^ set(unknown.pop("keys")), {"_exc_source"})
        self.assertEqual(forged, unknown)
        self.assertEqual(self.out["oracle.forged"]["status"], 403)
        for row in self.out.values():
            if isinstance(row, dict) and "unknown_forged_v1" in row:
                self.assertEqual(row["unknown_forged_v1"], row["honest_foreign_v1"])
                self.assertEqual(row["unknown_forged_v2"], row["forged_v2"])

    def test_a_posted_islocal_answers_a_forged_and_an_unknown_id_identically_on_every_channel(self):
        """#3848. A caller with only if_owner grants (Volunteer + Member) posts __islocal=1 with their own
        owner: the forged id (a real row, someone else's) and the unknown id must produce the same status,
        message / _server_messages / v2 errors, response keys and Error Log delta, on v1 and v2, for all four
        guarded doctypes. Red on develop: Donation Campaign, Member and Contribution Amendment Request
        differ in message on v1; Member v2 is 403 against 200. Names are normalised to <NAME> in the probe."""
        for key, forged in self.out.items():
            if key.startswith("islocal.") and key.endswith(".forged"):
                with self.subTest(key=key):
                    self.assertEqual(forged, self.out[key[: -len("forged")] + "unknown"])
                    self.assertEqual(forged["status"], 403)

    def test_a_plain_member_cannot_run_apply_amendment_on_a_forged_unsaved_request_over_v2(self):
        """#4357: Verenigingen Member holds CAR read+create with if_owner and no write. Posting an unsaved CAR
        owned by themselves for their own member to v2 run_doc_method reached apply_amendment's body (200)
        before the preflight covered __islocal. Controls: the user and member rows are real."""
        for key in ("selfservice.apply_amendment.v2", "selfservice.apply_amendment.v2_nameless"):
            with self.subTest(key=key):
                self.assertEqual(self.out[key]["status"], 403, self.out[key])

    def test_a_create_grant_without_write_cannot_tell_a_forged_id_from_an_unknown_one_on_v2(self):
        """#3848, the 403-vs-200 the issue describes: a Custom DocPerm role holding read+create (no write)
        on Donation Campaign. Frappe asks `create` for an unknown unsaved id and `write` for a stored one."""
        self.assertEqual(self.out["createonly.v2.forged"], self.out["createonly.v2.unknown"])
        self.assertEqual(self.out["createonly.v2.forged"]["status"], 403)

    def test_staff_can_still_run_the_methods(self):
        """Control: a real row exists and a blanket-access caller still gets a 200."""
        for key in ("Donation Campaign.get_recent_donations", "Member.get_current_membership_fee"):
            self.assertEqual(self.out[key]["staff_v1"], 200, key)

    def test_staff_and_system_manager_can_run_methods_on_an_unsaved_form(self):
        """F1 (review of #2729): a desk form on an unsaved doc posts owner=<self> plus a new-<doctype>-xxx
        name or none. Unrestricted callers are served (develop answered 200) for all three doctypes'
        guard; only an if_owner grant is refused. Probe shortcut: no row exists for these names, which is
        exactly what an unsaved form is."""
        for who in ("vstaff", "sysmgr", "staff"):
            for doctype in ("Member", "Donation Campaign"):
                for variant in ("named", "nameless"):
                    if doctype == "Donation Campaign" and who != "staff":
                        # Verenigingen Staff and a bare System Manager hold no Donation Campaign grant but the
                        # role-All if_owner read, i.e. they are the forger's position: refusing is correct
                        continue
                    with self.subTest(who=who, doctype=doctype, variant=variant):
                        self.assertEqual(self.out[f"unsaved.{who}.{doctype}.{variant}"], 200)

    def test_a_non_admin_with_a_custom_docperm_is_judged_per_requested_ptype(self):
        """Exercises `_holds_unrestricted_permission` on a NON-admin (review of 77f26d314). Both users hold a
        Custom DocPerm on Donation Campaign with full read; the first has write only with if_owner, the
        second full write. v1 run_doc_method asks read, v2 POST asks write. Mutants that reddened this:
        checking "read" instead of the requested ptype (v2 forged write -> 200) and always-False (the
        unrestricted holder 403)."""
        self.assertEqual(self.out["custom.ifowner_write.v1"], 200)
        self.assertEqual(self.out["custom.ifowner_write.v2"], 403)
        self.assertEqual(self.out["custom.unrestricted.v1"], 200)
        self.assertEqual(self.out["custom.unrestricted.v2"], 200)

    def test_an_unknown_name_is_refused_like_a_forbidden_write_for_a_reader_without_write(self):
        """Frappe >= 16.61 loads an unposted-__islocal v2 target by name and asks for `write` (POST). A caller
        with full read but only if_owner write gets 403 on a real row, so an unknown name must be 403 too, not
        the 404 that would tell them which ids exist. Discriminates a preflight that asks `read` instead."""
        self.assertEqual(self.out["custom.ifowner_write.unknown_v2"], self.out["custom.ifowner_write.v2"])
        self.assertEqual(self.out["custom.ifowner_write.unknown_v2"], 403)

    def test_a_plain_caller_forging_owner_on_an_unsaved_form_is_still_refused(self):
        """Control with a real attacker (Volunteer + Member roles, if_owner grants only)."""
        for doctype in ("Member", "Donation Campaign"):
            for variant in ("named", "nameless"):
                with self.subTest(doctype=doctype, variant=variant):
                    self.assertEqual(self.out[f"unsaved.attacker.{doctype}.{variant}"], 403)

    def test_a_user_without_member_write_cannot_attach_a_file_to_an_unsaved_member(self):
        """Negative for the attach flow: the narrowing must not open it to everyone."""
        email = f"nowrite-{frappe.generate_hash()[:8]}@test.invalid"
        user = self.create_test_user(email, roles=["Verenigingen Volunteer"]).name
        previous = frappe.session.user
        frappe.set_user(user)
        try:
            with self.assertRaises(frappe.PermissionError):
                frappe.get_doc(
                    {"doctype": "File", "file_name": f"{frappe.generate_hash(length=6)}.txt", "content": "x",
                     "is_private": 1, "attached_to_doctype": "Member",
                     "attached_to_name": f"new-member-{frappe.generate_hash(length=6)}"}
                ).insert()
        finally:
            frappe.set_user(previous)

    def test_a_non_string_cmd_does_not_crash_the_dispatch_check(self):
        """F3: form_dict is client-controlled; a list/int cmd must read as 'not run_doc_method'."""
        for cmd in (["run_doc_method"], 5, {"a": 1}):
            with self.subTest(cmd=cmd), self._dispatching_run_doc_method(cmd):
                self.assertFalse(_is_run_doc_method_dispatch())

    def test_the_permission_layer_refuses_a_forged_owner_on_all_four_doctypes(self):
        """Membership was already refused on develop (its hook demands the caller's own member link),
        so for it this is a control, not a red; the other three are red without the guard."""
        self._perm_layer()

    def _perm_layer(self):
        for doctype in ("Donation Campaign", "Member", "Membership", "Contribution Amendment Request"):
            with self.subTest(doctype=doctype):
                self.assertEqual(self.out["perm." + doctype], {"forged": False, "unknown": False})

    def test_the_real_owner_keeps_if_owner_access(self):
        """Control: a user whose OWN row it is still passes (a refuse-everything guard cannot)."""
        email = f"own-{frappe.generate_hash()[:8]}@test.invalid"
        user = self.create_test_user(email, roles=["Verenigingen Volunteer"]).name
        campaign = frappe.get_doc(
            {
                "doctype": "Donation Campaign",
                "campaign_name": f"Own {frappe.generate_hash()[:6]}",
                "campaign_type": "Other",
                "status": "Active",
                "start_date": frappe.utils.today(),
            }
        ).insert()
        self.track_doc("Donation Campaign", campaign.name)
        campaign.db_set("owner", user, update_modified=False)
        stored = frappe.get_doc({"doctype": "Donation Campaign", "name": campaign.name, "owner": user})
        self.assertTrue(frappe.has_permission("Donation Campaign", "read", doc=stored, user=user))
        self.assertTrue(frappe.has_permission("Donation Campaign", "read", doc=campaign.name, user=user))

    def test_a_member_can_still_create_their_own_amendment_request(self):
        """Control: `create` of a not-yet-stored doc (owner set by insert) is the legitimate case the
        guard must let through; Contribution Amendment Request grants create to Verenigingen Member
        with if_owner."""
        email = f"creator-{frappe.generate_hash()[:8]}@test.invalid"
        user = self.create_test_user(email, roles=["Verenigingen Member"]).name
        new = frappe.new_doc("Contribution Amendment Request")
        new.owner = user
        self.assertTrue(frappe.has_permission("Contribution Amendment Request", "create", doc=new, user=user))

    def test_an_unsaved_doc_owned_by_the_caller_is_refused_for_read_inside_run_doc_method(self):
        """Pins the deliberate change: inside a run_doc_method dispatch an unsaved doc claiming the
        caller as owner is False for any ptype but `create` (it was True, which is the forged-owner
        hole). Mutant: with the guard's `return` forced True this assertion reddens."""
        email = f"unsaved-{frappe.generate_hash()[:8]}@test.invalid"
        user = self.create_test_user(email, roles=["Verenigingen Volunteer"]).name
        new = frappe.new_doc("Donation Campaign")
        new.owner = user
        with self._dispatching_run_doc_method():
            self.assertFalse(frappe.has_permission("Donation Campaign", "read", doc=new, user=user))

    def test_the_run_doc_method_context_is_recognised_on_every_route(self):
        """Control for the context gate: v1 short and dotted cmd, and the v2 path, all count; an
        ordinary form_dict does not. A gate that never fires would leave the hole open."""
        for cmd in ("run_doc_method", "frappe.handler.run_doc_method"):
            with self.subTest(cmd=cmd), self._dispatching_run_doc_method(cmd):
                self.assertTrue(_is_run_doc_method_dispatch())
        with self._dispatching_run_doc_method("frappe.client.get"):
            self.assertFalse(_is_run_doc_method_dispatch())
        previous = getattr(frappe.local, "request", None)
        # Mock justified: request-context setup for the real _is_run_doc_method_dispatch; frappe.local.request is Tier 3 infra, nothing at the permission boundary is stubbed
        setattr(frappe.local, "request", Request(EnvironBuilder(path="/api/v2/method/run_doc_method").get_environ()))
        try:
            self.assertTrue(_is_run_doc_method_dispatch())
            for other in ("/api/v2/method/run_doc_method_x", "/x/run_doc_method/y"):
                with self.subTest(path=other):
                    # Mock justified: request-context setup for the real _is_run_doc_method_dispatch; frappe.local.request is Tier 3 infra, nothing at the permission boundary is stubbed
                    setattr(frappe.local, "request", Request(EnvironBuilder(path=other).get_environ()))
                    self.assertFalse(_is_run_doc_method_dispatch())
        finally:
            # Mock justified: request-context setup for the real _is_run_doc_method_dispatch; frappe.local.request is Tier 3 infra, nothing at the permission boundary is stubbed
            setattr(frappe.local, "request", previous)

    def test_attaching_a_file_to_a_not_yet_saved_member_is_allowed_for_staff(self):
        """Real flow (not a shortcut): the desk uploads to a Member form that is not saved yet; Frappe's
        File.validate runs `new_doc("Member").check_permission("write")` as the session user. The
        unsaved doc is owned by that user, which the guard once refused (the PR's merge-queue red in
        test_application_record_approval)."""
        email = f"attach-{frappe.generate_hash()[:8]}@test.invalid"
        user = self.create_test_user(email, roles=["Verenigingen Administrator"]).name
        previous = frappe.session.user
        frappe.set_user(user)
        try:
            file = frappe.get_doc(
                {"doctype": "File", "file_name": f"{frappe.generate_hash(length=6)}.txt", "content": "x",
                 "is_private": 1, "attached_to_doctype": "Member",
                 "attached_to_name": f"new-member-{frappe.generate_hash(length=6)}"}
            ).insert()
        finally:
            frappe.set_user(previous)
        self.track_doc("File", file.name)
        self.assertTrue(frappe.db.exists("File", file.name))
