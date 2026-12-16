# -*- coding: utf-8 -*-
# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt

"""
Branch-coverage tests for verenigingen.api.membership_application.

Targets uncovered branches not exercised by the existing characterization
suites (test_validation_endpoint_wrappers, test_membership_application):

- _handle_existing_member reapplication scenarios (Rejected/Active/Quit/unknown)
  via the public submit_application entry point.
- suggest_chapters_for_postal_code + the pure _match_chapter_* matchers.
- validate_email / validate_postal_code response shaping.
- get_application_form_data success path.

All tests use real DB fixtures (no business-logic mocking). The @public_api /
@high_security_api decorators serialise OperationResult into a plain dict, so
the assertions match the dict the caller actually receives.
"""

import json

import frappe
from frappe.utils import add_days, today

from verenigingen.api.membership_application import (
    _handle_existing_member,
    _match_chapter_postal_codes,
    _match_chapter_region_heuristic,
    get_application_form_data,
    submit_application,
    suggest_chapters_for_postal_code,
    validate_email,
    validate_postal_code,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.region_fixtures import ensure_test_region


def _ensure_test_membership_type():
    """Create a simple membership type usable by submit_application."""
    if not frappe.db.exists("Item Group", "Membership"):
        frappe.get_doc(
            {
                "doctype": "Item Group",
                "item_group_name": "Membership",
                "parent_item_group": "All Item Groups",
                "is_group": 0,
            }
        ).insert()
    name = "Coverage Test Membership"
    if not frappe.db.exists("Membership Type", name):
        frappe.get_doc(
            {
                "doctype": "Membership Type",
                "membership_type_name": name,
                "minimum_amount": 15,
                "role_profile": "Verenigingen Member",
            }
        ).insert()
    return name


# ---------------------------------------------------------------------------
# Pure postal-code matchers (no DB, no side effects)
# ---------------------------------------------------------------------------


class TestMatchChapterPostalCodes(EnhancedTestCase):
    """_match_chapter_postal_codes: delegates to the chapter validator's matcher (#3591)."""

    def test_range_match_scores_100(self):
        self.assertEqual(_match_chapter_postal_codes("1000-2000", "1500"), (100, "postal_match"))

    def test_four_digit_pattern_matches_its_own_postcode(self):
        self.assertEqual(_match_chapter_postal_codes("1500", "1500"), (100, "postal_match"))

    def test_wildcard_patterns_match(self):
        for pattern, code in (("3*", "3500"), ("10*", "1050"), ("1*-9*", "5000"), ("*", "7000")):
            with self.subTest(pattern=pattern):
                self.assertEqual(_match_chapter_postal_codes(pattern, code), (100, "postal_match"))

    def test_no_match_returns_zero(self):
        self.assertEqual(_match_chapter_postal_codes("3000-4000", "1500"), (0, None))
        self.assertEqual(_match_chapter_postal_codes("3*", "1500"), (0, None))
        self.assertEqual(_match_chapter_postal_codes("1500", "1501"), (0, None))

    def test_malformed_range_is_skipped(self):
        self.assertEqual(_match_chapter_postal_codes("abc-def", "1500"), (0, None))

    def test_spaces_are_tolerated(self):
        self.assertEqual(_match_chapter_postal_codes(" 1000 - 2000 ", "1500"), (100, "postal_match"))


class TestMatchChapterRegionHeuristic(EnhancedTestCase):
    """_match_chapter_region_heuristic: regional fallback guessing."""

    def test_amsterdam_under_2000(self):
        score, match_type = _match_chapter_region_heuristic("Amsterdam Chapter", "Noord-Holland", 1015)
        self.assertEqual(score, 30)
        self.assertEqual(match_type, "region_guess")

    def test_den_haag_under_3000(self):
        score, match_type = _match_chapter_region_heuristic("Den Haag Chapter", "Zuid-Holland", 2500)
        self.assertEqual(score, 30)

    def test_rotterdam_under_4000(self):
        score, match_type = _match_chapter_region_heuristic("Rotterdam Chapter", "Zuid-Holland", 3500)
        self.assertEqual(score, 30)

    def test_no_region_match_returns_zero(self):
        score, match_type = _match_chapter_region_heuristic("Groningen Chapter", "Groningen", 9700)
        self.assertEqual(score, 0)
        self.assertIsNone(match_type)

    def test_none_names_handled_gracefully(self):
        score, match_type = _match_chapter_region_heuristic(None, None, 1500)
        self.assertEqual(score, 0)


# ---------------------------------------------------------------------------
# suggest_chapters_for_postal_code (DB-backed)
# ---------------------------------------------------------------------------


class TestSuggestChaptersForPostalCode(EnhancedTestCase):
    """suggest_chapters_for_postal_code: validation + matching + sorting."""

    def test_empty_postal_code_fails(self):
        result = suggest_chapters_for_postal_code("")
        self.assertFalse(result["success"])
        self.assertIn("postal_code_required", json.dumps(result))

    def test_invalid_format_fails(self):
        result = suggest_chapters_for_postal_code("ABCDEF")
        self.assertFalse(result["success"])
        self.assertIn("invalid_postal_code_format", json.dumps(result))

    def test_valid_postal_returns_success_shape(self):
        result = suggest_chapters_for_postal_code("1015cj")  # lower-cased, normalised internally
        self.assertTrue(result["success"])
        data = result["data"]
        self.assertEqual(data["postal_code"], "1015CJ")
        self.assertIn("suggestions", data)
        self.assertIsInstance(data["suggestions"], list)
        self.assertEqual(data["total_suggestions"], len(data["suggestions"]))

    def test_published_chapter_with_matching_range_is_suggested(self):
        """A published chapter whose postal_codes range covers the code is returned."""
        region = frappe.get_all("Region", limit=1, pluck="name")
        chapter = frappe.get_doc(
            {
                "doctype": "Chapter",
                "name": f"Cov Postal Chapter {frappe.generate_hash(length=6)}",
                "region": region[0] if region else None,
                "postal_codes": "1000-1999",
                "published": 1,
                "introduction": "Coverage test chapter",
            }
        )
        chapter.insert()
        self.track_doc("Chapter", chapter.name)

        result = suggest_chapters_for_postal_code("1500AB")
        self.assertTrue(result["success"])
        names = [s["name"] for s in result["data"]["suggestions"]]
        self.assertIn(chapter.name, names)
        match = next(s for s in result["data"]["suggestions"] if s["name"] == chapter.name)
        self.assertEqual(match["match_type"], "postal_match")
        self.assertEqual(match["relevance_score"], 100)

    def _chapter(self, postal_codes, name_prefix="Cov3591"):
        chapter = frappe.get_doc(
            {
                "doctype": "Chapter",
                "name": f"{name_prefix} {frappe.generate_hash(length=6)}",
                # The shared test region: a site's first Region can be "Zuid-Holland",
                # whose region_guess fallback would suggest the non-matching chapters.
                "region": ensure_test_region(),
                "postal_codes": postal_codes,
                "published": 1,
                "introduction": "3591 test chapter",
            }
        )
        chapter.insert()
        self.track_doc("Chapter", chapter.name)
        return chapter.name

    def _suggested(self, postal_code):
        result = suggest_chapters_for_postal_code(postal_code)
        self.assertTrue(result["success"])
        return {s["name"]: s for s in result["data"]["suggestions"]}

    def test_wildcard_chapters_are_suggested_for_matching_codes_only(self):
        """#3591: *, N* and N*-M* patterns the chapter validator accepts reach applicants."""
        star3 = self._chapter("3*")
        star10 = self._chapter("10*")
        wide = self._chapter("1*-9*")
        control = self._chapter("2000-2099")  # real row for the wrong behaviour to find
        got = self._suggested("3500AB")
        self.assertIn(star3, got)
        self.assertIn(wide, got)
        self.assertNotIn(star10, got)
        self.assertNotIn(control, got)
        got = self._suggested("1050AB")
        self.assertIn(star10, got)
        self.assertNotIn(star3, got)

    def test_a_code_in_no_range_suggests_none_of_the_postal_chapters(self):
        a = self._chapter("3*")
        b = self._chapter("1000-1099")
        got = self._suggested("9700AB")
        self.assertNotIn(a, got)
        self.assertNotIn(b, got)

    def test_range_upper_bound_is_inclusive_for_a_full_postal_code(self):
        chapter = self._chapter("1000-1099")
        self.assertIn(chapter, self._suggested("1099AB"))
        self.assertNotIn(chapter, self._suggested("1100AB"))

    def test_response_carries_only_the_documented_keys(self):
        chapter = self._chapter("3*")
        entry = self._suggested("3500AB")[chapter]
        self.assertEqual(
            set(entry),
            {
                "name", "chapter_name", "region", "address", "introduction",
                "relevance_score", "match_type", "postal_code_ranges",
            },
        )


# ---------------------------------------------------------------------------
# validate_email / validate_postal_code response shaping
# ---------------------------------------------------------------------------


class TestValidateEmailEndpoint(EnhancedTestCase):
    def test_empty_email_required(self):
        result = validate_email("")
        self.assertFalse(result["success"])
        self.assertIn("email_required", json.dumps(result))

    def test_malformed_email_fails(self):
        result = validate_email("not-an-email")
        self.assertFalse(result["success"])

    def test_well_formed_unused_email_valid(self):
        unique = f"cov-{frappe.generate_hash(length=8)}@example.com"
        result = validate_email(unique)
        self.assertTrue(result["success"])
        self.assertTrue(result["data"]["valid"])


class TestValidatePostalCodeEndpoint(EnhancedTestCase):
    def test_valid_postal_includes_suggested_chapters_key(self):
        result = validate_postal_code("1015CJ", "Netherlands")
        self.assertTrue(result["success"])
        self.assertIn("suggested_chapters", result["data"])
        self.assertIsInstance(result["data"]["suggested_chapters"], list)

    def test_invalid_postal_fails(self):
        result = validate_postal_code("XX", "Netherlands")
        self.assertFalse(result["success"])


class TestGetApplicationFormData(EnhancedTestCase):
    def test_returns_success_with_form_fields(self):
        result = get_application_form_data()
        self.assertTrue(result["success"])
        data = result["data"]
        # get_form_data() returns these top-level keys on the success path.
        self.assertIn("membership_types", data)
        self.assertIn("chapters", data)
        self.assertIn("countries", data)


# ---------------------------------------------------------------------------
# _handle_existing_member reapplication scenarios (via submit_application)
# ---------------------------------------------------------------------------


class TestHandleExistingMember(EnhancedTestCase):
    """Unit tests for _handle_existing_member: reapplication scenario routing.

    NOTE: _handle_existing_member is only reached by submit_application AFTER the
    eligibility gate, which unconditionally fails for any existing email (see
    TestSubmitApplicationExistingEmailGate below). These tests call the helper
    directly to cover its branch logic, which is the documented intent of the
    reapplication routing.
    """

    def _make_member(self, *, status, application_status):
        member = self.create_test_member(
            first_name="HEM",
            last_name=f"Member{frappe.generate_hash(length=6)}",
            email=f"hem-{frappe.generate_hash(length=8)}@example.com",
            birth_date=add_days(today(), -365 * 30),
        )
        member.db_set("status", status, update_modified=False)
        member.db_set("application_status", application_status, update_modified=False)
        member.reload()
        return member

    def _existing(self, member):
        return frappe._dict(
            name=member.name,
            status=member.status,
            application_status=member.application_status,
        )

    def test_rejected_application_allows_reapplication(self):
        member = self._make_member(status="Rejected", application_status="Rejected")
        action, error = _handle_existing_member(self._existing(member), {})
        self.assertEqual(action, "update")
        self.assertIsNone(error)

    def test_pending_application_allows_update(self):
        member = self._make_member(status="Pending", application_status="Pending")
        action, error = _handle_existing_member(self._existing(member), {})
        self.assertEqual(action, "update")
        self.assertIsNone(error)

    def test_active_member_is_blocked(self):
        member = self._make_member(status="Active", application_status="Approved")
        action, error = _handle_existing_member(self._existing(member), {})
        self.assertIsNone(action)
        self.assertFalse(error.success)
        self.assertIn("already_active_member", json.dumps(error.to_dict(nested=True)))

    def test_unknown_status_blocks_with_contact_message(self):
        member = self._make_member(status="Suspended", application_status="Approved")
        action, error = _handle_existing_member(self._existing(member), {})
        self.assertIsNone(action)
        self.assertFalse(error.success)
        self.assertIn("membership_record_exists", json.dumps(error.to_dict(nested=True)))

    def test_quit_without_termination_request_requires_contact(self):
        """Quit status but no Executed termination request -> data-integrity block."""
        member = self._make_member(status="Quit", application_status="Approved")
        # No Membership Termination Request exists for this member.
        action, error = _handle_existing_member(self._existing(member), {})
        self.assertIsNone(action)
        self.assertFalse(error.success)
        self.assertIn("termination_status_unclear", json.dumps(error.to_dict(nested=True)))

    def test_quit_voluntary_termination_allows_reapplication(self):
        """Quit status with an Executed *Voluntary* termination -> reapplication allowed."""
        member = self._make_member(status="Quit", application_status="Approved")
        # Seed an Executed Voluntary termination request.
        membership_type = _ensure_test_membership_type()  # noqa: F841 (ensures masters)
        tr = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": member.name,
                "termination_type": "Voluntary",
                "status": "Executed",
                "termination_reason": "Member requested to leave",
                "request_date": today(),
                "execution_date": today(),
            }
        )
        tr.flags.ignore_validate = True
        tr.insert(ignore_mandatory=True)
        self.track_doc("Membership Termination Request", tr.name)

        action, error = _handle_existing_member(self._existing(member), {})
        self.assertEqual(action, "update")
        self.assertIsNone(error)

    def test_quit_involuntary_termination_is_blocked(self):
        """Quit status with an Executed *Disciplinary* termination -> blocked."""
        member = self._make_member(status="Quit", application_status="Approved")
        tr = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": member.name,
                "termination_type": "Policy Violation",
                "status": "Executed",
                "termination_reason": "Serious policy violation",
                "request_date": today(),
                "execution_date": today(),
            }
        )
        tr.flags.ignore_validate = True
        tr.insert(ignore_mandatory=True)
        self.track_doc("Membership Termination Request", tr.name)

        action, error = _handle_existing_member(self._existing(member), {})
        self.assertIsNone(action)
        self.assertFalse(error.success)
        self.assertIn("involuntary_termination", json.dumps(error.to_dict(nested=True)))


