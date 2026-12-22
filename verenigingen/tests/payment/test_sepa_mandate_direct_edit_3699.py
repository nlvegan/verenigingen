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
from frappe.utils import add_days, cstr, today

from verenigingen.services.payment import sepa_mandate_consent as consent_module
from verenigingen.services.payment.sepa_mandate_consent import (
    MANDATE_MONEY_FIELDS,
    enforce_money_field_authority,
    hash_consent_text,
)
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
        return self._seat_3699("Admin", self.chapter_b)

    @property
    def chapter_b(self):
        return self._persona_3699("other_chapter", self.create_test_chapter)

    @property
    def member_b(self):
        """A member of chapter B (not of the chapter the main seats sit on)."""

        def make():
            member = self.create_test_member(birth_date="1992-01-01")
            self.add_member_to_test_chapter(member.name, self.chapter_b.name)
            return member

        return self._persona_3699("member_b", make)

    @property
    def member_a2(self):
        """A second member of the main chapter with NO mandate, so a mutant that lets the re-pointing
        through reaches the end of the save instead of tripping the one-active-mandate rule."""

        def make():
            member = self.create_test_member(birth_date="1993-01-01")
            self.add_member_to_test_chapter(member.name, self.chapter.name)
            return member

        return self._persona_3699("member_a2", make)

    @property
    def mandate_b(self):
        return self._persona_3699("mandate_b", lambda: self._insert_mandate_3699(self.member_b))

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

    def test_member_cannot_change_a_collection_field_through_client_save(self):
        """The whole-document route (frappe.client.save, REST PUT, desk save), not only set_value."""
        values = {
            "iban": IBAN_FORGED,
            "mandate_id": f"FORGED-{self.uid}",
            "status": "Suspended",
            "maximum_amount": 99999,
            "member": self.foreign_member.name,
        }
        for fieldname, value in values.items():
            before = self._stored_3699(self.mandate, fieldname)
            with self.subTest(field=fieldname):
                with self.assertRaises(frappe.PermissionError):
                    self._as_save_full(self.member_user.name, self.mandate, **{fieldname: value})
                self.assertEqual(self._stored_3699(self.mandate, fieldname), before)

    def test_member_cannot_smuggle_a_waiver_in_the_posted_document(self):
        """A client controls the keys of the dict it posts. None of them may act as a waiver."""
        before = self._stored_3699(self.mandate, "iban")
        smuggled = {
            "iban": IBAN_FORGED,
            "flags": {"sepa_lifecycle_write": True, "ignore_permissions": True},
            "__flags": {"sepa_lifecycle_write": True, "ignore_permissions": True},
            "sepa_lifecycle_write": 1,
            "ignore_permissions": 1,
        }
        with self.assertRaises(frappe.PermissionError):
            self._as_save_full(self.member_user.name, self.mandate, **smuggled)
        self.assertEqual(self._stored_3699(self.mandate, "iban"), before)

    def test_member_noop_save_with_string_values_is_not_refused(self):
        """A client posts strings; Frappe casts them after validate starts. Nothing changes here, so
        nothing may be refused (is_active "1", "" for an empty date/text, "0.0" currency, an IBAN
        without its spaces and in lower case)."""
        self._as_save_full(
            self.member_user.name,
            self.mandate,
            notes="saved with string values",
            is_active="1",
            maximum_amount="0.0",
            cancelled_date="",
            cancellation_reason="",
            first_collection_date="",
            iban=IBAN_STORED.lower(),
        )
        self.assertEqual(self._stored_3699(self.mandate, "notes"), "saved with string values")

    def test_member_different_value_in_another_representation_is_still_refused(self):
        for fieldname, value in {
            "is_active": "0",
            "maximum_amount": "99999.0",
            "iban": IBAN_FORGED.lower(),
            "expiry_date": str(add_days(today(), 400)),
            "cancellation_reason": " forged ",
        }.items():
            before = self._stored_3699(self.mandate, fieldname)
            with self.subTest(field=fieldname):
                with self.assertRaises(frappe.PermissionError):
                    self._as_save_full(self.member_user.name, self.mandate, **{fieldname: value})
                self.assertEqual(self._stored_3699(self.mandate, fieldname), before)

    def _raw_3699(self, name, fieldname):
        """The stored value read with raw SQL, so no controller or ORM cast can hide a change."""
        return frappe.db.sql(f"select `{fieldname}` from `tabSEPA Mandate` where name=%s", name)[0][0]

    def _assert_member_edit_refused_3699(self, fieldname, value):
        before = self._raw_3699(self.mandate, fieldname)
        with self.assertRaises(frappe.PermissionError):
            self._as_save_full(self.member_user.name, self.mandate, **{fieldname: value})
        self.assertEqual(self._raw_3699(self.mandate, fieldname), before)

    def test_member_text_field_edit_that_only_adds_whitespace_or_case_is_refused(self):
        """Round 3: the guard judged these 'unchanged' (it stripped and upper-cased both sides) and
        the RAW new value was stored. A save is 'unchanged' only if what is STORED stays the same.
        bic and account_holder_name are given a stored value first: an empty stored value would make
        any non-empty value a plain change and prove nothing about the normaliser."""
        self._restore_admin_3699()
        frappe.db.set_value("SEPA Mandate", self.mandate, {"bic": "INGBNL2A", "account_holder_name": "Holder A"})
        mandate_id = self._raw_3699(self.mandate, "mandate_id")
        cases = {
            "mandate_id": [mandate_id + " ", " " + mandate_id, mandate_id + "\n", mandate_id.lower()],
            "bic": ["ingbnl2a", "INGBNL2A ", "INGB NL2A", " INGBNL2A"],
            "account_holder_name": [" Holder A", "Holder A ", "holder a"],
        }
        for fieldname, values in cases.items():
            for value in values:
                with self.subTest(field=fieldname, value=value):
                    self._assert_member_edit_refused_3699(fieldname, value)

    def test_member_selects_and_link_edit_in_whitespace_or_case_is_refused_or_unchanged(self):
        """Pin the fields the reviewer saw refused: member, status, scheme, mandate_type, frequency."""
        cases = {
            "member": [self.member.name + " ", self.member.name.lower() + "x"],
            "status": ["active", "Active ", " Active"],
            "scheme": ["sepa", "SEPA "],
            "mandate_type": ["rcur", "RCUR "],
            "frequency": ["monthly", "Monthly "],
        }
        for fieldname, values in cases.items():
            for value in values:
                before = self._raw_3699(self.mandate, fieldname)
                with self.subTest(field=fieldname, value=value):
                    try:
                        self._as_save_full(self.member_user.name, self.mandate, **{fieldname: value})
                    except frappe.exceptions.PermissionError:
                        pass  # refused
                    except frappe.exceptions.ValidationError:
                        pass  # refused by another gate (Select/Link validation): also not stored
                    self.assertEqual(self._raw_3699(self.mandate, fieldname), before)

    def test_every_locked_field_has_a_representation_variant_that_is_refused_or_stored_unchanged(self):
        """The class sweep: one representation-only variant per MANDATE_MONEY_FIELDS entry. Each must
        either be refused or leave the stored value (raw SQL) exactly as it was."""
        mandate = frappe.db.get_value("SEPA Mandate", self.mandate, MANDATE_MONEY_FIELDS, as_dict=True)
        variants = {
            "member": mandate.member + " ",
            "mandate_id": mandate.mandate_id + " ",
            "status": "Active ",
            "is_active": "1.0",
            "mandate_type": "RCUR ",
            "scheme": "SEPA ",
            "account_holder_name": mandate.account_holder_name + " ",
            "iban": IBAN_STORED.lower(),
            "bic": cstr(mandate.bic).lower(),
            "sign_date": str(mandate.sign_date),
            "first_collection_date": "",
            "expiry_date": "",
            "cancelled_date": "",
            "cancellation_reason": " ",
            "maximum_amount": "0.004",
            "frequency": "Monthly ",
            "used_for_memberships": "1",
            "used_for_donations": "0",
            "used_for_other": "0",
        }
        self.assertEqual(set(variants), set(MANDATE_MONEY_FIELDS))
        for fieldname, value in variants.items():
            before = self._raw_3699(self.mandate, fieldname)
            with self.subTest(field=fieldname, value=value):
                try:
                    self._as_save_full(self.member_user.name, self.mandate, **{fieldname: value})
                except (frappe.PermissionError, frappe.ValidationError):
                    pass
                self.assertEqual(self._raw_3699(self.mandate, fieldname), before)

    def test_member_amount_below_field_precision_is_refused_and_not_stored(self):
        """Round 3: flt(value, precision) rounded the comparison while the raw value was saved."""
        for value in ("0.004", "0.0049", "0.005", 0.001):
            with self.subTest(value=value):
                self._assert_member_edit_refused_3699("maximum_amount", value)

    def test_member_iban_representation_only_variants_still_save_and_store_the_original(self):
        """Control: validate_iban re-normalises the stored IBAN, so these change nothing stored."""
        for variant in (IBAN_STORED.lower(), IBAN_STORED, " " + IBAN_STORED, IBAN_STORED[:4] + " " + IBAN_STORED[4:]):
            with self.subTest(variant=variant):
                before = self._raw_3699(self.mandate, "iban")
                self._as_save_full(self.member_user.name, self.mandate, iban=variant, notes="iban variant")
                self.assertEqual(self._raw_3699(self.mandate, "iban"), before)

    def test_member_noop_variants_of_empty_and_zero_values_still_save(self):
        """Control: is_active "1", "" for empty text/date (bic is derived from the IBAN, so it is not empty), "0.0" for an amount stored as 0, None."""
        before = {f: self._raw_3699(self.mandate, f) for f in ("is_active", "maximum_amount", "cancellation_reason", "cancelled_date")}
        self._as_save_full(
            self.member_user.name,
            self.mandate,
            notes="noop variants",
            is_active="1",
            maximum_amount="0.0",
            cancellation_reason="",
            cancelled_date="",
        )
        for fieldname, value in before.items():
            self.assertEqual(cstr(self._raw_3699(self.mandate, fieldname)), cstr(value))  # None and "" are one empty value
        self.assertEqual(self._stored_3699(self.mandate, "notes"), "noop variants")

    def test_derived_status_change_is_not_judged_as_the_callers_edit(self):
        """The guard must run before validate derives anything. An Active mandate whose expiry date
        has passed is derived to Expired on the next save; a member saving an unlocked field must not
        be refused for that. Fixture shortcut: the past expiry_date is written with db.set_value
        because validate would otherwise derive it away at the first save; it is safe here since the
        only thing read back is what the NEXT save derives."""
        frappe.db.set_value("SEPA Mandate", self.mandate, "expiry_date", add_days(today(), -1))
        self._as_set_value(self.member_user.name, self.mandate, "notes", "saved while expired")
        self.assertEqual(self._stored_3699(self.mandate, "notes"), "saved while expired")
        self.assertEqual(self._stored_3699(self.mandate, "status"), "Expired")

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

    def test_admin_seat_cannot_pull_another_chapters_mandate_onto_its_own_member(self):
        """Authority is judged on the STORED member. An Admin seat of chapter A re-points a
        chapter-B member's mandate at a chapter-A member: after the edit the mandate looks like A's
        (so the doc-level check passes), but the caller had no authority over it before."""
        mandate_b = self.mandate_b
        with self.assertRaises(frappe.PermissionError):
            self._as_set_value(self.board_admin.user, mandate_b, "member", self.member_a2.name)
        self.assertEqual(self._stored_3699(mandate_b, "member"), self.member_b.name)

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

    def test_guard_itself_judges_the_chapter_of_the_seat(self):
        """The controller guard is called directly, so the doc-level check cannot be what refuses:
        another chapter's Admin seat has no authority over this member, this chapter's has."""
        doc = frappe.get_doc("SEPA Mandate", self.mandate)
        doc.load_doc_before_save()
        doc.iban = IBAN_FORGED
        with self._as_user(self.board_elsewhere.user):
            with self.assertRaises(frappe.PermissionError):
                enforce_money_field_authority(doc)
        with self._as_user(self.board_admin.user):
            self.assertIsNone(enforce_money_field_authority(doc))
        self._restore_admin_3699()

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

    def test_discrepancy_sweep_is_not_reachable_by_a_member_or_a_basic_seat(self):
        """The IBAN-change helpers (_deactivate_mandate_for_iban_change, _update_mandate_account_name)
        carry NO waiver flag because their only callers are the scheduler (Administrator) and this
        whitelisted wrapper, which sits behind the critical tier. Their behaviour as Administrator is
        covered by test_sepa_mandate_deactivate_for_iban_change_persisted_3744 and
        test_sepa_mandate_account_name_persisted_3744."""
        from verenigingen.verenigingen.doctype.member.mixins.sepa_mixin import (
            check_sepa_mandate_discrepancies,
        )

        for who, user in (("member", self.member_user.name), ("basic seat", self.board_basic.user)):
            with self.subTest(who=who):
                with self._as_user(user):
                    with self.assertRaises(frappe.PermissionError):
                        check_sepa_mandate_discrepancies()
                self._restore_admin_3699()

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
        """CHARACTERISATION, on purpose: ignore_permissions is waiver 2 of the guard and stays one.

        The only production call sites that save an existing mandate with ignore_permissions are the
        Procurios import (procurios_mandate_import.py sets flags.ignore_permissions on the doc it
        updates) and the secure_document_operation path (cancel_sepa_mandate_safe's system-user
        escalation). Neither takes client input. If a new caller ever passes a client-controlled doc
        with ignore_permissions, this waiver is the thing to revisit."""
        with self._as_user(self.member_user.name):
            doc = frappe.get_doc("SEPA Mandate", self.mandate)
            doc.iban = IBAN_FORGED
            doc.save(ignore_permissions=True)
        self._restore_admin_3699()
        self.assertEqual(self._comparable_3699(self._stored_3699(self.mandate, "iban")), self._comparable_3699(doc.iban))

    def test_administrator_save_of_a_locked_field_is_not_refused(self):
        """Administrator (the scheduler's user) has authority. This does NOT prove an expiry job:
        none exists; expiry is derived inside validate (see the derived-status test above)."""
        doc = frappe.get_doc("SEPA Mandate", self.mandate)
        doc.expiry_date = add_days(today(), 5)
        doc.save()
        self.assertEqual(str(self._stored_3699(self.mandate, "expiry_date")), str(add_days(today(), 5)))
