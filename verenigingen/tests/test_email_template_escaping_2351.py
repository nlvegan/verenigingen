"""Typed values in the SEEDED Email Templates are HTML-escaped (#2351, template-side sibling of #2307).

Frappe's ``render_template`` does not autoescape (measured: ``{{ x }}`` of ``<i>x</i>`` stays a live
tag), so every typed value needs ``|e`` in the template source. Each test seeds the template through
the REAL seeder (``create_comprehensive_email_templates`` / ``create_default_email_templates`` /
``create_application_email_templates``) and renders it through the exact two calls
``EmailService.send_templated_email`` makes (``_get_template`` then ``_render_template``).

Reachability, stated plainly: for the rejection templates this is defence in depth, not a reachable
fix. ``first_name`` markup is refused at submit for the Full Form (``application_validators.py:150``)
and ``reason`` already arrives HTML-escaped from ``reject_application``; that double escaping is issue
2391 and is fixed there on the input side, so escaping once at render is the intended end state. The
reachable value is ``donor_name`` (donor names are not refused), but live donation rows on existing
sites come from the already-escaped fixture; bare rows of the create-if-missing seeders stay bare
(#1984, no overwrite added).

Declared shortcuts: the render is called directly rather than through a full sender (the senders'
own context building is unchanged); the seeders' ``frappe.db.commit`` is patched out, but that does NOT
make the rows disappear: the class tracks no document, so the harness never rolls back and a later
commit made the replaced rows permanent (#3978). ``setUp`` therefore snapshots ``tabEmail Template`` and a
cleanup puts every row back exactly as it was.

Run:
    bench --site test_site_8 run-tests --app verenigingen --module verenigingen.tests.test_email_template_escaping_2351
"""

from unittest.mock import patch

import frappe

from verenigingen.services.communication.email_service import get_email_service
from verenigingen.tests.utils.base import VereningingenTestCase

RAW = '<i>x</i> & "y"'
ESCAPED = "&lt;i&gt;x&lt;/i&gt; &amp; &#34;y&#34;"


# ``enabled`` is not compared: Frappe v16's Email Template has no such field.
CHECKED_FIELDS_3978 = ("use_html", "response", "response_html", "subject", "reference_doctype", "modified")


def _template_table_3978():
    return {
        row.name: tuple(str(row.get(f)) for f in CHECKED_FIELDS_3978)
        for row in frappe.get_all("Email Template", fields=["name", *CHECKED_FIELDS_3978], limit_page_length=0)
    }


