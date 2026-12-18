"""#4266: a member may self-edit CONTACT fields only (maintainer ruling 2026-12-17).

The money-relevant Member fields sit at permlevel 1, which the ``Verenigingen Member`` role can
read but not write. Real Member linked to a real portal User (Member.user, role profile), real
whitelisted ``frappe.client.set_value`` and a real ``doc.save`` as that user, then the DB row
is read back. Frappe resets a permlevel-1 field the caller cannot write on save instead of
raising, so "refused" here means "the stored value did not move".

Probe shortcut (stated, per the brief): ``_link_member_to_user`` sets ``Member.user`` with
``save(ignore_permissions=True)`` instead of the Account Creation Request pipeline; the
Member's owner therefore stays the factory user, as in the issue's measurement.
"""

import frappe

from verenigingen.api.member import sepa_api
from verenigingen.services.payment import sepa_mandate_consent as consent_module
from verenigingen.services.payment.sepa_mandate_consent import hash_consent_text
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.portal_self_service_mixin import PortalSelfServiceTestMixin
from verenigingen.utils.validation.iban_validator import generate_test_iban

MONEY_FIELDS_4266 = (
    "iban",
    "bic",
    "bank_account_name",
    "payment_method",
    "mollie_customer_id",
    "mollie_subscription_id",
    "mollie_mandate_id",
    "customer",
    "sepa_mandates",
    "member_since",
    "user",
    "employee",
    "is_aspirant",
)


class TestMemberMoneyFieldsPermlevel4266(PortalSelfServiceTestMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(birth_date="1990-01-01")
        self.user = self._link_member_to_user(self.member)
        other = self.factory.create_user_with_roles(
            email=f"other4266-{self.uid}@example.com", roles=["Verenigingen Member"]
        )
        self.other_user_name = other.name
        self.stored_before = self._stored_4266()

    def _stored_4266(self):
        doc = frappe.get_doc("Member", self.member.name)
        values = {f: doc.get(f) for f in MONEY_FIELDS_4266 if f != "sepa_mandates"}
        values["sepa_mandates"] = [r.sepa_mandate for r in doc.sepa_mandates]
        return values

    def _forged_values_4266(self):
        return {
            "iban": generate_test_iban("TEST", "4266000001"),
            "bic": "FORGDEF1XXX",
            "bank_account_name": "Forged Holder",
            "payment_method": "Cash",
            "mollie_customer_id": "cst_forged4266",
            "mollie_subscription_id": "sub_forged4266",
            "mollie_mandate_id": "mdt_forged4266",
            "customer": "FORGED-CUSTOMER-4266",
            "member_since": "1999-09-09",
            "user": self.other_user_name,
            "employee": "FORGED-EMPLOYEE-4266",
            "is_aspirant": 1,
        }

    def test_set_value_on_the_issue_fields_does_not_change_them(self):
        for field in ("iban", "payment_method", "mollie_customer_id", "bic", "mollie_mandate_id"):
            with self.subTest(field=field):
                forged = self._forged_values_4266()[field]
                with self._as_user(self.user.name):
                    frappe.client.set_value("Member", self.member.name, field, forged)
                self.assertEqual(
                    frappe.db.get_value("Member", self.member.name, field),
                    self.stored_before[field],
                    f"{field} moved through frappe.client.set_value",
                )

    def test_a_full_doc_save_cannot_change_any_money_field(self):
        forged = self._forged_values_4266()
        with self._as_user(self.user.name):
            doc = frappe.get_doc("Member", self.member.name)
            for field, value in forged.items():
                doc.set(field, value)
            doc.append("sepa_mandates", {"sepa_mandate": "FORGED-MANDATE-4266"})
            doc.flags.ignore_links = True  # a dangling forged link must not be what stops the write
            doc.save()
        self.assertEqual(self._stored_4266(), self.stored_before)

    def test_control_the_member_can_still_edit_a_contact_field(self):
        with self._as_user(self.user.name):
            frappe.client.set_value("Member", self.member.name, "contact_number", "+31611114266")
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "contact_number"), "+31611114266")
        self.assertEqual(self._stored_4266(), self.stored_before)

    def test_control_the_member_can_still_read_their_own_money_fields(self):
        stored_iban = generate_test_iban("TEST", "4266000002")
        frappe.db.set_value("Member", self.member.name, "iban", stored_iban)
        with self._as_user(self.user.name):
            read_back = frappe.client.get("Member", self.member.name)
        self.assertEqual(read_back.get("iban"), stored_iban)

    def test_control_the_iban_change_flow_still_updates_the_iban_for_the_member(self):
        new_iban = generate_test_iban("TEST", "4266000003")
        text = consent_module.get_mandate_consent_text()
        with self._as_user(self.user.name):
            result = sepa_api.setup_sepa_direct_debit(
                iban=new_iban,
                account_holder_name="Flow Holder",
                consent=1,
                consent_text_hash=hash_consent_text(text),
            )
        self.assertTrue(result.get("success"), msg=result)
        stored = frappe.db.get_value(
            "Member", self.member.name, ["iban", "bank_account_name", "payment_method"], as_dict=True
        )
        self.assertEqual(stored.bank_account_name, "Flow Holder")
        self.assertEqual(stored.payment_method, "SEPA Direct Debit")
        self.assertEqual(stored.iban.replace(" ", ""), new_iban.replace(" ", ""))
        self.assertTrue(frappe.db.count("Member IBAN History", {"parent": self.member.name}))

    def test_control_staff_roles_can_still_change_the_money_fields(self):
        for role in (
            "Verenigingen Staff",
            "Verenigingen Administrator",
            "System Manager",
            "Verenigingen Webhook User",
        ):
            with self.subTest(role=role):
                suffix = role.replace(" ", "").lower()
                staff = self.factory.create_user_with_roles(
                    email=f"staff4266-{suffix}-{self.uid}@example.com", roles=[role]
                )
                forged = f"cst_{suffix}4266"
                with self._as_user(staff.name):
                    frappe.client.set_value("Member", self.member.name, "mollie_customer_id", forged)
                self.assertEqual(frappe.db.get_value("Member", self.member.name, "mollie_customer_id"), forged)
