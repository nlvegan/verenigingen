"""
Security investigation W1: cleanup_chart_of_accounts must not be reachable by GET.

Both whitelisted entry points (cleanup_utils and the E-Boekhouden Migration wrapper) are
bare ``@frappe.whitelist()`` (default methods include GET, no CSRF check on GET) and run
a database commit. A GET issued by a user holding Account delete permission therefore
deletes GL Entries and Accounts. The request is dispatched through ``frappe.handler.execute_cmd``
with ``frappe.local.request.method`` set, which is the same gate real HTTP requests use.

Probe shortcut (stated per standing rules): the HTTP request object is a stub carrying only
``method``; the dispatch path (is_whitelisted + is_valid_http_method + frappe.call) is real.

Run with:
    cd ~/frappe-bench && PYTHONPATH=<worktree> bench --site test_site_2 run-tests --app verenigingen \
        --module verenigingen.tests.e_boekhouden.test_cleanup_coa_http_method_sec_w1
"""

import frappe
from frappe.handler import execute_cmd

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.test_accounts import make_disposable_company

IMPL = "verenigingen.e_boekhouden.utils.cleanup_utils.cleanup_chart_of_accounts"
WRAPPER = (
    "verenigingen.e_boekhouden.doctype.e_boekhouden_migration.e_boekhouden_migration."
    "cleanup_chart_of_accounts"
)
MANAGER_EMAIL = "sec-w1-accounts-manager@example.com"
SYSMGR_EMAIL = "sec-w1-system-manager@example.com"
PLAIN_EMAIL = "sec-w1-plain-user@example.com"


class TestCleanupChartOfAccountsHttpMethodSecW1(EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = make_disposable_company("TEST SEC W1 Cleanup Co", "TSW1")
        cls.abbr = frappe.db.get_value("Company", cls.company, "abbr")
        cls.manager = cls._ensure_secw1_user(MANAGER_EMAIL, ["Accounts Manager"])
        cls.sysmgr = cls._ensure_secw1_user(SYSMGR_EMAIL, ["System Manager", "Accounts Manager"])
        cls.plain = cls._ensure_secw1_user(PLAIN_EMAIL, [])

    @classmethod
    def _ensure_secw1_user(cls, email, roles):
        if not frappe.db.exists("User", email):
            user = frappe.new_doc("User")
            user.email = email
            user.first_name = "SecW1"
            user.send_welcome_email = 0
            for role in roles:
                user.append("roles", {"role": role})
            user.insert(ignore_permissions=True)
        return email

    def setUp(self):
        super().setUp()
        self._orig_request = getattr(frappe.local, "request", None)
        self._orig_form_dict = getattr(frappe.local, "form_dict", None)

    def tearDown(self):
        frappe.local.request = self._orig_request
        frappe.local.form_dict = self._orig_form_dict or frappe._dict()
        frappe.set_user("Administrator")
        super().tearDown()

    def _seed_leaf_with_gl(self, suffix):
        parent = frappe.db.get_value(
            "Account", {"company": self.company, "root_type": "Expense", "is_group": 1}, "name"
        )
        acct = frappe.new_doc("Account")
        acct.account_name = f"SecW1 Leaf {suffix}"
        acct.company = self.company
        acct.parent_account = parent
        acct.root_type = "Expense"
        acct.is_group = 0
        self.assertTrue(
            acct.meta.has_field("eboekhouden_grootboek_nummer"),
            "eboekhouden_grootboek_nummer custom field missing: fixture cannot be eboekhouden-flagged",
        )
        acct.eboekhouden_grootboek_nummer = "97" + suffix
        acct.insert(ignore_permissions=True)
        cost_center = frappe.db.get_value("Cost Center", {"company": self.company, "is_group": 0}, "name")
        gle = frappe.new_doc("GL Entry")
        gle.posting_date = frappe.utils.today()
        gle.account = acct.name
        gle.company = self.company
        gle.debit = 7
        gle.credit = 0
        gle.cost_center = cost_center
        gle.voucher_type = "Journal Entry"
        gle.voucher_no = f"SECW1-VOUCHER-{suffix}"
        gle.name = self.unique_seed_name("GLE")
        gle.db_insert()
        return acct.name, gle.name

    def _dispatch_secw1(self, cmd, http_method, user, **form):
        frappe.set_user(user)
        frappe.local.request = frappe._dict(method=http_method)
        frappe.local.form_dict = frappe._dict(form)
        return execute_cmd(cmd)

    def _restore_admin_session(self):
        frappe.set_user("Administrator")

    def _dispatch_outcome(self, cmd, http_method, user, **form):
        """Dispatch; return (result, refusal). A refusal is the frappe.PermissionError, else None."""
        try:
            return self._dispatch_secw1(cmd, http_method, user, **form), None
        except frappe.PermissionError as refusal:
            return None, refusal

    def _assert_intact(self, account, gle):
        self.assertTrue(frappe.db.exists("Account", account), "Account was deleted")
        self.assertTrue(frappe.db.exists("GL Entry", gle), "GL Entry was deleted")

    def test_get_force_cleanup_must_not_delete_ledger(self):
        account, gle = self._seed_leaf_with_gl("01")
        self._dispatch_outcome(
                IMPL, "GET", self.sysmgr, company=self.company, delete_all_accounts="0", force_delete="1"
        )
        self._restore_admin_session()
        self._assert_intact(account, gle)

    def test_get_on_doctype_wrapper_must_not_delete_account(self):
        account, gle = self._seed_leaf_with_gl("02")
        # safe mode skips GL-bearing accounts, so drop the GL row to make the leaf deletable
        frappe.db.delete("GL Entry", {"name": gle})
        self._dispatch_outcome(WRAPPER, "GET", self.sysmgr, company=self.company, delete_all_accounts="0")
        self._restore_admin_session()
        self.assertTrue(frappe.db.exists("Account", account), "Account was deleted by a GET")

    def test_control_post_by_system_manager_still_works(self):
        account, gle = self._seed_leaf_with_gl("03")
        result = self._dispatch_secw1(
            IMPL, "POST", self.sysmgr, company=self.company, delete_all_accounts="0", force_delete="1"
        )
        self._restore_admin_session()
        self.assertTrue(result["success"], result)
        self.assertFalse(frappe.db.exists("Account", account))
        self.assertFalse(frappe.db.exists("GL Entry", gle))

    def test_post_by_accounts_manager_without_system_manager_is_refused(self):
        account, gle = self._seed_leaf_with_gl("05")
        for cmd in (IMPL, WRAPPER):
            result, refusal = self._dispatch_outcome(
                cmd, "POST", self.manager, company=self.company, delete_all_accounts="0"
            )
            self.assertIsNotNone(refusal, f"{cmd} did not refuse a non-System-Manager; got {result}")
        self._restore_admin_session()
        self._assert_intact(account, gle)

    def test_control_user_without_account_delete_is_refused_on_get(self):
        account, gle = self._seed_leaf_with_gl("04")
        result, refusal = self._dispatch_outcome(
            IMPL, "GET", self.plain, company=self.company, delete_all_accounts="0", force_delete="1"
        )
        self._restore_admin_session()
        # Either refusal is a pass: a PermissionError, or a result reporting failure. Stated as one
        # unconditional assertion (#4202: `if result is not None:` skipped the check on a refusal).
        self.assertTrue(
            refusal is not None or (result is not None and not result.get("success")),
            f"a user without Account delete must be refused on GET; got {result}",
        )
        self._assert_intact(account, gle)
