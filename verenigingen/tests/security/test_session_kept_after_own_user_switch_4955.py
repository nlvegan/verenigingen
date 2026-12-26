"""#4955: the places that switch user themselves must give the caller's own session back, whole.

They called ``frappe.set_user`` and put back only the user, or nothing. The session then got another
token, so the next action on a page that was already open failed with "Invalid Request".

``TestTwoActionsWithOneToken4955`` sends real requests through ``frappe.app.application`` in a
subprocess. ``TestOwnSwitchKeepsTheSession4955`` calls the functions, and also checks as whom they save.
"""

import json
import os
import subprocess
import sys
import textwrap

import frappe
from frappe.sessions import clear_sessions
from frappe.utils import get_bench_path

from verenigingen.e_boekhouden.doctype.e_boekhouden_item_mapping.e_boekhouden_item_mapping import (
    create_default_mappings,
)
from verenigingen.e_boekhouden.utils.security_helper import (
    atomic_migration_operation,
    migration_context,
    migration_transaction,
    validate_and_insert,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.procurios_import_stubs import _create_stub_import_doc
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.utils.csv.procurios_membership_validator import ProcuriosMembershipRow

MAPPING = "E-Boekhouden Item Mapping"

SCRIPT = textwrap.dedent(
    """
    import json, re
    from unittest import mock
    import frappe
    import frappe.app
    from werkzeug.test import Client

    A = json.loads({arguments!r})
    WHO = "frappe.auth.get_logged_user"
    EB = "verenigingen.e_boekhouden."
    MOLLIE = "verenigingen.verenigingen_payments.mollie.utils.webhook_security."

    def post(client, method, data, token=None):
        headers = {{"X-Frappe-Site-Name": A["site"], "Accept": "application/json"}}
        if token:
            headers["X-Frappe-CSRF-Token"] = token
        response = client.post("/api/method/" + method, data=data, headers=headers, buffered=True)
        return [response.status_code, response.get_data(as_text=True)[:1500]]

    def two_actions(user, method, data):
        client = Client(frappe.app.application)
        out = {{"login": post(client, "login", {{"usr": user, "pwd": A["password"]}})}}
        html = client.get("/desk", headers={{"X-Frappe-Site-Name": A["site"]}}, buffered=True).get_data(as_text=True)
        token = re.search(r'csrf_token = "([0-9a-f]+)"', html).group(1)
        out["wrong"] = post(client, WHO, {{}}, "wrong")
        out["action"] = post(client, method, data, token)
        out["next"] = post(client, WHO, {{}}, token)
        out["user"] = user
        return out

    acted_as = {{}}

    def book_nothing(self, mutation):
        acted_as["payment"] = frappe.session.user

    def find_no_member(*args):
        acted_as["webhook"] = frappe.session.user
        return None, None, None

    mutation = {{"id": 4955, "type": 3, "date": "2026-01-01", "amount": 1, "ledgerId": 1, "rows": []}}
    answer = {{"success": True, "status_code": 200, "data": json.dumps(mutation)}}
    stubs = [
        mock.patch(EB + "utils.eboekhouden_api.EBoekhoudenAPI.__init__", lambda self, settings=None: None),
        mock.patch(EB + "utils.eboekhouden_api.EBoekhoudenAPI.make_request", lambda self, *a, **k: answer),
        mock.patch(
            EB + "utils.payment_processing.payment_entry_handler.PaymentEntryHandler"
            "._process_payment_mutation_internal",
            book_nothing,
        ),
        mock.patch("verenigingen.utils.webhook_security.verify_mollie_webhook_signature", lambda *a: True),
        mock.patch(MOLLIE + "require_service_user", lambda **k: A["staff"]),
        mock.patch(
            "verenigingen.verenigingen_payments.utils.payment_gateways._find_member_for_subscription",
            find_no_member,
        ),
    ]
    for stub in stubs:
        stub.start()

    TOOL = EB + "api.eboekhouden_item_mapping_tool."
    out = {{
        "accounts without an item": two_actions(
            A["staff"], TOOL + "get_unmapped_accounts", {{"company": A["company"]}}
        ),
        "a new mapping": two_actions(
            A["staff"],
            TOOL + "create_mapping",
            {{
                "company": A["company"],
                "account_code": A["code"],
                "account_name": "Test 4955",
                "item_code": "[CREATE]" + A["code"],
            }},
        ),
        "the default mappings": two_actions(
            A["admin"],
            EB + "doctype.e_boekhouden_item_mapping.e_boekhouden_item_mapping.create_default_mappings",
            {{"company": "No Company 4955"}},
        ),
        "a payment of an import": two_actions(
            A["admin"],
            EB + "doctype.e_boekhouden_migration.e_boekhouden_migration.import_single_mutation",
            {{"migration_name": A["migration"], "mutation_id": "4955"}},
        ),
        "a message about a subscription": two_actions(
            A["admin"],
            "verenigingen.verenigingen_payments.utils.payment_gateways.mollie_subscription_webhook",
            {{"id": "sub_4955"}},
        ),
    }}
    print("RESULT" + json.dumps([out, acted_as]))
    """
)


def _create_expense_account(account_name, number, company):
    parent = frappe.db.get_value("Account", {"company": company, "root_type": "Expense", "is_group": 1}, "name")
    return frappe.get_doc(
        {
            "doctype": "Account",
            "account_name": account_name,
            "account_number": number,
            "company": company,
            "parent_account": parent,
        }
    ).insert()


class TestTwoActionsWithOneToken4955(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._create_committed_rows()

    def _create_committed_rows(self):
        """Committed, because the requests run in another process. _cleanup_committed_rows deletes them;
        the base class deletes the users."""
        self.tag = frappe.generate_hash(length=8)
        self.code = f"T4955-{self.tag}"
        self.password = "Zq9!" + frappe.generate_hash(length=20)
        self.addCleanup(self._cleanup_committed_rows)
        self.staff = self._create_user_with_profile("Verenigingen Staff")
        self.admin = self._create_user_with_profile("Verenigingen Administrator")
        self.company = get_eur_test_company()
        _create_expense_account("Test 4955", self.code, self.company)
        migration = frappe.new_doc("E-Boekhouden Migration")
        migration.update({"migration_name": self.code, "company": self.company})
        self.migration = migration.insert().name
        frappe.db.commit()

    def _create_user_with_profile(self, profile):
        from frappe.utils.password import update_password

        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        email = f"{frappe.scrub(profile)}-{self.tag}@example.com"
        user = self.create_test_user_with_roles(email=email, roles=[profile]).name
        assign_role_profile_to_user(user, profile)
        update_password(user, self.password)
        return user

    def _cleanup_committed_rows(self):
        frappe.db.rollback()
        frappe.db.delete(MAPPING, {"account_code": self.code})
        frappe.db.delete("Item", {"name": self.code})
        frappe.db.delete("Account", {"account_number": self.code})
        frappe.db.delete("E-Boekhouden Migration", {"migration_name": self.code})
        for user in (self.staff, self.admin):
            clear_sessions(user, force=True)
        frappe.db.commit()

    def test_two_actions_with_one_token(self):
        arguments = {name: getattr(self, name) for name in ("staff", "admin", "password", "company", "migration", "code")}
        arguments["site"] = frappe.local.site
        result = subprocess.run(
            [sys.executable, "-c", SCRIPT.format(arguments=json.dumps(arguments))],
            cwd=os.path.join(get_bench_path(), "sites"),
            capture_output=True,
            text=True,
            timeout=300,
        )
        lines = [line for line in result.stdout.splitlines() if line.startswith("RESULT")]
        self.assertTrue(lines, result.stdout[-2000:] + result.stderr[-2000:])
        results, acted_as = json.loads(lines[-1][len("RESULT") :])

        for name, out in results.items():
            with self.subTest(precondition=name):
                self.assertEqual(out["login"][0], 200, out["login"])
                self.assertEqual(out["wrong"][0], 400, "control: this site checks the token")
                self.assertEqual(out["action"][0], 200, out["action"])
                if name == "a new mapping":
                    self.assertIn('"success":true', out["action"][1])
            with self.subTest(the_next_action_works=name):
                self.assertEqual(out["next"][0], 200, out["next"])
                self.assertIn(out["user"], out["next"][1])
        with self.subTest("the work is still done as the other user"):
            self.assertEqual(acted_as, {"payment": "Administrator", "webhook": self.staff})
            frappe.db.rollback()
            for doctype, key in ((MAPPING, "account_code"), ("Item", "name")):
                self.assertEqual(frappe.db.get_value(doctype, {key: self.code}, "owner"), "Administrator")


class TestOwnSwitchKeepsTheSession4955(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.company = get_eur_test_company()
        self.annual_type = self.create_test_membership_type("Own switch 4955", amount=20.0)
        self.member = self.create_test_member(procurios_id="OWN-4955")
        tag = frappe.generate_hash(length=8)
        self.caller = self.create_test_user_with_roles(
            email=f"caller-{tag}@example.com",
            roles=["System Manager", "Accounts Manager", "Verenigingen Administrator"],
        ).name
        self.visitor = self.create_test_user_with_roles(
            email=f"member-{tag}@example.com", roles=["Verenigingen Member"]
        ).name
        session = frappe.local.session
        self.addCleanup(self._put_session_back, session.user, session.sid, session.data)

    @staticmethod
    def _put_session_back(user, sid, data):
        frappe.set_user(user)
        frappe.local.session.update({"sid": sid, "data": data})

    def _log_in(self, user):
        frappe.set_user(user)
        frappe.local.session.update({"sid": "sid-4955", "data": frappe._dict(csrf_token="token-4955")})

    def _assert_session_is_of(self, user):
        session = frappe.local.session
        self.assertEqual(
            (session.user, session.sid, dict(session.data)), (user, "sid-4955", {"csrf_token": "token-4955"})
        )

    CONTEXTS = (migration_context, migration_transaction, atomic_migration_operation)

    def test_the_import_blocks_give_the_session_back(self):
        for context in self.CONTEXTS:
            for user in (self.caller, "Administrator"):
                with self.subTest(context=context.__name__, user=user):
                    self._log_in(user)
                    block = context("payment_processing")
                    # Keeps the variables of the block. Without it Python throws them away after the block,
                    # and that also puts the session back when the block itself forgets it.
                    frame = block.gen.gi_frame
                    with block:
                        self.assertEqual(frappe.session.user, "Administrator")
                    self._assert_session_is_of(user)
                    del frame

    def test_the_import_blocks_give_the_session_back_after_an_error(self):
        for context in self.CONTEXTS:
            with self.subTest(context=context.__name__):
                self._log_in(self.caller)
                with self.assertRaises(ZeroDivisionError):
                    with context("payment_processing"):
                        raise ZeroDivisionError
                self._assert_session_is_of(self.caller)

    def test_the_import_blocks_still_refuse_a_user_without_the_role(self):
        for context in self.CONTEXTS:
            with self.subTest(context=context.__name__):
                self._log_in(self.visitor)
                with self.assertRaises(frappe.ValidationError):
                    with context("payment_processing"):
                        self.fail("this user may not do this")
                self._assert_session_is_of(self.visitor)

    def test_an_import_block_inside_another_keeps_both_sessions(self):
        self._log_in(self.caller)
        with atomic_migration_operation("payment_processing"):
            with migration_context("party_creation"):
                pass
            self.assertEqual(frappe.session.user, "Administrator")
        self._assert_session_is_of(self.caller)

    def test_a_document_of_an_import_is_saved_as_administrator(self):
        self._log_in(self.caller)
        bank = frappe.get_doc({"doctype": "Bank", "bank_name": f"Bank 4955 {frappe.generate_hash(length=6)}"})

        validate_and_insert(bank)

        self.assertEqual(bank.owner, "Administrator")
        self._assert_session_is_of(self.caller)

    def test_the_default_mappings_are_saved_as_administrator(self):
        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        assign_role_profile_to_user(self.caller, "Verenigingen Administrator")
        code = f"T{frappe.generate_hash(length=6)}"
        account = _create_expense_account("Porto 4955", code, self.company)
        self.assertEqual(account.root_type, "Expense", "precondition")
        self._log_in(self.caller)

        self.assertTrue(create_default_mappings(self.company)["success"])

        self._assert_session_is_of(self.caller)
        self.assertEqual(
            frappe.get_all(MAPPING, {"account_code": code}, ["owner", "item_code"]),
            [{"owner": "Administrator", "item_code": "Postage Expense"}],
        )

    def test_an_imported_old_membership_is_saved_as_administrator(self):
        doc = _create_stub_import_doc("Procurios Membership Import")
        caches = doc._build_caches()
        caches.type_mapping = {"Jaarlid": self.annual_type.name}
        row = ProcuriosMembershipRow(
            row_number=1,
            debiteur_id="OWN-4955",
            debiteur_naam="Own Switch",
            procurios_type="Jaarlid",
            payment_period="Jaarlijks",
            start_date="2018-01-01",
            dues_rate=20.0,
            procurios_membership_id="OWN-MSHIP-4955",
            status="Cancelled",
            cancellation_date="2020-06-01",
        )
        self._log_in(self.caller)

        status, name = doc._create_historical_membership(row, self.member.name, caches)

        self.assertEqual((status, frappe.db.get_value("Membership", name, "owner")), ("created", "Administrator"))
        self._assert_session_is_of(self.caller)
