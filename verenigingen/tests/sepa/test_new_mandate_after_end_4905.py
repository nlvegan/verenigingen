"""An ended mandate that is still Active does not stop a new one (#4905).

With the brake on the daily job, an ended mandate can stay Active for weeks. The PR tells staff to ask the
member for a new mandate meanwhile, so that must work: by the member and by staff.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, global_date_format, today

from verenigingen.api.member import sepa_api
from verenigingen.services.payment.sepa_mandate_consent import get_mandate_consent_text, hash_consent_text
from verenigingen.services.payment.sepa_mandate_manager import (
    get_active_sepa_mandate_choice,
    get_sepa_mandate_manager,
    member_needs_mandate_signature,
)
from verenigingen.templates.pages import my_dues_schedule, payment_dashboard
from verenigingen.tests.fixtures.portal_self_service_mixin import PortalSelfServiceTestMixin
from verenigingen.tests.payment.test_procurios_mandate_import import _empty_skip_counters, _make_mandate_row
from verenigingen.tests.sepa.test_mandate_past_end_date_4905 import EndedMandateBase4905, end_mandate_4905
from verenigingen.tests.support.procurios_import_stubs import _create_stub_import_doc
from verenigingen.verenigingen.doctype.member import member_utils
from verenigingen.verenigingen_payments.api import sepa_mandate_management
from verenigingen.verenigingen_payments.services import sepa_mandate_expiry_service as expiry_service
from verenigingen.verenigingen_payments.services.sepa_batch_processor import SEPABatchProcessor
from verenigingen.verenigingen_payments.utils.mandate_candidates import (
    cancel_active_mandates,
    unambiguous_active_mandate,
)


class NewMandateBase4905(PortalSelfServiceTestMixin, EndedMandateBase4905):
    def _chain_4741(self, *args, **kwargs):
        chain = super()._chain_4741(*args, **kwargs)
        frappe.db.set_value("Member", chain["member"].name, "bank_account_name", "A. Member")
        chain["member"].reload()
        return chain

    def _ended_4905(self, days=-1):
        chain = self._chain_4741("Renew", overdue=True)
        end_mandate_4905(chain["mandate"].name, days)
        return chain

    def _signs_4905(self, chain, iban=None):
        user = self._link_member_to_user(chain["member"])
        with self._as_user(user.name):
            return sepa_api.setup_sepa_direct_debit(
                iban=iban or chain["mandate"].iban,
                account_holder_name="A. Member",
                consent=1,
                consent_text_hash=hash_consent_text(get_mandate_consent_text()),
            )

    def _usable_4905(self, chain):
        return unambiguous_active_mandate(chain["member"].name, "test 4905").mandate

    def _status_of_old_4905(self, chain):
        return frappe.db.get_value("SEPA Mandate", chain["mandate"].name, "status")

    def _monthly_4905(self, chains):
        processor = SEPABatchProcessor()
        select = processor.get_existing_unpaid_sepa_invoices
        customers = {chain["customer"] for chain in chains}
        processor.get_existing_unpaid_sepa_invoices = lambda collection_date: [
            row for row in select(collection_date) if row["customer"] in customers
        ]
        batch = processor.create_dues_collection_batch(today(), verify_invoicing=False)
        return {row.invoice: row.mandate_reference for row in batch.invoices} if batch else {}


class TestStepsOfThePullRequest4905(NewMandateBase4905):
    def test_the_steps_before_deployment(self):
        wrong_date, really_ended, emptied = (self._ended_4905() for _ in range(3))
        # Step: correct a wrong end date, or make it empty. The mandate stays Active.
        for chain, date in ((wrong_date, add_days(today(), 400)), (emptied, None)):
            mandate = frappe.get_doc("SEPA Mandate", chain["mandate"].name)
            mandate.expiry_date = date
            mandate.save()
            self.assertEqual(self._status_of_old_4905(chain), "Active")
        # Step: ask the others for a new mandate. The member enters the same IBAN.
        result = self._signs_4905(really_ended)
        self.assertTrue(result["success"], result)
        self.assertNotEqual(result["mandate_id"], really_ended["mandate"].mandate_id)
        # And everybody is collected, each on the mandate that is right.
        self.assertEqual(
            self._monthly_4905([wrong_date, really_ended, emptied]),
            {
                wrong_date["invoice"].name: wrong_date["mandate"].mandate_id,
                really_ended["invoice"].name: result["mandate_id"],
                emptied["invoice"].name: emptied["mandate"].mandate_id,
            },
        )


class TestMemberSignsAgain4905(NewMandateBase4905):
    def test_the_replaced_mandate_is_expired_and_not_cancelled(self):
        """It ended by itself. Cancelled would also mail the member, and stop a batch that has a row on it."""
        for iban in (None, "NL91ABNA0417164300"):
            with self.subTest(iban=iban):
                chain = self._ended_4905()
                self.assertTrue(self._signs_4905(chain, iban)["success"])
                self.assertEqual(self._status_of_old_4905(chain), "Expired")

    def test_the_dashboard_asks_for_a_signature(self):
        chain = self._ended_4905()
        member = chain["member"].name
        self.assertTrue(member_needs_mandate_signature(member))
        self.assertIsNone(get_active_sepa_mandate_choice(member).mandate)
        end_mandate_4905(chain["mandate"].name, 0)  # its last day
        self.assertFalse(member_needs_mandate_signature(member))
        self.assertEqual(get_active_sepa_mandate_choice(member).mandate.name, chain["mandate"].name)

    def test_renew_in_the_reminder_mail(self):
        """The mail goes out in the last 30 days, while the mandate is still valid."""
        for days, renewed in ((30, True), (0, True), (31, False)):
            with self.subTest(days=days):
                chain = self._ended_4905(days)
                context = frappe._dict(member=chain["member"].name)
                payment_dashboard._add_bank_details_context(context)
                self.assertEqual(context.mandate_ends_soon, renewed)
                result = self._signs_4905(chain)
                self.assertEqual(result["mandate_id"] != chain["mandate"].mandate_id, renewed, result)
                self.assertEqual(self._usable_4905(chain).mandate_id, result["mandate_id"])

    def test_the_dashboard_offers_the_form_when_the_mandate_ends_soon(self):
        chain = self._ended_4905(10)
        path = frappe.get_app_path("verenigingen", "templates", "pages", "payment_dashboard.html")
        with open(path) as handle:
            card = handle.read().split("<!-- SEPA Direct Debit Card -->")[1].split("<!-- Mollie Card -->")[0]
        for days, shown in ((10, True), (100, False)):
            end_mandate_4905(chain["mandate"].name, days)
            context = frappe._dict(member=chain["member"].name)
            payment_dashboard._add_bank_details_context(context)
            html = frappe.render_template(card, context)
            self.assertEqual('id="sepa-renew-notice"' in html, shown)
            self.assertEqual('onclick="showBankSetupForm()"' in html, shown)
            self.assertEqual(global_date_format(add_days(today(), days)) in html, shown)

    def test_the_dues_page_names_the_right_payment_method(self):
        chain = self._ended_4905()
        user = self._link_member_to_user(chain["member"])
        for days, method in ((-1, "Bank Transfer"), (0, "SEPA Direct Debit")):
            end_mandate_4905(chain["mandate"].name, days)
            with self._as_user(user.name):
                context = my_dues_schedule.get_context(frappe._dict())
            self.assertEqual(context.payment_method, method)

    def test_an_open_ended_mandate_is_kept(self):
        chain = self._chain_4741("Keep")
        self.assertEqual(self._signs_4905(chain)["mandate_id"], chain["mandate"].mandate_id)


class TestStaffMakesANewOne4905(NewMandateBase4905):
    def test_in_the_desk_form(self):
        chain = self._ended_4905()
        new = frappe.copy_doc(frappe.get_doc("SEPA Mandate", chain["mandate"].name))
        new.update({"mandate_id": f"NEW-{frappe.generate_hash(length=8)}", "expiry_date": None})
        new.insert()
        self.assertEqual(new.status, "Active")
        self.assertEqual(self._usable_4905(chain).name, new.name)
        third = frappe.copy_doc(new)
        third.mandate_id = f"THIRD-{frappe.generate_hash(length=8)}"
        with self.assertRaisesRegex(frappe.ValidationError, new.mandate_id):
            third.insert()

    def test_from_the_member_form(self):
        chain = self._ended_4905()
        member, iban = chain["member"].name, chain["mandate"].iban
        self.assertIsNone(sepa_api.get_active_sepa_mandate(member, iban), "it would hide the button")
        self.assertTrue(member_utils.need_new_mandate(member, iban)["need_new"])
        self.assertEqual(member_utils.check_and_handle_sepa_mandate(member, iban)["action"], "create_new")
        result = sepa_api.create_and_link_mandate_enhanced(member, iban=iban, account_holder_name="A. Member")
        self.assertTrue(result["success"], result)
        self.assertEqual(self._usable_4905(chain).mandate_id, result["mandate_id"])
        self.assertEqual(self._status_of_old_4905(chain), "Expired")

    def test_through_the_manager_and_the_maintenance_button(self):
        for make in (
            lambda member, iban: get_sepa_mandate_manager().create_mandate(member, iban).valid,
            lambda member, _iban: sepa_mandate_management.fix_specific_member_sepa_mandate(member)["success"],
        ):
            chain = self._ended_4905()
            member, iban = chain["member"].name, chain["mandate"].iban
            frappe.db.set_value("Member", member, {"iban": iban, "payment_method": "SEPA Direct Debit"})
            self.assertFalse(get_sepa_mandate_manager().has_active_mandate(member))
            self.assertTrue(make(member, iban))

    def _import_4905(self, days):
        """What a Procurios import of a new mandate needs, for a member whose mandate ends in `days`."""
        chain = self._ended_4905(days)
        number = f"P{frappe.generate_hash(length=8)}"
        frappe.db.set_value("Member", chain["member"].name, "procurios_id", number)
        doc = _create_stub_import_doc("Procurios Mandate Import")
        caches, counters = doc._build_caches(), _empty_skip_counters()

        def run(mandate_id, **values):
            row = _make_mandate_row(mandate_id=f"{mandate_id}{number}", debiteur_id=number, **values)
            status, _name = doc._process_single_row(row, [], caches, counters)
            return status, counters["conflict"], counters["error"]

        return run, chain["member"].name, caches

    def test_in_the_procurios_import(self):
        run, _member, _caches = self._import_4905(0)
        self.assertEqual(run("A"), ("skipped", 1, 0))
        run, member, caches = self._import_4905(-1)
        self.assertEqual(run("A"), ("created", 0, 0))
        # The new one is a conflict for the next row, and no longer once it is cancelled.
        self.assertEqual(run("B"), ("skipped", 1, 0))
        self.assertEqual(run("A", cancelled_date=today()), ("updated", 1, 0))
        self.assertNotIn(member, caches.members_with_active_mandate)

    def test_the_check_for_differences_reports_it_as_missing(self):
        for days, missing in ((-1, 1), (0, 0)):
            chain = self._ended_4905(days)
            member = frappe.db.get_value(
                "Member", chain["member"].name, ["name", "full_name", "iban", "bank_account_name"], as_dict=True
            )
            results = {"missing_mandates": [], "iban_mismatches": [], "name_mismatches": [], "auto_fixed": [], "errors": []}
            get_sepa_mandate_manager()._check_member_mandate_discrepancies(
                member.update(iban=member.iban or chain["mandate"].iban), results
            )
            self.assertEqual(len(results["missing_mandates"]), missing)

    def test_a_suspending_replacement_expires_an_ended_one(self):
        ended, valid = self._ended_4905(), self._chain_4741("Valid")
        for chain, status in ((ended, "Expired"), (valid, "Suspended")):
            cancel_active_mandates(chain["member"].name, "test 4905", new_status="Suspended")
            self.assertEqual(self._status_of_old_4905(chain), status)

    def test_the_job_later_expires_the_old_one_only(self):
        chain = self._ended_4905()
        new = frappe.copy_doc(frappe.get_doc("SEPA Mandate", chain["mandate"].name))
        new.update({"mandate_id": f"NEW-{frappe.generate_hash(length=8)}", "expiry_date": None})
        new.insert()
        # Mock justified: the message would be an e-mail.
        with patch.object(expiry_service, "notify_administrators") as notify:
            self.assertTrue(expiry_service._expire(chain["mandate"].name, add_days(today(), -1)))
            notify.assert_not_called()
        self.assertEqual(self._status_of_old_4905(chain), "Expired")
        self.assertEqual(self._usable_4905(chain).name, new.name)
