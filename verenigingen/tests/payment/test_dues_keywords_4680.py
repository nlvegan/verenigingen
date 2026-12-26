"""
#4680: ``Verenigingen Payments Settings.dues_keywords`` is read by ONE parser.

Real rows throughout: the real settings Single (edited, rolled back by the per-test rollback),
real Member / Donor / Sales Invoice / Payment Entry rows, the real reconciliation filter, the
real classifier rule and the real analytics function ``get_current_year_revenue``.

Probe shortcuts (declared): ``Member.mollie_subscription_id`` and the settings value are set with
``db.set_value`` (plain Data / Small Text fields) instead of driving a Mollie subscription
creation; the Payment Entry is built directly (Member party) and submitted, because no
production flow creates an unlinked Member Payment Entry in a test.
"""

import frappe
from frappe.utils import flt, nowdate

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.page.membership_analytics.membership_analytics import (
    get_current_year_revenue,
)

SETTINGS = "Verenigingen Payments Settings"
COMPANY = "_Test Company"
RECEIVABLE = "Debtors - _TC"
INCOME = "Test Sales Income - _TC"
BLANK_VALUES = (" ", "contributie,", ",,", ", ,", "")


class TestDuesKeywords4680(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self.addCleanup(self._clear_settings_cache_4680)

    @staticmethod
    def _clear_settings_cache_4680():
        frappe.clear_document_cache(SETTINGS, SETTINGS)

    def _set_dues_keywords_4680(self, value, donation=None):
        frappe.db.set_value(SETTINGS, SETTINGS, "dues_keywords", value)
        if donation is not None:
            frappe.db.set_value(SETTINGS, SETTINGS, "donation_keywords", donation)
        self._clear_settings_cache_4680()

    # --- the one parser -------------------------------------------------------------
    def test_parser_table(self):
        from verenigingen.utils.settings_utils import parse_dues_keywords

        table = {
            None: ["contributie"],
            "": ["contributie"],
            " ": ["contributie"],
            ",,": ["contributie"],
            "contributie,": ["contributie"],
            "a,,b": ["a", "b"],
            " Dues ": ["dues"],
            "Contributie, Lidmaatschap": ["contributie", "lidmaatschap"],
        }
        for raw, expected in table.items():
            self.assertEqual(parse_dues_keywords(raw), expected, repr(raw))

    # --- reader 1: Mollie reconciliation ---------------------------------------------
    def _service_4680(self):
        from verenigingen.services.payment.mollie_reconciliation_service import (
            MollieReconciliationService,
        )

        return MollieReconciliationService()

    def test_blank_token_does_not_make_every_subscription_dues(self):
        subs = [{"description": d} for d in ("Donation", "gift", "", "Contributie 2026")]
        for value in BLANK_VALUES:
            self._set_dues_keywords_4680(value)
            picked = [s["description"] for s in self._service_4680()._filter_dues_subscriptions(subs)]
            self.assertEqual(picked, ["Contributie 2026"], repr(value))

    def test_custom_keyword_is_used_and_default_not_added(self):
        self._set_dues_keywords_4680("ledenbijdrage, ")
        subs = [{"description": d} for d in ("Ledenbijdrage 1", "Contributie 2026")]
        picked = [s["description"] for s in self._service_4680()._filter_dues_subscriptions(subs)]
        self.assertEqual(picked, ["Ledenbijdrage 1"])

    # --- reader 1, r14: the app's own subscriptions are selected by what the app stored --
    def test_own_subscriptions_selected_by_stored_link_not_by_text(self):
        self._set_dues_keywords_4680("contributie")
        member = self.create_test_member(
            first_name="Own", last_name=f"Sub{frappe.generate_hash(length=6)}", birth_date="1990-01-01"
        )
        suffix = frappe.generate_hash(length=8)
        linked_id, metadata_id, donation_id, foreign_id, foreign_text_id = (
            f"sub_L{suffix}",
            f"sub_M{suffix}",
            f"sub_D{suffix}",
            f"sub_F{suffix}",
            f"sub_T{suffix}",
        )
        frappe.db.set_value("Member", member.name, "mollie_subscription_id", linked_id)
        subs = [
            # stored on a Member, default-template text that does NOT contain the keyword
            {"id": linked_id, "description": "Contribution payment for member X"},
            # stamped by the app as membership dues
            {
                "id": metadata_id,
                "description": "Contribution payment for member Y",
                "metadata": {"subscription_type": "membership_dues", "member_id": "MEM-Y"},
            },
            # created by the app, but not dues: its text must NOT be keyword matched
            {
                "id": donation_id,
                "description": "Contributie round-up",
                "metadata": {"subscription_type": "donation"},
            },
            # not created by the app: keyword decides
            {"id": foreign_id, "description": "Something else"},
            {"id": foreign_text_id, "description": "Contributie 2027"},
        ]
        picked = {s["id"] for s in self._service_4680()._filter_dues_subscriptions(subs)}
        self.assertEqual(picked, {linked_id, metadata_id, foreign_text_id})

    def test_non_dict_metadata_is_no_metadata(self):
        """Mollie allows metadata to be null, a string or a list: one such foreign subscription
        must not break the whole page, and it still goes through the keyword rule."""
        self._set_dues_keywords_4680("contributie")
        cases = {
            "none": None,
            "empty": {},
            "json_string": '{"subscription_type": "donation"}',
            "plain_text": "just a note",
            "list": ["subscription_type", "donation"],
        }
        subs = [{"id": f"sub_{name}", "description": "Contributie 2027", "metadata": m} for name, m in cases.items()]
        subs.append({"id": "sub_other", "description": "Other thing", "metadata": "x"})
        picked = {s["id"] for s in self._service_4680()._filter_dues_subscriptions(subs)}
        self.assertEqual(picked, {f"sub_{name}" for name in cases})
        # a real dict is still read: app-stamped donation is not keyword matched
        donation = {"id": "sub_d", "description": "Contributie x", "metadata": {"subscription_type": "donation"}}
        self.assertEqual(self._service_4680()._filter_dues_subscriptions([donation]), [])

    def test_donor_stored_subscription_is_not_keyword_matched(self):
        self._set_dues_keywords_4680("contributie")
        donor = self.create_test_donor(donor_name="Own Donor", donor_type="Individual")
        sub_id = f"sub_R{frappe.generate_hash(length=8)}"
        frappe.db.set_value("Donor", donor.name, "mollie_subscription_id", sub_id)
        subs = [{"id": sub_id, "description": "Contributie monthly gift"}]
        self.assertEqual(self._service_4680()._filter_dues_subscriptions(subs), [])

    # --- reader 3: the classifier rule -----------------------------------------------
    def _keyword_map_4680(self):
        from verenigingen.verenigingen_payments.mollie.domain.payment_classification import (
            DescriptionKeywordClassification,
            PaymentType,
        )

        return DescriptionKeywordClassification()._get_keyword_map(), PaymentType

    def test_classifier_blank_dues_means_default_word(self):
        for value in BLANK_VALUES:
            self._set_dues_keywords_4680(value, donation="gift")
            keyword_map, payment_type = self._keyword_map_4680()
            self.assertEqual(keyword_map[payment_type.DUES], ["contributie"], repr(value))
            self.assertEqual(keyword_map[payment_type.DONATION], ["gift"], repr(value))

    def test_classifier_nothing_configured_keeps_both_defaults(self):
        self._set_dues_keywords_4680("", donation="")
        keyword_map, payment_type = self._keyword_map_4680()
        self.assertEqual(keyword_map, {payment_type.DUES: ["contributie"], payment_type.DONATION: ["donation", "donatie"]})

    def test_blank_setting_routes_contributie_to_dues_and_donatie_not(self):
        """Routing level (real router and classifier; only the two processors are recorders).
        With a blank setting the default word applies, so a 'Contributie' payment now goes to
        the dues processor; a 'Donatie' payment does not."""
        from types import SimpleNamespace

        from verenigingen.verenigingen_payments.mollie.domain.payment_classification import (
            PaymentClassifier,
        )
        from verenigingen.verenigingen_payments.mollie.services.payment_type_router import (
            PaymentTypeRouter,
        )

        calls = []

        class _Recorder:
            def __init__(self, name):
                self.name = name

            def process_dues_payment(self, payment_id, payment, alert_staff=False):
                calls.append(("dues", payment_id))
                return {"status": "success"}

            def process_donation_payment(self, payment_id, payment):
                calls.append(("donation", payment_id))
                return {"status": "success"}

        def _pay(pid, description):
            return SimpleNamespace(
                id=pid, description=description, subscription_id=None, customer_id=None, status="paid"
            )

        self._set_dues_keywords_4680(" ", donation="")
        router = object.__new__(PaymentTypeRouter)
        router.classifier = PaymentClassifier()
        router.dues_processor = _Recorder("dues")
        router.donation_processor = _Recorder("donation")
        router.order_processor = _Recorder("order")
        router.route_payment("tr_dues4680", _pay("tr_dues4680", "Contributie 2026 J. Jansen"))
        router.route_payment("tr_don4680", _pay("tr_don4680", "Donatie 2026"))
        self.assertEqual(calls, [("dues", "tr_dues4680"), ("donation", "tr_don4680")])

    # --- reader 2: membership analytics ----------------------------------------------
    def _member_with_customer_4680(self):
        member = self.create_test_member(
            first_name="Ana", last_name=f"Lytics{frappe.generate_hash(length=6)}", birth_date="1990-01-01"
        )
        customer_name = frappe.db.get_value("Customer", {"member": member.name}, "name")
        if not customer_name:
            customer = frappe.new_doc("Customer")
            customer.customer_name = f"AN4680 {frappe.generate_hash(length=8)}"
            customer.customer_type = "Individual"
            customer.customer_group = "Individual"
            customer.territory = "Netherlands"
            customer.member = member.name  # Sales Invoice.member is fetched from customer.member
            customer.insert()
            self.track_doc("Customer", customer.name)
            customer_name = customer.name
        customer = frappe.get_doc("Customer", customer_name)
        return member, customer

    def _submitted_invoice_4680(self, customer, member, rate, flagged):
        currency = frappe.db.get_value("Company", COMPANY, "default_currency")
        cost_center = frappe.db.get_value("Company", COMPANY, "cost_center")
        doc = frappe.get_doc(
            {
                "doctype": "Sales Invoice",
                "company": COMPANY,
                "currency": currency,
                "conversion_rate": 1.0,
                "debit_to": RECEIVABLE,
                "customer": customer.name,
                "member": member.name,
                "posting_date": nowdate(),
                "due_date": nowdate(),
                "is_membership_invoice": 1 if flagged else 0,
                "items": [
                    {
                        "item_name": "Contributie 4680" if flagged else "Consulting 4680",
                        "item_group": "All Item Groups",
                        "qty": 1,
                        "rate": rate,
                        "uom": "Nos",
                        "income_account": INCOME,
                        "cost_center": cost_center,
                    }
                ],
            }
        )
        doc.insert()
        self.track_doc("Sales Invoice", doc.name)
        doc.submit()
        # control: the unflagged invoice really carries the member link the old filter keyed on
        self.assertEqual(frappe.db.get_value("Sales Invoice", doc.name, "member"), member.name)
        return doc

    def _unlinked_member_payment_4680(self, member, amount, remarks, invoice=None):
        doc = frappe.get_doc(
            {
                "doctype": "Payment Entry",
                "payment_type": "Receive",
                "company": COMPANY,
                "party_type": "Member",
                "party": member.name,
                "posting_date": nowdate(),
                "set_posting_time": 1,
                "paid_from": RECEIVABLE,
                "paid_to": "Cash - _TC",
                "paid_amount": amount,
                "received_amount": amount,
                "reference_no": f"R{frappe.generate_hash(length=8)}",
                "reference_date": nowdate(),
                # ERPNext rewrites remarks on every save unless custom_remarks is set
                "custom_remarks": 1,
                "remarks": remarks,
            }
        )
        if invoice:
            doc.append(
                "references",
                {
                    "reference_doctype": "Sales Invoice",
                    "reference_name": invoice.name,
                    "allocated_amount": amount,
                },
            )
        doc.insert()
        self.track_doc("Payment Entry", doc.name)
        doc.submit()
        return doc

    def _figures_4680(self):
        return get_current_year_revenue(int(nowdate()[:4]))["breakdown"]

    def _set_income_account_4680(self, account):
        frappe.db.set_value(SETTINGS, SETTINGS, "dues_income_account", account)
        self._clear_settings_cache_4680()

    def test_analytics_keyword_matches_payment_and_wildcards_are_literal(self):
        for account in ("", INCOME):  # keyword placeholders must line up with and without the GL branch
            with self.subTest(dues_income_account=account):
                self._set_income_account_4680(account)
                self._keyword_matches_payment_and_wildcards_are_literal_4680()

    def _keyword_matches_payment_and_wildcards_are_literal_4680(self):
        member, _customer = self._member_with_customer_4680()
        self._set_dues_keywords_4680("contributie")
        before = self._figures_4680()["direct_payments"]
        self._unlinked_member_payment_4680(member, 37, "Contributie 2026")
        self.assertEqual(self._figures_4680()["direct_payments"] - before, 37)
        # a remark without the keyword is not dues
        self._unlinked_member_payment_4680(member, 11, "gift")
        self.assertEqual(self._figures_4680()["direct_payments"] - before, 37)

        # "%" and "_" inside a keyword are literal characters, not wildcards
        self._set_dues_keywords_4680("100%")
        base = self._figures_4680()["direct_payments"]
        self._unlinked_member_payment_4680(member, 13, "all 100x of it")
        self.assertEqual(self._figures_4680()["direct_payments"], base)
        self._unlinked_member_payment_4680(member, 17, "paid 100% of it")
        self.assertEqual(self._figures_4680()["direct_payments"] - base, 17)
        self._set_dues_keywords_4680("a_b")
        base = self._figures_4680()["direct_payments"]
        self._unlinked_member_payment_4680(member, 19, "axb")
        self.assertEqual(self._figures_4680()["direct_payments"], base)
        self._unlinked_member_payment_4680(member, 23, "xa_bx")
        self.assertEqual(self._figures_4680()["direct_payments"] - base, 23)

    def test_analytics_two_keywords_and_backslash_on_real_rows(self):
        member, _customer = self._member_with_customer_4680()
        for account in ("", INCOME):
            with self.subTest(dues_income_account=account):
                self._set_income_account_4680(account)
                self._set_dues_keywords_4680("contributie, lidmaatschap")
                base = self._figures_4680()["direct_payments"]
                # matches only the SECOND keyword
                self._unlinked_member_payment_4680(member, 59, "Lidmaatschap 2026")
                self.assertEqual(self._figures_4680()["direct_payments"] - base, 59)
                self._unlinked_member_payment_4680(member, 61, "gift")
                self.assertEqual(self._figures_4680()["direct_payments"] - base, 59)
                # a backslash in a keyword is literal
                self._set_dues_keywords_4680("c:\\fee")
                bs = self._figures_4680()["direct_payments"]
                self._unlinked_member_payment_4680(member, 67, "c:fee")
                self.assertEqual(self._figures_4680()["direct_payments"], bs)
                self._unlinked_member_payment_4680(member, 71, "paid c:\\fee today")
                self.assertEqual(self._figures_4680()["direct_payments"] - bs, 71)

    def test_analytics_blank_keyword_does_not_match_every_payment(self):
        self._set_income_account_4680(INCOME)
        member, _customer = self._member_with_customer_4680()
        self._set_dues_keywords_4680(" ")
        before = self._figures_4680()["direct_payments"]
        self._unlinked_member_payment_4680(member, 29, "gift")
        self.assertEqual(self._figures_4680()["direct_payments"], before)
        self._unlinked_member_payment_4680(member, 31, "contributie")
        self.assertEqual(self._figures_4680()["direct_payments"] - before, 31)

    def test_flagged_invoice_counts_once_and_unflagged_member_invoice_not_at_all(self):
        member, customer = self._member_with_customer_4680()
        self._set_dues_keywords_4680("contributie")
        before = self._figures_4680()
        flagged = self._submitted_invoice_4680(customer, member, 41, flagged=True)
        self._submitted_invoice_4680(customer, member, 43, flagged=False)
        # its own Payment Entry says "contributie" too: the invoice must not be counted again
        self._unlinked_member_payment_4680(member, 41, "Contributie paid", invoice=flagged)
        after = self._figures_4680()
        self.assertEqual(flt(after["invoiced_amount"] - before["invoiced_amount"]), 41)
        self.assertEqual(flt(after["direct_payments"] - before["direct_payments"]), 0)

    def test_analytics_two_payments_of_the_same_amount_both_count(self):
        """The query used SUM(DISTINCT paid_amount): equal amounts counted once."""
        self._set_income_account_4680("")
        member, _customer = self._member_with_customer_4680()
        self._set_dues_keywords_4680("contributie")
        before = self._figures_4680()["direct_payments"]
        self._unlinked_member_payment_4680(member, 53, "Contributie A")
        self._unlinked_member_payment_4680(member, 53, "Contributie B")
        self.assertEqual(self._figures_4680()["direct_payments"] - before, 106)
