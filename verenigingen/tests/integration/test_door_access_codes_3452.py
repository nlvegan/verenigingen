"""#3452: access codes per door, through the real flow (submit as Guest -> confirm -> approve).

The codes and labels are rows these tests make; nothing is taken from a seeded door. Probe shortcuts,
stated: the "disabled after submit" test flips the code row's `enabled` with a db write, which is what saving
the door with the row unticked does to the row (the validator and the form are not under test there).
"""

import json
from unittest.mock import patch

import frappe

from verenigingen.api import short_application as sa
from verenigingen.tests.integration.test_application_record_approval import (
    IBAN,
    SUBMISSION,
    ApprovalCase,
)
from verenigingen.tests.utils.query_counter import count_queries

CODE_ROW = "Membership Application Door Code"


def _codes3452(*rows):
    return [{"code": c, "label": label, "enabled": enabled} for c, label, enabled in rows]


class TestDoorAccessCodes3452(ApprovalCase):
    def _door3452(self, rows, **fields):
        template = frappe.db.get_value(
            "Membership Dues Schedule", {"is_template": 1, "membership_type": self.membership_type.name}, "name"
        )
        frappe.db.set_value("Membership Dues Schedule", template, {"minimum_amount": 2.5, "billing_frequency": "Monthly"})
        frappe.db.set_value("Membership Type", self.membership_type.name, "minimum_amount", 2.5)
        return self._door(monthly_dues_template=template, access_codes=_codes3452(*rows), **fields)

    def _form3452(self, **overrides):
        data = {
            "first_name": "Anna", "last_name": "Berg", "email": self.email, "address_line1": "Kerkstraat",
            "postal_code": "1234AB", "house_number": "12", "city": "Utrecht", "country": "Netherlands",
            "frequency": "Monthly", "amount": "7.50", "iban": IBAN, "bank_account_name": "A. Berg",
            "consent": "1", "leave_this_empty": "",
            "magazine_delivery": "Geen", "starter_guide_delivery": "Geen",
        }
        data.update(overrides)
        return data

    def _probe3452(self, door, **overrides):
        """(response, message_log delta, Error Log delta, query count, submissions staged) of a Guest submit."""
        errors = frappe.db.count("Error Log")
        frappe.clear_messages()
        before = len(frappe.local.message_log)
        previous = frappe.session.user
        self._request_from_fresh_ip()
        frappe.set_user("Guest")
        try:
            with count_queries() as counter:
                response = sa.submit_short_application(door.name, **self._form3452(**overrides))
        finally:
            frappe.set_user(previous)
        log = [json.loads(m) if isinstance(m, str) else dict(m) for m in list(frappe.local.message_log)[before:]]
        for entry in log:
            entry.pop("__frappe_exc_id", None)
        queries = len([q for q in counter.queries if "Error Log" not in q])
        staged = frappe.db.count(SUBMISSION, {"email": self.email})
        return response, log, frappe.db.count("Error Log") - errors, queries, staged

    def _row3452(self, door, label):
        return frappe.db.get_value(CODE_ROW, {"parent": door.name, "label": label}, "name")

    # --- accepted ---

    def test_right_code_in_other_case_and_padded_is_accepted_and_its_label_lands_on_the_member(self):
        door = self._door3452([("Zomer-Kamp-77", "Kamp Noord", 1), ("Winter-Kamp-88", "Kamp Zuid", 1)])
        response, _log, _errors, _queries, staged = self._probe3452(door, access_code="  zOMER-kAMP-77 ")
        self.assertTrue(response["success"], response)
        self.assertEqual(staged, 1)
        submission = frappe.get_all(SUBMISSION, {"email": self.email}, pluck="name")[0]
        self.track_doc(SUBMISSION, submission)
        payload = frappe.db.get_value(SUBMISSION, submission, "payload")
        self.assertNotIn("Zomer-Kamp-77".lower(), payload.lower())
        self.assertNotIn("Winter-Kamp-88".lower(), payload.lower())
        self.assertIn(self._row3452(door, "Kamp Noord"), payload)
        self._confirm3452(submission)
        self.assertTrue(self._approve_as(submission)["success"])
        member = frappe.get_doc("Member", frappe.db.get_value(SUBMISSION, submission, "member"))
        self.assertEqual(member.application_access_code_label, "Kamp Noord")

    def _confirm3452(self, submission):
        from verenigingen.services.member.application.short_application_confirm import CONFIRM_TOKEN_PURPOSE
        from verenigingen.utils.security.guest_return_tokens import generate_guest_return_token

        token = generate_guest_return_token(CONFIRM_TOKEN_PURPOSE, submission)
        previous = frappe.session.user
        self._request_from_fresh_ip()
        frappe.set_user("Guest")
        try:
            return sa.confirm_short_application(submission, token)
        finally:
            frappe.set_user(previous)

    def test_the_matcher_trims_and_ignores_case_whatever_the_request_layer_does(self):
        """The endpoint decorators may already trim the field; the matcher must not depend on that."""
        from verenigingen.services.member.application.short_application_validation import require_access_code

        door = self._door3452([("Zomer-Kamp-77", "Kamp Noord", 1), ("Winter-Kamp-88", "Kamp Zuid", 1)])

        row = require_access_code(door, " \tzOMER-kAMP-77  ")

        self.assertEqual(row.label, "Kamp Noord")
        self.assertEqual(require_access_code(door, "WINTER-KAMP-88").label, "Kamp Zuid")

    def test_a_door_with_only_disabled_codes_refuses_everyone(self):
        """Fail closed: disabling the last code must not open the door."""
        door = self._door3452([("Oud-Kamp-1234", "Kamp Oud", 0)])
        refused = self._probe3452(door, access_code="Oud-Kamp-1234")
        self.assertFalse(refused[0]["success"], refused)
        self.assertEqual(refused[4], 0)

    # --- refused: one answer on every channel ---

    def test_wrong_disabled_missing_and_malformed_codes_are_refused_identically(self):
        door = self._door3452([("Zomer-Kamp-77", "Kamp Noord", 1), ("Oud-Kamp-1234", "Kamp Oud", 0)])
        self._probe3452(door, access_code="x")  # warm the caches: the first call of a process reads cold
        wrong = self._probe3452(door, access_code="Heel-Anders-99")
        disabled = self._probe3452(door, access_code="oud-kamp-1234")
        missing = self._probe3452(door)
        blank = self._probe3452(door, access_code="   ")
        not_text = self._probe3452(door, access_code=["Zomer-Kamp-77"])

        self.assertFalse(wrong[0]["success"], wrong)
        self.assertEqual(wrong[0]["message"], "This access code is not valid.")
        for other in (disabled, missing, blank, not_text):
            self.assertEqual(other, wrong)
        self.assertEqual(wrong[4], 0, "a refused code must stage no submission")

    def test_the_code_is_checked_before_every_other_validation(self):
        door = self._door3452([("Zomer-Kamp-77", "Kamp Noord", 1)])
        self._probe3452(door, access_code="x")
        clean_form = self._probe3452(door, access_code="Heel-Anders-99")
        broken = self._probe3452(
            door,
            access_code="Heel-Anders-99",
            email="geen-email",
            first_name="",
            country="Nergensland",
            join_reasons="[not json",
            amount="-3",
        )
        self.assertEqual(broken, clean_form)
        self.assertFalse(broken[0]["success"])

    def test_an_invalid_form_with_the_right_code_still_gets_its_own_refusal(self):
        """Control: the code check does not swallow the other validation."""
        door = self._door3452([("Zomer-Kamp-77", "Kamp Noord", 1)])
        code_refusal = self._probe3452(door, access_code="Heel-Anders-99")
        bad_email = self._probe3452(door, access_code="Zomer-Kamp-77", email="geen-email")
        self.assertFalse(bad_email[0]["success"])
        self.assertNotEqual(bad_email[0]["message"], code_refusal[0]["message"])
        self.assertEqual(bad_email[4], 0)

    # --- confirm ---

    def test_confirm_is_refused_when_the_code_was_disabled_after_submit(self):
        door = self._door3452([("Zomer-Kamp-77", "Kamp Noord", 1), ("Winter-Kamp-88", "Kamp Zuid", 1)])
        response, *_rest = self._probe3452(door, access_code="Zomer-Kamp-77")
        self.assertTrue(response["success"], response)
        submission = frappe.get_all(SUBMISSION, {"email": self.email}, pluck="name")[0]
        self.track_doc(SUBMISSION, submission)
        frappe.db.set_value(CODE_ROW, self._row3452(door, "Kamp Noord"), "enabled", 0)

        confirmed = self._confirm3452(submission)

        self.assertFalse(confirmed["success"], confirmed)
        self.assertIn("no longer valid", confirmed["message"])
        self.assertEqual(frappe.db.get_value(SUBMISSION, submission, "status"), "Expired")

    def test_confirm_still_succeeds_while_the_row_stays_enabled(self):
        """Control: a second code being disabled does not stop this applicant."""
        door = self._door3452([("Zomer-Kamp-77", "Kamp Noord", 1), ("Winter-Kamp-88", "Kamp Zuid", 1)])
        response, *_rest = self._probe3452(door, access_code="Zomer-Kamp-77")
        self.assertTrue(response["success"], response)
        submission = frappe.get_all(SUBMISSION, {"email": self.email}, pluck="name")[0]
        self.track_doc(SUBMISSION, submission)
        frappe.db.set_value(CODE_ROW, self._row3452(door, "Kamp Zuid"), "enabled", 0)

        self.assertTrue(self._confirm3452(submission)["success"])

    # --- a door without codes ---

    def test_a_door_without_codes_ignores_a_submitted_code(self):
        door = self._door3452([])
        response, _log, _errors, _queries, staged = self._probe3452(door, access_code="Zomer-Kamp-77")
        self.assertTrue(response["success"], response)
        self.assertEqual(staged, 1)
        submission = frappe.get_all(SUBMISSION, {"email": self.email}, pluck="name")[0]
        self.track_doc(SUBMISSION, submission)
        payload = json.loads(frappe.db.get_value(SUBMISSION, submission, "payload"))
        self.assertNotIn("access_code_row", payload)
        self.assertNotIn("application_access_code_label", payload)

    # --- door validation ---

    def test_door_refuses_a_short_code(self):
        with self.assertRaises(frappe.ValidationError):
            self._door3452([("kort-7c", "Kamp", 1)])

    def test_door_accepts_an_eight_character_code(self):
        self._door3452([("kort-8ch", "Kamp", 1)])

    def test_door_refuses_a_duplicate_code_ignoring_case_and_padding(self):
        with self.assertRaises(frappe.ValidationError):
            self._door3452([("Zomer-Kamp-77", "Kamp A", 1), (" zomer-kamp-77", "Kamp B", 0)])

    def test_the_same_code_may_sit_on_two_doors(self):
        self._door3452([("Zomer-Kamp-77", "Kamp A", 1)])
        self._door3452([("Zomer-Kamp-77", "Kamp B", 1)])