class TestSubmitApplicationExistingEmailGate(EnhancedTestCase):
    """Verifies submit_application's eligibility gate is status-aware for existing emails.

    Product decision: a Rejected/Pending applicant (a reapplication-eligible
    status per _handle_existing_member) SHOULD be able to reapply with the same
    email. The eligibility gate must therefore only hard-block existing emails
    when the existing member is in a status that _handle_existing_member does
    NOT allow to reapply (Active, etc.). _handle_existing_member is the single
    source of truth for "which statuses allow reapplication"; these tests pin the
    end-to-end behaviour of submit_application against that contract.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from verenigingen.tests.setup import ensure_member_test_masters

        ensure_member_test_masters()
        cls.membership_type = _ensure_test_membership_type()
        frappe.db.commit()

    def _make_existing(self, *, status, application_status):
        """Create an existing member with a given status and return its (stored) email.

        NOTE: create_test_member may rewrite the email to guarantee uniqueness,
        so we return member.email (the value actually persisted) rather than the
        value we passed in -- the reapplication must use the SAME stored email.
        """
        member = self.create_test_member(
            first_name="Gate",
            last_name=f"Member{frappe.generate_hash(length=6)}",
            email=f"gate-{frappe.generate_hash(length=8)}@example.com",
            birth_date=add_days(today(), -365 * 30),
        )
        member.db_set("application_status", application_status, update_modified=False)
        member.db_set("status", status, update_modified=False)
        frappe.db.commit()
        return member.email, member

    def _reapply_data(self, email):
        return {
            "first_name": "Reapply",
            "last_name": f"Case{frappe.generate_hash(length=6)}",
            "email": email,
            "birth_date": "1990-01-01",
            "address_line1": "123 Test Street",
            "city": "Amsterdam",
            "postal_code": "1234AB",
            "country": "Netherlands",
            "selected_membership_type": self.membership_type,
        }

    def _staged_for(self, email):
        rows = frappe.get_all("Membership Application Submission", {"email": email}, pluck="name")
        for name in rows:
            self.track_doc("Membership Application Submission", name)
        return rows

    def _assert_reapplication_is_staged_and_member_untouched(self, status, application_status):
        email, member = self._make_existing(status=status, application_status=application_status)
        before = frappe.db.get_value("Member", member.name, ["first_name", "last_name", "modified"], as_dict=True)
        data = self._reapply_data(email)

        result = submit_application(**data)

        self.assertTrue(result["success"], msg=json.dumps(result))
        self.assertEqual(result["data"], {"status": "confirmation_sent"})
        self.assertEqual(len(self._staged_for(email)), 1)
        # #1765/#1740: the submitted names do not reach the existing Member.
        self.assertEqual(frappe.db.count("Member", {"email": email}), 1)
        self.assertEqual(
            frappe.db.get_value("Member", member.name, ["first_name", "last_name", "modified"], as_dict=True),
            before,
        )
        self.assertNotEqual(before.last_name, data["last_name"], "control: the submitted name differs")

    def test_rejected_email_reapplication_is_staged(self):
        """Rejected applicant reapplies with the same email: the application is staged."""
        self._assert_reapplication_is_staged_and_member_untouched("Rejected", "Rejected")

    def test_pending_email_reapplication_is_staged(self):
        self._assert_reapplication_is_staged_and_member_untouched("Pending", "Pending")

    def test_active_member_email_gets_the_response_of_a_new_email(self):
        """An Active member's email is not refused any more (that reply told an anonymous caller the
        email is a member): same response as a new email, nothing staged, the owner is mailed instead."""
        email, member = self._make_existing(status="Active", application_status="Approved")
        new_email = f"fresh-{frappe.generate_hash(length=8)}@example.com"
        fresh = submit_application(**self._reapply_data(new_email))
        self._staged_for(new_email)

        result = submit_application(**self._reapply_data(email))

        for response in (fresh, result):
            response.pop("timestamp", None)
        self.assertEqual(result, fresh)
        self.assertEqual(self._staged_for(email), [])
        self.assertEqual(frappe.db.count("Member", {"email": email}), 1)

    def test_brand_new_email_is_staged_without_a_member(self):
        email = f"fresh-{frappe.generate_hash(length=8)}@example.com"
        result = submit_application(**self._reapply_data(email))
        self.assertTrue(result["success"], msg=json.dumps(result))
        self.assertEqual(frappe.db.count("Member", {"email": email}), 0)
        self.assertEqual(len(self._staged_for(email)), 1)
