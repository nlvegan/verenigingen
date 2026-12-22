"""An existing SEPA Mandate's collection fields cannot be edited by a direct write (#3699, #4266).

Before: a member could change the IBAN, mandate id, maximum amount and status of their OWN mandate
with ``frappe.client.set_value`` / ``frappe.client.save``, and a chapter board member holding only a
Basic seat could do the same for every member of the chapter. The IBAN is what the next direct-debit
batch collects from. Members change money fields only through the dedicated flows (#4266), and a
Basic seat is read-only (#1596).

Locked on an EXISTING mandate (INSERT is not covered here: it has its own consent guard): the
fields in ``MANDATE_MONEY_FIELDS``. Still allowed: staff, an Admin- or Financial-level seat of the
member's chapter (today's behaviour, unchanged), every service writer that declares itself, and
fields that collect nothing (``notes``, ``bank_name``).

Stand-ins, stated: mandates are inserted as Administrator (staff-entered, no consent record), which
is a fixture shortcut for the member-signing flow; the writer tests below drive the REAL service
code instead (``setup_sepa_direct_debit`` as the member, the manager's IBAN-change helpers, the
terminate-and-cancel helper). Board personas come from ``create_test_board_member`` (real
Volunteer, Chapter Board Member row, role profile).
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.services.payment import sepa_mandate_consent as consent_module
from verenigingen.services.payment.sepa_mandate_consent import MANDATE_MONEY_FIELDS, hash_consent_text
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.portal_self_service_mixin import PortalSelfServiceTestMixin

# generate_test_iban() returns the SAME iban on every call, so it cannot stand in for "a different
# IBAN": an edit to an equal value is no edit. Two fixed, valid, distinct ones.
IBAN_STORED = "NL02ABNA0123456789"
IBAN_FORGED = "NL91ABNA0417164300"


class TestSepaMandateDirectEdit3699(PortalSelfServiceTestMixin, EnhancedTestCase):
    # Personas are built lazily: each costs a Volunteer, a Chapter Board Member row, a User and a
    # role profile, and most tests need one or two of them.
    def setUp(self):
        super().setUp()
        self._made = {}
        self.chapter = self.create_test_chapter()
        self.member = self.create_test_member(birth_date="1990-01-01")
        self.member_user = self._link_member_to_user(self.member)
        self.add_member_to_test_chapter(self.member.name, self.chapter.name)
        self.mandate = self._insert_mandate_3699(self.member)

    def _persona_3699(self, key, factory):
        if key not in self._made:
            self._made[key] = factory()
        return self._made[key]

    def _seat_3699(self, level, chapter=None):
        chapter = chapter or self.chapter
        return self._persona_3699(
            (level, chapter.name),
            lambda: self.create_test_board_member(chapter.name, permissions_level=level),
        )

    @property
    def board_basic(self):
        return self._seat_3699("Basic")

    @property
    def board_admin(self):
        return self._seat_3699("Admin")

    @property
    def board_fin(self):
        return self._seat_3699("Financial")

    @property
    def board_elsewhere(self):
        return self._seat_3699("Admin", self._persona_3699("other_chapter", self.create_test_chapter))

    @property
    def foreign_member(self):
        return self._persona_3699("foreign", lambda: self.create_test_member(birth_date="1991-01-01"))

    @property
    def foreign_mandate(self):
        return self._persona_3699("foreign_mandate", lambda: self._insert_mandate_3699(self.foreign_member))

    @property
    def staff(self):
        return self._persona_3699(
            "staff",
            lambda: self.factory.create_user_with_roles(
                email=f"staff3699-{self.uid}@example.com", roles=["Verenigingen Staff"]
            ).name,
        )

    # ---- fixtures ----

    @staticmethod
    def _restore_admin_3699():
        frappe.set_user("Administrator")

    def _insert_mandate_3699(self, member, status="Active"):
        self._restore_admin_3699()
        doc = frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "mandate_id": f"T3699-{frappe.generate_hash(length=8)}",
                "member": member.name,
                "account_holder_name": member.full_name,
                "iban": IBAN_STORED,
                "sign_date": add_days(today(), -10),
                "status": status,
                "mandate_type": "RCUR",
                "scheme": "SEPA",
                "used_for_memberships": 1,
                "frequency": "Monthly",
            }
        )
        doc.insert()
        self.track_doc("SEPA Mandate", doc.name)
        return doc.name

    def _new_values_3699(self):
        """One valid new value per locked field (valid = staff can save it, proved below)."""
        return {
            "mandate_id": f"FORGED-{self.uid}",
            "status": "Suspended",
            "mandate_type": "OOFF",
            "scheme": "Non-SEPA",
            "account_holder_name": "Someone Else",
            "iban": IBAN_FORGED,
            "bic": "INGBNL2A",
            "sign_date": add_days(today(), -30),
            "first_collection_date": add_days(today(), 30),
            "expiry_date": add_days(today(), 400),
            "maximum_amount": 99999,
            "frequency": "Annual",
            "used_for_donations": 1,
            "used_for_other": 1,
            "cancellation_reason": "forged reason",
        }

    @staticmethod
    def _comparable_3699(value):
        """IBANs are stored with spaces, currency as float: compare what was meant."""
        if isinstance(value, str):
            return value.replace(" ", "")
        if isinstance(value, (int, float)):
            return float(value)
        return str(value)

    def _stored_3699(self, name, fieldname):
        return frappe.db.get_value("SEPA Mandate", name, fieldname)

    def _as_set_value(self, user, name, fieldname, value):
        try:
            with self._as_user(user):
                frappe.client.set_value("SEPA Mandate", name, fieldname, value)
        finally:
            self._restore_admin_3699()

    def _as_save_full(self, user, name, **changes):
        try:
            with self._as_user(user):
                doc = frappe.get_doc("SEPA Mandate", name).as_dict(no_nulls=False)
                doc.update(changes)
                frappe.client.save(doc)
        finally:
            self._restore_admin_3699()

    def _assert_refused_and_unchanged(self, user, name, who):
        for fieldname, value in self._new_values_3699().items():
            before = self._stored_3699(name, fieldname)
            with self.subTest(who=who, field=fieldname):
                with self.assertRaises(frappe.PermissionError):
                    self._as_set_value(user, name, fieldname, value)
                self.assertEqual(self._stored_3699(name, fieldname), before)

    # ---- premise: the values are valid, so the refusals below are the guard's ----

    def test_staff_can_save_every_value_used_below(self):
        """Control: the new values pass every other validation, so only the guard can refuse them."""
        for fieldname, value in self._new_values_3699().items():
            mandate = self._insert_mandate_3699(self.foreign_member)
            with self.subTest(field=fieldname):
                self._as_set_value(self.staff, mandate, fieldname, value)
                self.assertEqual(self._comparable_3699(self._stored_3699(mandate, fieldname)), self._comparable_3699(value))
            frappe.delete_doc("SEPA Mandate", mandate, force=True)

    def test_every_field_this_test_covers_is_in_the_locked_set(self):
        self.assertTrue(set(self._new_values_3699()) <= set(MANDATE_MONEY_FIELDS))

    # ---- the member ----

    def test_member_cannot_change_a_collection_field_of_their_own_mandate(self):
        self._assert_refused_and_unchanged(self.member_user.name, self.mandate, "member")

    def test_member_cannot_change_the_iban_through_client_save(self):
        before = self._stored_3699(self.mandate, "iban")
        with self.assertRaises(frappe.PermissionError):
            self._as_save_full(self.member_user.name, self.mandate, iban=IBAN_FORGED)
        self.assertEqual(self._stored_3699(self.mandate, "iban"), before)

    def test_member_cannot_self_activate_a_draft_mandate(self):
        """Draft -> Active is a legal transition for the system; for a member's direct write it is a
        self-activation with no consent record behind it."""
        draft = self._insert_mandate_3699(self.foreign_member, status="Draft")
        draft_user = self._link_member_to_user(self.foreign_member)
        with self.assertRaises(frappe.PermissionError):
            self._as_set_value(draft_user.name, draft, "status", "Active")
        self.assertEqual(self._stored_3699(draft, "status"), "Draft")

    def test_basic_seat_is_refused_on_the_Member_money_fields_too(self):
        """Control (audit): the same Basic seat is already refused on Member.iban, so the mandate
        was the odd one out."""
        before = frappe.db.get_value("Member", self.member.name, "iban")
        with self.assertRaises(frappe.PermissionError):
            with self._as_user(self.board_basic.user):
                frappe.client.set_value("Member", self.member.name, "iban", IBAN_FORGED)
        self._restore_admin_3699()
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "iban"), before)

    def test_member_cannot_reassign_the_mandate_to_another_member(self):
        with self.assertRaises(frappe.PermissionError):
            self._as_set_value(self.member_user.name, self.mandate, "member", self.foreign_member.name)
        self.assertEqual(self._stored_3699(self.mandate, "member"), self.member.name)

    def test_member_can_still_save_a_field_that_collects_nothing(self):
        """Control: the guard is not a blanket refusal of the member's own mandate."""
        self._as_set_value(self.member_user.name, self.mandate, "notes", "please call me")
        self.assertEqual(self._stored_3699(self.mandate, "notes"), "please call me")

    def test_member_unrelated_full_doc_save_of_an_unchanged_mandate_still_works(self):
        """The client posts the whole doc back; unchanged locked fields are not a change."""
        self._as_save_full(self.member_user.name, self.mandate, notes="saved with the whole doc")
        self.assertEqual(self._stored_3699(self.mandate, "notes"), "saved with the whole doc")

    def test_member_cannot_touch_a_foreign_mandate_at_all(self):
        """Control (existing behaviour): the doc-level scope still refuses a foreign mandate."""
        before = self._stored_3699(self.foreign_mandate, "iban")
        with self.assertRaises(frappe.PermissionError):
            self._as_set_value(self.member_user.name, self.foreign_mandate, "iban", IBAN_FORGED)
        self.assertEqual(self._stored_3699(self.foreign_mandate, "iban"), before)

    # ---- the board ----

    def test_basic_seat_cannot_change_a_collection_field_of_a_chapter_members_mandate(self):
        self._assert_refused_and_unchanged(self.board_basic.user, self.mandate, "basic seat")

    def test_basic_seat_cannot_write_a_mandate_at_doc_level(self):
        with self._as_user(self.board_basic.user):
            self.assertFalse(frappe.has_permission("SEPA Mandate", "write", doc=self.mandate))

    def test_basic_seat_can_still_read_a_chapter_members_mandate(self):
        """Control: the refusals above are about write; the seat still sees what it saw."""
        with self._as_user(self.board_basic.user):
            self.assertTrue(frappe.has_permission("SEPA Mandate", "read", doc=self.mandate))

    def test_basic_seat_cannot_change_the_iban_of_its_OWN_mandate(self):
        """A Basic seat holder is also a member: the seat's pass at the role level must not
        open the money fields of their own mandate either."""
        own = self._insert_mandate_3699(frappe.get_doc("Member", self.board_basic.member))
        before = self._stored_3699(own, "iban")
        with self.assertRaises(frappe.PermissionError):
            self._as_set_value(self.board_basic.user, own, "iban", IBAN_FORGED)
        self.assertEqual(self._stored_3699(own, "iban"), before)

    def test_admin_seat_keeps_direct_edit_of_a_chapter_members_mandate(self):
        """Not ruled (reported as an open question): today's behaviour for Admin seats stays."""
        new_iban = IBAN_FORGED
        self._as_set_value(self.board_admin.user, self.mandate, "iban", new_iban)
        self.assertEqual(self._comparable_3699(self._stored_3699(self.mandate, "iban")), self._comparable_3699(new_iban))

    def test_financial_seat_keeps_direct_edit_like_the_member_ruling(self):
        """#1596 (2026-12-03): Financial seats write alongside Admin; the Member hook uses the same set."""
        self._as_set_value(self.board_fin.user, self.mandate, "maximum_amount", 123)
        self.assertEqual(float(self._stored_3699(self.mandate, "maximum_amount")), 123.0)

    def test_admin_seat_of_another_chapter_is_refused(self):
        """Control: an Admin seat elsewhere is no seat here (the guard checks the member's chapter)."""
        before = self._stored_3699(self.mandate, "iban")
        with self.assertRaises(frappe.PermissionError):
            self._as_set_value(self.board_elsewhere.user, self.mandate, "iban", IBAN_FORGED)
        self.assertEqual(self._stored_3699(self.mandate, "iban"), before)

    def test_staff_edit_on_the_desk_still_works(self):
        new_iban = IBAN_FORGED
        self._as_set_value(self.staff, self.mandate, "iban", new_iban)
        self.assertEqual(self._comparable_3699(self._stored_3699(self.mandate, "iban")), self._comparable_3699(new_iban))

    # ---- legitimate writers, through their real flows ----

    def _as_member_sets_up_mandate_via_endpoint(self, user_name):
        from verenigingen.api.member import sepa_api

        text_hash = hash_consent_text(consent_module.get_mandate_consent_text())
        new_iban = IBAN_FORGED
        with self._as_user(user_name):
            result = sepa_api.setup_sepa_direct_debit(
                iban=new_iban, account_holder_name="Test Holder", consent=1, consent_text_hash=text_hash
            )
        self._restore_admin_3699()
        return result, new_iban

    def test_writer_member_self_service_replacement_cancels_the_old_mandate(self):
        """cancel_active_mandates: runs in the MEMBER's session and writes status/is_active/cancelled_*."""
        result, _iban = self._as_member_sets_up_mandate_via_endpoint(self.member_user.name)
        self.assertTrue(result.get("success"), msg=result)
        self.track_doc("SEPA Mandate", result["mandate_name"])
        self.assertEqual(self._stored_3699(self.mandate, "status"), "Cancelled")
        self.assertEqual(self._stored_3699(result["mandate_name"], "status"), "Active")

    def test_writer_iban_change_flow_deactivates_the_mandate_in_a_member_session(self):
        """SEPAMandateManager._deactivate_mandate_for_iban_change (the IBAN-change flow's mandate half)."""
        from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager

        manager = get_sepa_mandate_manager()
        with self._as_user(self.member_user.name):
            manager._deactivate_mandate_for_iban_change(self.mandate, "old", "new")
        self._restore_admin_3699()
        self.assertEqual(self._stored_3699(self.mandate, "status"), "Cancelled")

    def test_writer_account_name_sync_updates_the_holder_in_a_member_session(self):
        from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager

        manager = get_sepa_mandate_manager()
        with self._as_user(self.member_user.name):
            manager._update_mandate_account_name(self.mandate, "Renamed Holder")
        self._restore_admin_3699()
        self.assertEqual(self._stored_3699(self.mandate, "account_holder_name"), "Renamed Holder")

    def test_writer_termination_cancel_works_for_an_admin_seat(self):
        """cancel_sepa_mandate_safe (member termination), invoked by a non-staff Admin seat."""
        from verenigingen.services.termination.termination_integration import cancel_sepa_mandate_safe

        with self._as_user(self.board_admin.user):
            self.assertTrue(cancel_sepa_mandate_safe(self.mandate, "termination test"))
        self._restore_admin_3699()
        self.assertEqual(self._stored_3699(self.mandate, "status"), "Cancelled")

    def test_writer_termination_cancel_works_in_the_members_own_session(self):
        """A member ending their own membership can run the cancellation in their own session."""
        from verenigingen.services.termination.termination_integration import cancel_sepa_mandate_safe

        with self._as_user(self.member_user.name):
            cancel_sepa_mandate_safe(self.mandate, "voluntary termination test")
        self._restore_admin_3699()
        self.assertEqual(self._stored_3699(self.mandate, "status"), "Cancelled")

    def _create_weak_system_user_3699(self):
        """Point Settings.creation_user at a user with NO staff role (the member), for one test.

        save_as_system_user commits, so the setting is restored by an explicit, committing cleanup.
        """
        original = frappe.db.get_single_value("Verenigingen Settings", "creation_user")
        frappe.db.set_single_value("Verenigingen Settings", "creation_user", self.member_user.name)
        self.addCleanup(self._cleanup_creation_user_3699, original)

    @staticmethod
    def _cleanup_creation_user_3699(original):
        frappe.set_user("Administrator")
        frappe.db.set_single_value("Verenigingen Settings", "creation_user", original)
        frappe.db.commit()

    def test_writer_donation_orphan_compensation_works_under_a_system_user_without_staff_roles(self):
        """_cancel_orphan_mandate saves as the CONFIGURED system user; nothing says that user is staff."""
        from verenigingen.verenigingen_payments.utils.payment_gateways import SEPAGateway

        self._create_weak_system_user_3699()
        SEPAGateway._cancel_orphan_mandate(frappe._dict(name=self.mandate))
        self._restore_admin_3699()
        self.assertEqual(self._stored_3699(self.mandate, "status"), "Cancelled")

    def test_writer_legacy_create_and_activate_works_as_administrator(self):
        from verenigingen.api.member import sepa_api

        with self._as_user("Administrator"):
            result = sepa_api.create_and_link_mandate_enhanced(
                member=self.foreign_member.name,
                iban=IBAN_FORGED,
                account_holder_name="Staff Made",
            )
        self._restore_admin_3699()
        self.assertTrue(result.get("success"), msg=result)
        self.track_doc("SEPA Mandate", result["mandate_name"])
        self.assertEqual(self._stored_3699(result["mandate_name"], "status"), "Active")

    def test_writer_service_save_with_ignore_permissions_is_unaffected(self):
        """The IBAN-change / mandate services that already write with ignore_permissions keep working
        from ANY session, including a plain member's."""
        with self._as_user(self.member_user.name):
            doc = frappe.get_doc("SEPA Mandate", self.mandate)
            doc.iban = IBAN_FORGED
            doc.save(ignore_permissions=True)
        self._restore_admin_3699()
        self.assertEqual(self._comparable_3699(self._stored_3699(self.mandate, "iban")), self._comparable_3699(doc.iban))

    def test_writer_scheduled_expiry_style_save_as_administrator(self):
        """Background jobs run as Administrator: a date-driven status change is not a direct edit."""
        doc = frappe.get_doc("SEPA Mandate", self.mandate)
        doc.expiry_date = add_days(today(), 5)
        doc.save()
        self.assertEqual(str(self._stored_3699(self.mandate, "expiry_date")), str(add_days(today(), 5)))
