"""#3493: a 1213/1205 while saving the secondary-email Contact must abort the merge.

``_add_secondary_emails`` logged every exception and returned, so ``execute_merge`` went on to
delete the source Member and commit. After a 1213 MariaDB has already rolled the whole
transaction back (the target's merged fields included); after a 1205 the unit of work is
half-applied. ``execute_merge``'s wrapper re-raises NON_RESUMABLE_DB_ERRORS (#561) but the
handler never let one through.

The fault is injected at the DRIVER (``frappe.db.execute_query`` raises a real OperationalError;
frappe's own dispatch converts 1213/1205 into QueryDeadlockError/QueryTimeoutError). A real
deadlock cannot be produced deterministically in one connection, so the injection is the
justified shortcut; it sits below the swallowing handler, which is the code under test.
It fires only on the first write to a Contact table while ``_add_secondary_emails`` is on the stack.
"""

import json
import traceback
from unittest.mock import patch

import frappe

import verenigingen.services.member_merge_service as member_merge_service_module
from verenigingen.tests.utils.base import VereningingenTestCase

MARKER = "injected for #3493"
FRAME = "_add_secondary_emails"


def _fault_on_contact_write(hits, make_error):
    real = frappe.db.execute_query

    def is_contact_write(query):
        text = str(query).lstrip()
        return text[:6].upper() in ("UPDATE", "INSERT") and "`tabContact" in text

    def execute_query(query, values=None):
        names = [f.name for f in traceback.extract_stack()]
        if not hits and FRAME in names and "log_error" not in names and is_contact_write(query):
            hits.append(1)
            raise make_error()
        return real(query, values)

    return patch.object(frappe.db, "execute_query", execute_query)


class TestMergeSecondaryEmailLock3493(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        suffix = frappe.generate_hash(length=6)
        self.source = self.create_test_member(
            first_name="Src", last_name="Mail", email=f"src.mail.{suffix}@test.invalid"
        )
        self.target = self.create_test_member(
            first_name="Tgt", last_name="Mail", email=f"tgt.mail.{suffix}@test.invalid"
        )
        self.target_email = self.target.email
        contact = frappe.get_doc(
            {
                "doctype": "Contact",
                "first_name": "Tgt",
                "last_name": "Mail",
                "email_ids": [{"email_id": f"contact.{suffix}@test.invalid", "is_primary": 1}],
            }
        ).insert(ignore_permissions=True)
        self.track_doc("Contact", contact.name)
        self.contact = contact
        frappe.db.set_value("Member", self.target.name, "contact", contact.name)

    def _merge(self):
        # email from source: the target's old email becomes a secondary Contact email.
        return member_merge_service_module.execute_merge(
            self.source.name, self.target.name, json.dumps({"email": "source"})
        )

    def _contact_emails(self):
        return {r.email_id for r in frappe.get_doc("Contact", self.contact.name).email_ids}

    def _lock_error(self, errno):
        return frappe.db.OperationalError(errno, f"{MARKER} {errno}")

    def _drive_service(self, make_error):
        """Call the service (not the wrapper) so the abort is visible as an exception."""
        hits = []
        savepoint = f"test3893_{frappe.generate_hash(length=8)}"
        frappe.db.savepoint(savepoint)
        with _fault_on_contact_write(hits, make_error):
            with self.assertRaises(frappe.ValidationError) as ctx:
                member_merge_service_module.MemberMergeService().execute_merge(
                    self.source.name, self.target.name, {"email": "source"}
                )
        self.assertTrue(hits, "the injected fault never fired inside _add_secondary_emails")
        frappe.db.rollback(save_point=savepoint)  # a commit would have destroyed it (1305)
        self.assertTrue(frappe.db.exists("Member", self.source.name), "source Member was deleted")
        self.assertEqual(frappe.db.get_value("Member", self.target.name, "email"), self.target_email)
        return ctx.exception

    def _drive(self, errno, expected):
        hits = []
        savepoint = f"test3493_{frappe.generate_hash(length=8)}"
        frappe.db.savepoint(savepoint)
        with _fault_on_contact_write(hits, lambda: self._lock_error(errno)):
            with self.assertRaises(expected):
                self._merge()
        self.assertTrue(hits, "the injected fault never fired inside _add_secondary_emails")
        # What the request layer does with an uncaught exception. Rolling back to OUR savepoint
        # also proves no commit happened: a commit would have destroyed it (1305).
        frappe.db.rollback(save_point=savepoint)
        self.assertTrue(frappe.db.exists("Member", self.source.name), "source Member was deleted")
        self.assertEqual(frappe.db.get_value("Member", self.target.name, "email"), self.target_email)

    def test_1213_in_secondary_email_save_aborts_the_merge(self):
        self._drive(1213, frappe.QueryDeadlockError)

    def test_1205_in_secondary_email_save_aborts_the_merge(self):
        self._drive(1205, frappe.QueryTimeoutError)

    def test_unfaulted_merge_adds_the_secondary_email(self):
        # gives the controls below a real row: without a fault the email IS added
        result = self._merge()
        self.assertTrue(result["success"], result)
        self.assertIn(self.target_email, self._contact_emails())

    def test_ordinary_db_error_in_secondary_email_save_aborts_the_merge(self):
        # #3893 (maintainer ruling 2026-12-05): a failed email copy stops the merge, for ANY reason
        self._drive_service(lambda: self._lock_error(2013))

    def test_validation_error_in_secondary_email_save_aborts_the_merge(self):
        self._drive_service(lambda: frappe.ValidationError(MARKER))

    def test_the_abort_names_the_contact_and_the_email(self):
        exc = self._drive_service(lambda: frappe.ValidationError(MARKER))
        self.assertIn(self.contact.name, str(exc))
        self.assertIn(self.target_email, str(exc))

    def test_whitelisted_endpoint_reports_the_failure_and_changes_nothing(self):
        hits = []
        with _fault_on_contact_write(hits, lambda: frappe.ValidationError(MARKER)):
            result = self._merge()  # module-level wrapper: returns a fail dict, never throws
        self.assertTrue(hits, "the injected fault never fired")
        self.assertFalse(result["success"], result)
        self.assertTrue(frappe.db.exists("Member", self.source.name), "source Member was deleted")
        self.assertEqual(frappe.db.get_value("Member", self.target.name, "email"), self.target_email)
