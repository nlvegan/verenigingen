"""get_email_template must render the HTML source, not the sanitised ``response`` (#3537).

Email Template.response is a Text Editor field: on insert Frappe's sanitiser hoists a Jinja
``{% for %}`` out of its ``<tbody>``, so rendering ``response`` puts the rows outside the table
or raises ``'request' is undefined``. ``response_html`` (Code field) is intact, and is what
Frappe's own ``response_`` returns for use_html=1.
"""

import frappe
from jinja2 import Environment, meta

from verenigingen.api.email_template_manager import get_email_template
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.stock_email_templates import _load_fixture_rows

OVERDUE = "termination_overdue_notification"
OVERDUE_ROWS = [
    {"name": "TERM-A", "member_name": "Alice", "request_date": "2026-01-01", "days_overdue": 3},
    {"name": "TERM-B", "member_name": "Bob", "request_date": "2026-01-02", "days_overdue": 9},
]


class _Anything:
    """Stand-in for any context object: every attribute is another _Anything, text is its path."""

    def __init__(self, path):
        self._path = path

    def __getattr__(self, attr):
        return _Anything(f"{self._path}.{attr}")

    def __call__(self, *args, **kwargs):
        return _Anything(f"{self._path}()")

    def __str__(self):
        return f"<{self._path}>"

    def __len__(self):
        return 1

    def __bool__(self):
        return True

    def __iter__(self):
        return iter(())


def _context_for(source):
    """Every top-level variable the template reads, so no template trips on an undefined one."""
    names = meta.find_undeclared_variables(Environment().parse(source))
    context = {name: _Anything(name) for name in names}
    context["overdue_requests"] = OVERDUE_ROWS
    return context


def _install_shipped_row_3537(name, row):
    """Replace whatever row the site holds under ``name`` with the shipped one (uncommitted)."""
    if frappe.db.exists("Email Template", name):
        frappe.delete_doc("Email Template", name, force=True, ignore_permissions=True)
    doc = frappe.get_doc({k: v for k, v in row.items() if k != "modified"})
    doc.flags.ignore_links = True
    doc.insert()
    return frappe.get_doc("Email Template", name)


class TestEmailTemplateRenderSource3537(VereningingenTestCase):
    def _render_overdue(self):
        self.addCleanup(frappe.db.rollback)
        _install_shipped_row_3537(OVERDUE, _load_fixture_rows()[OVERDUE])
        return get_email_template(OVERDUE, {"overdue_requests": OVERDUE_ROWS})["message"]

    def test_loop_rows_render_inside_the_tbody(self):
        message = self._render_overdue()
        tbody = message.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
        for row in OVERDUE_ROWS:
            self.assertEqual(message.count(row["name"]), 1, message)
            self.assertIn(row["name"], tbody)
            self.assertIn(row["member_name"], tbody)
        self.assertEqual(tbody.count("<tr>"), len(OVERDUE_ROWS))

    def test_every_stock_template_renders_from_its_html_source(self):
        """Sweep: all shipped rows, rendered through get_email_template, equal a direct render of
        their response_html (the unsanitised source)."""
        # The SHIPPED row, not whatever the site holds: a module earlier in the shard can leave a
        # differently-seeded row under the same name (test_email_template_escaping_2351 leaves
        # create_default_email_templates' use_html=0 membership_application_rejected), and a
        # use_html=0 row correctly renders `response`, so comparing it to response_html is wrong (#3978).
        self.addCleanup(frappe.db.rollback)
        compared = []
        mismatched = []
        for name, row in _load_fixture_rows().items():
            doc = _install_shipped_row_3537(name, row)
            # Control: the row compared IS the shipped HTML row, so this sweep cannot pass or fail
            # on a substitute, and a shipped row that is not use_html=1 is reported, not skipped.
            self.assertEqual((doc.use_html, doc.response_html), (1, row["response_html"]), name)
            context = _context_for(doc.response_html)
            try:
                expected = frappe.render_template(doc.response_html, context)
            except Exception:
                # The stand-in context cannot satisfy a numeric format spec; such a row has no
                # reference render to compare against.
                continue
            got = get_email_template(name, context)["message"]
            if got != expected:
                mismatched.append(name)
            compared.append(name)
        self.assertEqual(mismatched, [], "rendered from the sanitised field instead of response_html")
        self.assertIn(OVERDUE, compared)
        self.assertGreater(len(compared), 15)

    def test_plain_text_template_still_renders(self):
        """Control: use_html=0 keeps rendering `response`."""
        name = f"t3537-plain-{frappe.generate_hash(length=6)}"
        frappe.get_doc(
            {
                "doctype": "Email Template",
                "name": name,
                "subject": "Hi {{ who }}",
                "use_html": 0,
                "response": "<p>Hello {{ who }}</p>",
            }
        ).insert()
        self.addCleanup(frappe.delete_doc, "Email Template", name, force=True)
        result = get_email_template(name, {"who": "Eve"})
        self.assertEqual(result["subject"], "Hi Eve")
        self.assertIn("Hello Eve", result["message"])

    def test_script_in_a_non_html_template_is_still_sanitised(self):
        """Control: untrusted rich-text input (use_html=0) still goes through the sanitiser."""
        name = f"t3537-script-{frappe.generate_hash(length=6)}"
        doc = frappe.get_doc(
            {
                "doctype": "Email Template",
                "name": name,
                "subject": "s",
                "use_html": 0,
                "response": "<p>ok {{ who }}</p><script>alert(1)</script>",
            }
        ).insert()
        self.addCleanup(frappe.delete_doc, "Email Template", name, force=True)
        self.assertNotIn("<script", doc.response.lower())
        message = get_email_template(name, {"who": "Eve"})["message"]
        self.assertNotIn("<script", message.lower())
        self.assertIn("ok Eve", message)
