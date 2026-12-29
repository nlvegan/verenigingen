"""#4736: SafeMemberOptimizer ran about 20 queries on every Member save and nothing used the result.

It is gone. These tests keep its queries out and pin what it looked responsible for, which Frappe
does itself: filling ``fetch_from`` fields and refusing broken links.
"""

import traceback
from unittest.mock import patch

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.utils import getdate

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

STALE_DATE = "2020-01-01"


def _queries_with_callers(fn):
    """Run ``fn``; return ``(query, names of the functions on the stack)`` for each query."""
    seen = []
    real_sql = frappe.db.__class__.sql

    def _sql(db, *args, **kwargs):
        out = real_sql(db, *args, **kwargs)
        callers = {frame.f_code.co_name for frame, _ in traceback.walk_stack(None)}
        seen.append((str(db.last_query), callers))
        return out

    with patch.object(frappe.db.__class__, "sql", _sql):
        fn()
    return seen


class TestMemberSaveQueries4736(EnhancedTestCase):
    def test_saving_an_unchanged_member_adds_no_queries_of_our_own_before_the_save(self):
        member = self.create_test_member(first_name="Queries")
        frappe.get_doc("Member", member.name).save()  # warm the meta cache

        doc = frappe.get_doc("Member", member.name)
        seen = _queries_with_callers(doc.save)

        # Control: the recorder sees the save, and the before_save step ran.
        self.assertTrue([q for q, _ in seen if q.lower().startswith("update `tabmember`")])
        with patch.object(type(doc), "_should_update_chapter_display", lambda _: bool(frappe.db.sql("select 1"))):
            control = _queries_with_callers(frappe.get_doc("Member", member.name).save)
        self.assertTrue([q for q, callers in control if "execute_before_save" in callers])

        self.assertEqual([q for q, callers in seen if "execute_before_save" in callers], [])
        # The same lookups must not come back from another step of the save either.
        self.assertEqual([q for q, _ in seen if "from `tabdoctype`" in q.lower()], [])


class TestMemberSaveStoredFields4736(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        member = self.create_test_member(first_name="Stored")
        self.membership = self.create_test_membership(member.name)
        self.member_name = member.name
        self.schedule = frappe.db.get_value("Member", member.name, "current_dues_schedule")
        self.due = frappe.db.get_value("Membership Dues Schedule", self.schedule, "next_invoice_date")
        self.assertTrue(self.schedule and self.due and getdate(self.due) != getdate(STALE_DATE))

    def _stored(self, name, *fields):
        return frappe.db.get_value("Member", name, fields, as_dict=True)

    def test_existing_member_keeps_links_and_status_and_gets_fetched_values(self):
        doc = frappe.get_doc("Member", self.member_name)
        doc.update({"status": "Suspended", "reviewed_by": "Administrator", "next_invoice_date": STALE_DATE})
        doc.save()

        stored = self._stored(
            doc.name, "status", "reviewed_by", "current_dues_schedule", "next_invoice_date", "current_membership_type"
        )
        self.assertEqual(stored.status, "Suspended")
        self.assertEqual(stored.reviewed_by, "Administrator")
        self.assertEqual(stored.current_dues_schedule, self.schedule)
        self.assertEqual(getdate(stored.next_invoice_date), getdate(self.due))
        self.assertEqual(stored.current_membership_type, self.membership.membership_type)

    def test_new_member_keeps_links_and_status_and_gets_fetched_values(self):
        new = self.create_test_member(
            first_name="StoredNew",
            status="Active",
            reviewed_by="Administrator",
            current_dues_schedule=self.schedule,
            next_invoice_date=STALE_DATE,
        )

        stored = self._stored(new.name, "status", "reviewed_by", "current_dues_schedule", "next_invoice_date")
        self.assertEqual(stored.status, "Active")
        self.assertEqual(stored.reviewed_by, "Administrator")
        self.assertEqual(stored.current_dues_schedule, self.schedule)
        self.assertEqual(getdate(stored.next_invoice_date), getdate(self.due))

    def test_a_broken_link_is_refused_on_new_and_existing_members(self):
        doc = frappe.get_doc("Member", self.member_name)
        doc.referral_source = "No Such Source 4736"
        with self.assertRaisesRegex(frappe.LinkValidationError, "No Such Source 4736"):
            doc.save()
        self.assertFalse(self._stored(self.member_name, "referral_source").referral_source)

        # Not through the factory: it replaces the exception type.
        new = frappe.copy_doc(doc)
        new.update({"email": "broken-new-4736@example.com", "referral_source": "No Such Source 4736"})
        with self.assertRaisesRegex(frappe.LinkValidationError, "No Such Source 4736"):
            new.insert()


class TestCustomisedFetchFields4736(EnhancedTestCase):
    """A site can set "Fetch From" on a Link field of Member; the optimizer had its own version of that."""

    def _customise(self, **properties):
        self.addCleanup(frappe.clear_cache, doctype="Member")
        for prop, value in properties.items():
            make_property_setter(
                "Member",
                "reviewed_by",
                prop,
                value,
                "Check" if prop == "fetch_if_empty" else "Small Text",
                validate_fields_for_doctype=False,
            )
        frappe.clear_cache(doctype="Member")

    def _save_member(self, reviewed_by):
        member = self.create_test_member(first_name="Fetch")
        # reviewed_by is fetched from the owner of this user.
        user = self.create_test_user(f"fetch-4736-{frappe.generate_hash(length=8)}@example.com")
        frappe.db.set_value("User", user.name, "owner", "Guest", update_modified=False)
        doc = frappe.get_doc("Member", member.name)
        doc.update({"fee_override_by": user.name, "reviewed_by": reviewed_by})
        doc.save()
        return frappe.db.get_value("Member", member.name, "reviewed_by")

    def test_frappe_fills_a_customised_fetch_field(self):
        self._customise(fetch_from="fee_override_by.owner")
        self.assertEqual(self._save_member(reviewed_by=None), "Guest")

    def test_fetch_if_empty_keeps_the_value_that_was_entered(self):
        self._customise(fetch_from="fee_override_by.owner", fetch_if_empty="1")
        self.assertEqual(self._save_member(reviewed_by="Administrator"), "Administrator")
