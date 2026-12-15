"""review_account_types returned ANY company's chart of accounts to any caller
clearing the generic REPORTING/MEDIUM tier (Chapter Board Member, Volunteer,
Auditor all do). Its write sibling fix_account_type_issues is admin-only.

Fix: an in-body role guard, Roles.ADMIN_ROLES plus "E-Boekhouden Administrator"
(the role the only caller, the E-Boekhouden Migration form, grants write to).
@high_security_api would NOT do: HIGH is cleared by Chapter Board Member too.

Callers are driven through the decorator stack (in-process), after asserting
frappe.is_whitelisted so the decorator order cannot have un-registered it.
Refusal checks compare an existing company with an unknown one on every
channel (response, message_log, Error Log rows): the guard runs before any
lookup, so the two must be indistinguishable.
"""

import frappe

from verenigingen.api.check_account_types import review_account_types
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin

UNKNOWN_COMPANY = "No Such Company ZZZ 1486"


def _review_acct_result_dict_1486(result):
    return result if isinstance(result, dict) else result.to_dict()


class TestReviewAccountTypesAdminOnly(MemberOwnershipProbeMixin, EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = "_Test Company"

    def _persist_ebk_account_1486(self):
        """A real Account row the review must find, so an admin result is not
        the same empty answer a refused or unknown-company call would give."""
        parent = frappe.get_all(
            "Account", filters={"company": self.company, "is_group": 1, "root_type": "Income"}, pluck="name"
        )[0]
        account = frappe.new_doc("Account")
        account.account_name = f"EBK 1486 {frappe.generate_hash(length=6)}"
        account.company = self.company
        account.account_type = "Income Account"
        account.root_type = "Income"
        account.parent_account = parent
        account.eboekhouden_grootboek_nummer = "10210"  # a bank code typed as income: flagged
        account.insert()
        self.track_doc("Account", account.name)
        return account

    def _call(self, company):
        """Return (kind, payload, message_log_growth, error_log_growth)."""
        log_before = len(frappe.local.message_log)
        errors_before = frappe.db.count("Error Log")
        try:
            payload = _review_acct_result_dict_1486(review_account_types(company))
            kind = "returned"
        except frappe.PermissionError as e:
            payload, kind = str(e), "PermissionError"
        grown = len(frappe.local.message_log) - log_before
        del frappe.local.message_log[log_before:]
        return kind, payload, grown, frappe.db.count("Error Log") - errors_before

    def _assert_refused(self, user_email):
        self.expectErrorLog("You are not permitted to review account types")
        with self.set_user(user_email):
            real = self._call(self.company)
            unknown = self._call(UNKNOWN_COMPANY)
        self.assertEqual(real[0], "PermissionError", real)
        self.assertIn("not permitted to review account types", real[1])
        self.assertEqual(real, unknown, "refusal must not distinguish a real company from an unknown one")

    def test_is_whitelisted(self):
        self.assertIn(review_account_types, frappe.whitelisted)
        frappe.is_whitelisted(review_account_types)  # raises PermissionError if not

    def test_volunteer_refused(self):
        user, _m = self._user_linked_to_own_member(
            "ReviewAcctVol", "Verenigingen Member", "Verenigingen Volunteer"
        )
        self._assert_refused(user)

    def test_auditor_refused(self):
        user, _m = self._user_linked_to_own_member(
            "ReviewAcctAud", "Verenigingen Member", "Verenigingen Auditor"
        )
        self._assert_refused(user)

    def test_chapter_board_member_refused(self):
        chapter = self.create_test_chapter()
        board = self.create_test_board_member(chapter.name)
        self._assert_refused(board.user)

    def test_admin_allowed_and_sees_real_company(self):
        """Control: refusal tests above would be vacuous if the endpoint never
        returned anything; an admin gets the real result for a real company."""
        account = self._persist_ebk_account_1486()
        user = self._staff_user("ReviewAcctAdmin", role="Verenigingen Administrator")
        with self.set_user(user):
            kind, payload, _log, _err = self._call(self.company)
        self.assertEqual(kind, "returned")
        self.assertTrue(payload["success"], payload)
        self.assertIn(account.name, [i["account"] for i in payload["data"]["issues"]])

    def test_staff_allowed(self):
        user = self._staff_user("ReviewAcctStaff", role="Verenigingen Staff")
        with self.set_user(user):
            kind, payload, _log, _err = self._call(self.company)
        self.assertEqual((kind, payload["success"]), ("returned", True))

    def test_e_boekhouden_administrator_allowed(self):
        """The migration form's own role keeps its button."""
        user_email = f"ebadmin.{frappe.generate_hash(length=8)}@example.com"
        frappe.get_doc(
            {
                "doctype": "User",
                "email": user_email,
                "first_name": "EbAdmin",
                "send_welcome_email": 0,
                # Direct roles, no Role Profile (a profile sync would strip them). The
                # Auditor role clears the MEDIUM tier by Rule 5, as an EB admin must.
                "roles": [{"role": "E-Boekhouden Administrator"}, {"role": "Verenigingen Auditor"}],
            }
        ).insert()
        with self.set_user(user_email):
            self.assertIn("E-Boekhouden Administrator", frappe.get_roles())
            kind, payload, _log, _err = self._call(self.company)
        self.assertEqual((kind, payload["success"]), ("returned", True))