class TestSeededTemplateEscaping(VereningingenTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        before = _template_table_3978()
        # Registered after the base class's own class cleanups, so it runs BEFORE them (LIFO) and after
        # every per-test restore: it sees what the module leaves behind, not what a rollback hid.
        cls.addClassCleanup(cls._assert_table_unchanged_3978, before)

    @staticmethod
    def _assert_table_unchanged_3978(before):
        after = _template_table_3978()
        changed = sorted(n for n in before if before[n] != after.get(n))
        added = sorted(set(after) - set(before))
        if changed or added:
            raise AssertionError(f"Email Template rows left changed {changed} or added {added} (#3978)")

    def test_restore_drops_rows_added_and_brings_back_deleted_ones(self):
        """Control for the restore itself: a row added and a stock row deleted inside the test
        must both be undone by the cleanup (the class-end check fails if either is not)."""
        self._seed_comprehensive(["expense_approved"])
        frappe.delete_doc("Email Template", "expense_approved", force=True, ignore_permissions=True)
        frappe.get_doc(
            {"doctype": "Email Template", "name": "zz_added_3978", "subject": "s", "response": "r"}
        ).insert(ignore_permissions=True)
        self.assertTrue(frappe.db.exists("Email Template", "zz_added_3978"))
        self.assertFalse(frappe.db.exists("Email Template", "expense_approved"))

    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.set_user, frappe.session.user)
        frappe.set_user("Administrator")
        self.addCleanup(self._restore_templates_3978, self._snapshot_templates_3978())

    def _snapshot_templates_3978(self):
        return {
            name: frappe.get_doc("Email Template", name).as_dict()
            for name in frappe.get_all("Email Template", pluck="name", limit_page_length=0)
        }

    def _restore_templates_3978(self, snapshot):
        """Put ``tabEmail Template`` back to ``snapshot``: drop added rows, re-create replaced or
        deleted ones with their original ``creation``/``modified``. Not committed: the transaction ends
        in the pre-test state, so a later commit or rollback both leave the site as it was."""
        for name in frappe.get_all("Email Template", pluck="name", limit_page_length=0):
            if name not in snapshot:
                frappe.delete_doc("Email Template", name, force=True, ignore_permissions=True)
        for name, row in snapshot.items():
            current = frappe.db.get_value("Email Template", name, "modified")
            if current == row.modified:
                continue
            if current:
                frappe.delete_doc("Email Template", name, force=True, ignore_permissions=True)
            # db_insert, not insert(): insert() re-sanitizes the Text Editor ``response`` (e.g.
            # ``font-family: Arial`` -> ``font-family:Arial``), so the "restored" row differed from the
            # snapshot. db_insert writes the snapshot's values, creation and modified as they were.
            frappe.get_doc(row.copy()).db_insert()

    def _seed(self, seeder, names):
        for name in names:
            if frappe.db.exists("Email Template", name):
                frappe.delete_doc("Email Template", name, force=True, ignore_permissions=True)
        with patch.object(frappe.db, "commit"):
            seeder()
        for name in names:
            self.assertTrue(frappe.db.exists("Email Template", name), f"{name} was not seeded")

    def _render(self, name, context):
        service = get_email_service()
        service.template_cache.clear() if hasattr(service.template_cache, "clear") else None
        template = service._get_template(name)
        return service._render_template(template, context)["content"]

    def _assert_escaped(self, body, *needles):
        self.assertNotIn("<i>x</i>", body)
        self.assertNotIn('& "y"', body)
        self.assertIn(ESCAPED, body)
        for n in needles:
            self.assertIn(n, body)

    def _seed_comprehensive(self, names):
        from verenigingen.api.email_template_manager import create_comprehensive_email_templates

        self._seed(create_comprehensive_email_templates, names)

    def test_expense_approval_request_escapes_description_and_names(self):
        self._seed_comprehensive(["expense_approval_request"])
        body = self._render(
            "expense_approval_request",
            {
                "expense": frappe._dict(name="EXP-1", description=RAW),
                "volunteer_name": RAW,
                "category_name": RAW,
                "organization_name": RAW,
                "approver_name": RAW,
                "company": "Co",
                "required_level": "Manager",
                "formatted_amount": "10.00",
                "formatted_date": "2026-01-01",
                "approval_url": "http://x/a?b=1&c=2",
                "dashboard_url": "http://x/d",
            },
        )
        self._assert_escaped(body)
        # The live wording carries three typed values: description, volunteer and approver.
        self.assertGreaterEqual(body.count(ESCAPED), 3)

    def test_expense_approved_and_rejected_escape_typed_values(self):
        self._seed_comprehensive(["expense_approved", "expense_rejected"])
        ctx = {
            "expense": frappe._dict(name="EXP-1", description=RAW),
            "volunteer_name": RAW,
            "approved_by_name": RAW,
            "rejected_by_name": RAW,
            "rejection_reason": RAW,
            "company": "Co",
            "formatted_amount": "10.00",
            "approved_on": "2026-01-01",
        }
        approved = self._render("expense_approved", ctx)
        rejected = self._render("expense_rejected", ctx)
        self._assert_escaped(approved)
        self.assertGreaterEqual(approved.count(ESCAPED), 3)
        self._assert_escaped(rejected)
        self.assertGreaterEqual(rejected.count(ESCAPED), 4)

    def test_donation_templates_escape_donor_notes_and_reference(self):
        self._seed_comprehensive(["donation_confirmation", "donation_payment_confirmation"])
        ctx = {
            "donation_id": "D-1",
            "donation_amount": "1.00",
            "donation_date": "d",
            "donation_status": "s",
            "earmarking": RAW,
            "donation_notes": RAW,
            "donor_name": RAW,
            "organization_name": "Org",
            "organization_email": "o@x.nl",
            "payment_date": "d",
            "payment_method": "m",
            "payment_reference": RAW,
        }
        confirmation = self._render("donation_confirmation", ctx)
        self._assert_escaped(confirmation)
        self.assertGreaterEqual(confirmation.count(ESCAPED), 3)
        payment = self._render("donation_payment_confirmation", ctx)
        self._assert_escaped(payment)
        self.assertGreaterEqual(payment.count(ESCAPED), 3)

    def test_anbi_receipt_and_contact_request_escape_typed_values(self):
        self._seed_comprehensive(["anbi_tax_receipt", "member_contact_request_received"])
        receipt = self._render(
            "anbi_tax_receipt",
            {
                "donor_name": RAW,
                "receipt_number": "R",
                "anbi_number": "A",
                "tax_year": 2026,
                "organization_name": "Org",
                "doc": frappe._dict(amount=1),
            },
        )
        self._assert_escaped(receipt)
        contact = self._render(
            "member_contact_request_received",
            {
                "doc": frappe._dict(name="C-1", message=RAW, request_category="c", priority="p"),
                "contact_name": RAW,
                "submission_date": "d",
                "organization_name": "Org",
            },
        )
        self._assert_escaped(contact)
        self.assertGreaterEqual(contact.count(ESCAPED), 2)

    def test_overdue_termination_rows_escape_typed_values_and_keep_own_markup(self):
        """The rows come from a loop in the template: typed values are escaped, while the
        template's own table markup stays markup (control)."""
        self._seed_comprehensive(["termination_overdue_notification"])
        body = self._render(
            "termination_overdue_notification",
            {
                "overdue_requests": [
                    frappe._dict(name="T-1", member_name=RAW, request_date="d", days_overdue=3)
                ]
            },
        )
        self.assertNotIn("<i>x</i>", body)
        self.assertIn(ESCAPED, body)
        self.assertIn("<td", body)
        self.assertIn("T-1", body)

    def test_rejection_templates_escape_reason_and_names(self):
        from verenigingen.api.membership_email_templates import create_default_email_templates

        names = [
            "membership_application_rejected",
            "membership_rejection_incomplete",
            "membership_rejection_ineligible",
            "membership_rejection_duplicate",
        ]
        self._seed(create_default_email_templates, names)
        for name in names:
            body = self._render(
                name,
                {
                    "reason": RAW,
                    "first_name": RAW,
                    "member_name": RAW,
                    "application_id": "A-1",
                    "company": "Co",
                },
            )
            with self.subTest(template=name):
                self._assert_escaped(body)
                self.assertGreaterEqual(body.count(ESCAPED), 2)

    def test_setup_templates_escape_typed_values(self):
        from verenigingen.setup import create_application_email_templates

        names = ["volunteer_welcome", "membership_welcome", "membership_payment_failed"]
        self._seed(create_application_email_templates, names)
        volunteer = self._render(
            "volunteer_welcome",
            {
                "volunteer": frappe._dict(
                    volunteer_name=RAW,
                    commitment_level="c",
                    experience_level="e",
                    email=RAW,
                    interests=[frappe._dict(interest_area=RAW)],
                )
            },
        )
        self._assert_escaped(volunteer)
        self.assertGreaterEqual(volunteer.count(ESCAPED), 3)
        member = frappe._dict(first_name=RAW, name="M-1", current_chapter=RAW)
        welcome = self._render(
            "membership_welcome",
            {
                "member": member,
                "membership_type": frappe._dict(membership_type_name="T"),
                "membership": frappe._dict(start_date="2026-01-01", renewal_date="2027-01-01"),
                "company": frappe.defaults.get_global_default("company"),
                "member_portal_url": "http://x",
                "login_url": "http://x",
            },
        )
        self._assert_escaped(welcome)
        self.assertGreaterEqual(welcome.count(ESCAPED), 2)
        failed = self._render("membership_payment_failed", {"member": member, "retry_url": "http://x"})
        self._assert_escaped(failed)
