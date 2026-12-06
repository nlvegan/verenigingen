"""#3437: the #3240 newest-N trim also holds for fee_change_history, volunteer_expenses, donor_history.

These three managers kept `history_list[:max_entries]` (the first N in drain order).
Each test drives the factory manager the production caller uses, against a real
Member / Donor, with rows drained oldest-first so the newest row arrives LAST (the
order the legacy trim drops). `max_entries` is lowered to 3 to keep the run short;
the factory's own cap is asserted separately. Rows are read back from the DB.
"""

import random

import frappe
from frappe.utils import add_days, now_datetime, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.utils.member_financial_history_manager import (
    get_donor_history_manager,
    get_expense_history_manager,
    get_fee_change_history_manager,
)

CAP_3437 = 3


class TestHistoryTrimKeepsNewest3437(EnhancedTestCase):
    def _member_3437(self, suffix):
        member = self.create_test_member(
            first_name=f"Trim{suffix}", last_name="Three437", email=f"trim3437.{suffix}@example.com"
        )
        member.reload()
        return member

    def _persisted_3437(self, child_doctype, parent, fields):
        return frappe.get_all(
            child_doctype,
            filters={"parent": parent},
            fields=fields + ["idx"],
            order_by="idx asc",
        )

    # --- fee_change_history -------------------------------------------------
    def _fee_change_rows_3437(self, hours_ago):
        base = now_datetime()
        return [
            {
                "change_date": frappe.utils.add_to_date(base, hours=-h),
                "old_dues_rate": 10.0,
                "new_dues_rate": 11.0 + n,
                "change_type": "Manual Adjustment",
                "reason": f"row {n}",
                "changed_by": "Administrator",
            }
            for n, h in enumerate(hours_ago)
        ]

    def _drain_fee_changes_3437(self, member, rows):
        manager = get_fee_change_history_manager(member)
        manager.max_entries = CAP_3437
        for n, data in enumerate(rows):
            ok = manager.add_or_update_entry(f"fee_{n}", lambda data=data: data, "change_date")
            self.assertTrue(ok, "fee change write failed; nothing below is meaningful")

    def test_fee_change_history_keeps_the_newest_rows_drained_oldest_first(self):
        # NOTE: the exact newest-first order asserted below comes from #3973's front-insert
        # mechanics, not from a promise of the trim (#3437 keeps survivors' order). Fixing #3973 may
        # change it; what this test protects is WHICH rows survive.
        member = self._member_3437("fee")
        # Hours ago; all within ONE calendar day is not guaranteed, so use whole days too.
        rows = self._fee_change_rows_3437([24 * d for d in (9, 7, 5, 3, 1)])  # oldest -> newest
        self._drain_fee_changes_3437(member, rows)
        kept = self._persisted_3437("Member Fee Change History", member.name, ["reason"])
        self.assertEqual([r.reason for r in kept], ["row 4", "row 3", "row 2"], "newest 3, newest first")
        self.assertEqual([r.idx for r in kept], [1, 2, 3])

    def test_fee_change_same_day_rows_rank_by_full_timestamp_not_drain_order(self):
        member = self._member_3437("feeday")
        # Control: rows within ~1 minute of each other, so getdate() ties them all.
        stamp = now_datetime().replace(microsecond=0)
        rows = self._fee_change_rows_3437([0, 0, 0, 0, 0])
        for n, row in enumerate(rows):
            row["change_date"] = frappe.utils.add_to_date(stamp, seconds=n)  # row 4 newest
        shuffled = list(rows)
        random.Random(3437).shuffle(shuffled)
        self._drain_fee_changes_3437(member, shuffled)
        kept = self._persisted_3437("Member Fee Change History", member.name, ["reason"])
        # WHICH rows survive is the point. On this path the stored order is undefined until #3973
        # (add_or_update_entry front-inserts without renumbering idx), so it is not asserted.
        self.assertEqual(sorted(r.reason for r in kept), ["row 2", "row 3", "row 4"])

    def test_the_factories_keep_their_real_caps(self):
        member = self._member_3437("caps")
        self.assertEqual(get_fee_change_history_manager(member).max_entries, 50)
        self.assertEqual(get_expense_history_manager(member).max_entries, 30)
        self.assertEqual(get_donor_history_manager(member).max_entries, 30)

    # --- donor_history ------------------------------------------------------
    def test_donor_history_keeps_the_newest_donations_drained_oldest_first(self):
        # NOTE: the exact newest-first order asserted below comes from #3973's front-insert
        # mechanics, not from a promise of the trim (#3437 keeps survivors' order). Fixing #3973 may
        # change it; what this test protects is WHICH rows survive.
        donor = self.create_test_donor(donor_name="Trim3437 Donor")
        days_ago = [9, 7, 5, 3, 1]  # oldest -> newest, also the drain order
        # Created NEWEST first so the newest donation has the LOWEST name: a fix that
        # ranked by the id column (or ignored dates) would then keep the wrong rows.
        by_age = {
            d: self.create_test_donation(donor=donor.name, donation_date=add_days(today(), -d))
            for d in reversed(days_ago)
        }
        donations = [by_age[d] for d in days_ago]
        donor.reload()
        # Start from the state the Mollie webhook sees: a donor whose history we control.
        donor.set("donor_history", [])
        donor.save()
        manager = get_donor_history_manager(donor)
        manager.max_entries = CAP_3437
        for donation, d in zip(donations, days_ago):
            ok = manager.add_or_update_entry(
                donation.name,
                lambda donation=donation, d=d: {
                    "donation_reference": donation.name,
                    "donation_date": add_days(today(), -d),
                    "donation_amount": 10.0,
                    "donation_status": "One-time",
                    "payment_method": "Mollie",
                    "paid": 1,
                },
                "donation_reference",
            )
            self.assertTrue(ok, "donor history write failed; nothing below is meaningful")
        kept = self._persisted_3437("Donation History", donor.name, ["donation_reference"])
        self.assertEqual(
            [r.donation_reference for r in kept],
            [d.name for d in reversed(donations)][:CAP_3437],
            "newest 3 donations by donation_date, newest first",
        )
        self.assertEqual([r.idx for r in kept], [1, 2, 3])

    # --- volunteer_expenses -------------------------------------------------
    def _expense_claim_3437(self, employee, company, posting_date):
        expense_acct = frappe.db.get_value(
            "Account", {"account_type": "Expense Account", "company": company, "is_group": 0}, "name"
        )
        payable = frappe.db.get_value(
            "Account", {"account_type": "Payable", "company": company, "is_group": 0}, "name"
        )
        if not expense_acct or not payable:
            self.skipTest("No expense/payable accounts available")
        claim = frappe.get_doc(
            {
                "doctype": "Expense Claim",
                "employee": employee,
                "company": company,
                "custom_organization_type": "National",
                "posting_date": posting_date,
                "currency": "EUR",
                "exchange_rate": 1,
                "payable_account": payable,
                "expenses": [
                    {
                        "expense_type": "Food",
                        "amount": 12.5,
                        "sanctioned_amount": 12.5,
                        "expense_date": posting_date,
                        "default_account": expense_acct,
                    }
                ],
            }
        ).insert()
        self._track_test_document("Expense Claim", claim.name, priority=6)
        return claim

    def test_volunteer_expenses_keep_the_newest_claims_drained_oldest_first(self):
        # NOTE: the exact newest-first order asserted below comes from #3973's front-insert
        # mechanics, not from a promise of the trim (#3437 keeps survivors' order). Fixing #3973 may
        # change it; what this test protects is WHICH rows survive.
        from verenigingen.services.volunteer.expense_history_entry_builder import ExpenseHistoryEntryBuilder

        company = get_eur_test_company()
        employee = frappe.get_doc(
            {
                "doctype": "Employee",
                "first_name": f"T3437{frappe.generate_hash(length=5)}",
                "gender": "Other",
                "date_of_birth": "1990-01-01",
                "date_of_joining": "2020-01-01",
                "status": "Active",
                "company": company,
            }
        ).insert()
        self._track_test_document("Employee", employee.name, priority=2)
        member = self._member_3437("exp")
        days_ago = [9, 7, 5, 3, 1]  # oldest -> newest, also the drain order
        # Created NEWEST first (lowest name = newest date), drained oldest first.
        by_age = {
            d: self._expense_claim_3437(employee.name, company, add_days(today(), -d))
            for d in reversed(days_ago)
        }
        claims = [by_age[d] for d in days_ago]

        manager = get_expense_history_manager(member)
        manager.max_entries = CAP_3437
        for claim in claims:
            ok = manager.add_or_update_entry(
                claim.name,
                lambda claim=claim: ExpenseHistoryEntryBuilder.build_from_expense_doc(claim, member.name),
                "expense_claim",
            )
            self.assertTrue(ok, "expense history write failed; nothing below is meaningful")
        kept = self._persisted_3437("Member Volunteer Expenses", member.name, ["expense_claim"])
        self.assertEqual(
            [r.expense_claim for r in kept],
            [c.name for c in reversed(claims)][:CAP_3437],
            "newest 3 claims by posting_date, newest first",
        )


