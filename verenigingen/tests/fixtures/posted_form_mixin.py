"""Drive a document's whitelisted method the way the desk form does.

The form posts its whole document to ``frappe.handler.run_doc_method``; Frappe builds the
document from that JSON and runs the method on it. ``_post`` is that entry point with a real
POST-shaped request, ``_payload`` is the stored row as the form would hold it, ready to have
posted values laid over it. Set ``POSTED_DT`` on the test class.
"""

import json

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request


class PostedFormMixin:
    POSTED_DT = None

    def _payload(self, docname, **posted):
        frappe.clear_document_cache(self.POSTED_DT, docname)
        with self.set_user("Administrator"):
            payload = json.loads(frappe.as_json(frappe.get_doc(self.POSTED_DT, docname).as_dict()))
        payload.update(posted)
        return payload

    def _post(self, user, method, docs, args=None):
        """frappe.handler.run_doc_method as a POSTed form; returns (result, exception).

        The documents the handler sends back to the form are left on ``self.posted_docs``.
        """
        form = frappe._dict(method=method, docs=json.dumps(docs))
        if args is not None:
            form["args"] = json.dumps(args)
        previous = (
            frappe.session.user,
            getattr(frappe.local, "form_dict", None),
            getattr(frappe.local, "request", None),
        )
        self.posted_docs = []
        try:
            frappe.set_user(user)
            frappe.local.request = Request(EnvironBuilder(method="POST", path="/").get_environ())  # Mock justified: request plumbing, not the permission boundary
            frappe.local.form_dict = form  # Mock justified: request plumbing, not the permission boundary
            frappe.local.response = frappe._dict(docs=[])  # Mock justified: request plumbing, not the permission boundary
            frappe.handler.execute_cmd("frappe.handler.run_doc_method")
            self.posted_docs = list(frappe.local.response.get("docs") or [])
            return frappe.local.response.get("message"), None
        except Exception as exc:
            return None, exc
        finally:
            frappe.set_user(previous[0])
            frappe.local.form_dict = previous[1]  # Mock justified: request plumbing, not the permission boundary
            frappe.local.request = previous[2]  # Mock justified: request plumbing, not the permission boundary