class TestProductionCallers3437(EnhancedTestCase):
    """The production entry points, not the factory managers."""

    def test_the_mollie_webhook_keeps_the_newest_donations_at_the_real_cap(self):
        """Drives `_update_donor_record` (the real Mollie webhook writer) with more donations than
        the real cap of 30, drained oldest first. Reverting its manager to one without a
        date_field keeps the OLDEST 30 rows instead. Donations are created newest first so
        the id tie-break cannot stand in for the date."""
        from types import SimpleNamespace

        from verenigingen.verenigingen_payments.mollie.services.webhook_wrapper_service_unified import (
            UnifiedWebhookWrapperService,
        )

        donor = self.create_test_donor(donor_name="Trim3437 Webhook Donor")
        days_ago = list(range(33, 0, -1))  # 33 donations, oldest first
        by_age = {
            d: self.create_test_donation(donor=donor.name, donation_date=add_days(today(), -d))
            for d in reversed(days_ago)
        }
        donor.reload()
        donor.set("donor_history", [])
        donor.save()  # the Donation hooks already wrote rows; start from the webhook's own state
        service = UnifiedWebhookWrapperService()
        for d in days_ago:
            donation = by_age[d]
            ok = service._update_donor_record(
                SimpleNamespace(donor=donor.name, name=donation.name, amount=10, donation_date=None),
                {
                    "id": f"tr_3437_{d}",
                    "paid_at": f"{add_days(today(), -d)}T10:00:00+00:00",
                    "metadata": {},
                    "amount": {"value": "10.00", "currency": "EUR"},
                },
            )
            self.assertTrue(ok, "webhook donor update failed; nothing below is meaningful")
        kept = frappe.get_all(
            "Donation History",
            filters={"parent": donor.name},
            fields=["donation_reference", "idx"],
            order_by="idx asc",
        )
        newest_30 = [by_age[d].name for d in range(1, 31)]
        # Which rows survive is the point. The stored order on this path is undefined until #3973,
        # so it is not asserted.
        self.assertEqual(sorted(r.donation_reference for r in kept), sorted(newest_30), "the newest 30")
        self.assertEqual([r.idx for r in kept], list(range(1, 31)))

    def test_adding_a_fee_change_to_a_full_history_keeps_the_new_entry(self):
        """`MemberFeeChangeHistoryService.add_fee_change_to_history` appended at the end and then
        sliced [:50], so at the cap the entry it had just added was the one dropped."""
        from verenigingen.services.member.history.member_fee_change_history_service import (
            get_member_fee_change_history_service,
        )

        member = self.create_test_member(
            first_name="Trim3437", last_name="FeeSvc", email="trim3437.feesvc@example.com"
        )
        member.reload()
        member.set("fee_change_history", [])
        base = now_datetime()
        # The service appends, so a real history is oldest first: n=0 is the OLDEST row.
        for n in range(50):
            member.append(
                "fee_change_history",
                {
                    "change_date": frappe.utils.add_to_date(base, days=-(50 - n)),
                    "old_dues_rate": 10.0,
                    "new_dues_rate": 11.0,
                    "change_type": "Manual Adjustment",
                    "reason": f"existing {n}",
                    "changed_by": "Administrator",
                },
            )
        get_member_fee_change_history_service().add_fee_change_to_history(
            member,
            {
                "change_date": base,
                "name": None,
                "dues_rate": 12.0,
                "old_dues_rate": 11.0,
                "change_type": "Fee Adjustment",
                "reason": "the newest change",
                "changed_by": "Administrator",
            },
        )
        reasons = [r.reason for r in member.fee_change_history]
        # The oldest row goes, the new entry stays, and the rest keep the append order
        # that readers rely on (history[-1] is the latest change).
        expected = [f"existing {n}" for n in range(1, 50)] + ["the newest change"]
        self.assertEqual(reasons, expected)
        self.assertEqual([r.idx for r in member.fee_change_history], list(range(1, 51)))

    def test_trim_keeps_the_survivors_order_3437(self):
        """The trim drops the oldest rows but does not re-sort the ones it keeps.

        The first #3437 version re-sorted fee_change_history newest first on every
        write, so `fee_change_history[-1]` (read as "the latest change", e.g. by
        test_membership_type_change_integration) became the OLDEST row.
        """
        member = self.create_test_member(
            first_name="Trim3437", last_name="Order", email="trim3437.order@example.com"
        )
        member.reload()
        base = now_datetime()
        # Writer order deliberately NOT sorted either way: row 4 newest, row 0 oldest.
        writer_order = [3, 0, 4, 1, 2]
        member.set("fee_change_history", [])
        for n in writer_order:
            member.append(
                "fee_change_history",
                {
                    "change_date": frappe.utils.add_to_date(base, days=-(5 - n)),
                    "old_dues_rate": 10.0,
                    "new_dues_rate": 11.0 + n,
                    "change_type": "Manual Adjustment",
                    "reason": f"row {n}",
                    "changed_by": "Administrator",
                },
            )
        manager = get_fee_change_history_manager(member)

        # Under the cap nothing moves.
        manager._trim_history()
        self.assertEqual([r.reason for r in member.fee_change_history], [f"row {n}" for n in writer_order])

        # Over the cap the two oldest (row 0, row 1) go; the rest keep their places.
        manager.max_entries = CAP_3437
        manager._trim_history()
        self.assertEqual([r.reason for r in member.fee_change_history], ["row 3", "row 4", "row 2"])
        self.assertEqual([r.idx for r in member.fee_change_history], [1, 2, 3])
