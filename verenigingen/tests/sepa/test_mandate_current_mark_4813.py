"""The "current" mark of a mandate follows that mandate, not the other mandates of the member (#4813).

A member can have one active mandate per purpose (#584): one for the dues and one for donations. The
mark on ``Member SEPA Mandate Link`` used to be cleared on every other mandate when one was created or
checked, and the member search and dashboard took the member's IBAN from whichever mandate had it.
"""

import xml.etree.ElementTree as ET
from itertools import product

import frappe
from frappe.utils import add_days, formatdate, today

from verenigingen.services.member_merge_service import MemberMergeService
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_mandate_purpose_scoped_resolution import PurposeScopedChainFixture
from verenigingen.tests.sepa.test_sepa_sequence_type_compliance import _q, _SEPASeqBase
from verenigingen.tests.support.termination_request import execute_real_termination
from verenigingen.utils.member_performance_optimizer import member_optimizer
from verenigingen.verenigingen.doctype.member import member_utils
from verenigingen.verenigingen_payments.api import sepa_batch_ui
from verenigingen.verenigingen_payments.api.dd_batch_optimizer import get_eligible_invoices_for_batching
from verenigingen.verenigingen_payments.api.sepa_mandate_management import (
    detect_sepa_mandate_inconsistencies,
    periodic_sepa_mandate_child_table_sync,
)
from verenigingen.verenigingen_payments.page.sepa_mandate_diagnostics.sepa_mandate_diagnostics import (
    fix_member_mandate_issues,
    get_mandate_issues,
)
from verenigingen.verenigingen_payments.report.sepa_mandate_issues import sepa_mandate_issues
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import get_sepa_xml_adapter

DUES_IBAN = "NL91ABNA0417164300"
DONATION_IBAN = "NL02ABNA0123456789"
OTHER_IBAN = "NL39RABO0300065264"


def _plain(iban):
    return (iban or "").replace(" ", "")


class _TwoMandates4813(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(
            first_name="CurrentMark", last_name=f"T{frappe.generate_hash(length=8)}"
        )

    def _mandate(self, iban, memberships=0, donations=0, **values):
        return self.create_test_sepa_mandate(
            member=self.member.name,
            iban=iban,
            used_for_memberships=memberships,
            used_for_donations=donations,
            **values,
        )

    def _both(self):
        return self._mandate(DUES_IBAN, memberships=1), self._mandate(DONATION_IBAN, donations=1)

    def _marks(self):
        """{mandate: (status, mark)} from the database; one row per mandate."""
        rows = frappe.get_all(
            "Member SEPA Mandate Link",
            filters={"parent": self.member.name, "parenttype": "Member"},
            fields=["sepa_mandate", "status", "is_current"],
        )
        marks = {row.sepa_mandate: (row.status, row.is_current) for row in rows}
        self.assertEqual(len(marks), len(rows), f"a mandate is linked twice: {rows}")
        return marks

    def _link_again(self, mandate):
        self.member.reload()
        self.member.append(
            "sepa_mandates", {"sepa_mandate": mandate.name, "sepa_mandate_doctype": "SEPA Mandate"}
        )
        self.member.save()
        links = {"parent": self.member.name, "sepa_mandate": mandate.name, "is_current": 1}
        self.assertEqual(frappe.db.count("Member SEPA Mandate Link", links), 2)

    def _set_mark(self, mandate, value):
        frappe.db.set_value(
            "Member SEPA Mandate Link", {"parent": self.member.name, "sepa_mandate": mandate}, "is_current", value
        )


class TestTheMarkFollowsTheMandate4813(_TwoMandates4813):
    def test_creating_a_membership_mandate_keeps_the_donation_mandate_current(self):
        donation = self._mandate(DONATION_IBAN, donations=1)
        dues = member_utils.create_and_link_mandate(self.member.name, DUES_IBAN)
        self.assertEqual(self._marks(), {donation.name: ("Active", 1), dues: ("Active", 1)})

    def test_creating_a_donation_mandate_keeps_the_membership_mandate_current(self):
        dues = self._mandate(DUES_IBAN, memberships=1)
        donation = member_utils.create_and_link_mandate(
            self.member.name, DONATION_IBAN, used_for_memberships=0, used_for_donations=1
        )
        self.assertEqual(self._marks(), {dues.name: ("Active", 1), donation: ("Active", 1)})

    def test_checking_the_membership_mandate_keeps_the_donation_mandate_current(self):
        dues, donation = self._both()
        self._set_mark(dues.name, 0)
        result = member_utils.check_and_handle_sepa_mandate(self.member.name, DUES_IBAN)
        self.assertEqual(result, {"action": "use_existing", "mandate": dues.name})
        self.assertEqual(self._marks(), {dues.name: ("Active", 1), donation.name: ("Active", 1)})

    def test_a_replacement_takes_the_mark_from_the_same_purpose_only(self):
        old, donation = self._both()
        new = member_utils.create_and_link_mandate(self.member.name, OTHER_IBAN)
        self.assertEqual(
            self._marks(), {old.name: ("Suspended", 0), donation.name: ("Active", 1), new: ("Active", 1)}
        )

    def test_a_mandate_for_both_purposes_is_replaced_as_a_whole(self):
        both = self._mandate(DUES_IBAN, memberships=1, donations=1)
        new = member_utils.create_and_link_mandate(self.member.name, OTHER_IBAN)
        self.assertEqual(self._marks(), {both.name: ("Suspended", 0), new: ("Active", 1)})
        self.assertEqual(
            frappe.db.get_value("SEPA Mandate", new, ["used_for_memberships", "used_for_donations"]), (1, 1)
        )

    def test_a_status_change_moves_only_the_mark_of_that_mandate(self):
        for changed, other in ((0, 1), (1, 0)):
            pair = self._both()
            for status, mark in (("Suspended", 0), ("Active", 1), ("Cancelled", 0)):
                with self.subTest(changed=changed, status=status):
                    pair[changed].reload()
                    pair[changed].status = status
                    pair[changed].save()
                    marks = self._marks()
                    self.assertEqual(marks[pair[changed].name], (status, mark))
                    self.assertEqual(marks[pair[other].name], ("Active", 1))
            pair[other].reload()
            pair[other].status = "Cancelled"
            pair[other].save()

    def test_an_expired_mandate_loses_only_its_own_mark(self):
        dues, donation = self._both()
        frappe.db.set_value("SEPA Mandate", dues.name, "expiry_date", add_days(today(), -1))
        dues.reload()
        dues.save()
        self.assertEqual(self._marks(), {dues.name: ("Expired", 0), donation.name: ("Active", 1)})

    def test_the_order_of_saving_does_not_matter(self):
        for order in ((0, 1), (1, 0)):
            pair = self._both()
            for index in order:
                pair[index].reload()
                pair[index].save()
            with self.subTest(order=order):
                marks = self._marks()
                self.assertEqual([marks[m.name] for m in pair], [("Active", 1)] * 2)
            for mandate in pair:
                mandate.reload()
                mandate.status = "Cancelled"
                mandate.save()

    def test_a_termination_takes_both_marks(self):
        dues, donation = self._both()
        execute_real_termination(self, self.member.name, today())
        self.assertEqual(self._marks(), {dues.name: ("Cancelled", 0), donation.name: ("Cancelled", 0)})

    def test_a_merge_leaves_the_marks_of_the_remaining_member(self):
        dues, donation = self._both()
        source = self.create_test_member(
            first_name="CurrentMark", last_name=f"S{frappe.generate_hash(length=8)}"
        )
        self.create_test_sepa_mandate(member=source.name, iban=OTHER_IBAN)
        result = MemberMergeService().execute_merge(source.name, self.member.name, {"last_name": "source"})
        self.assertTrue(result["success"])
        self.assertEqual(self._marks(), {dues.name: ("Active", 1), donation.name: ("Active", 1)})


class TestAWrongMarkIsRepaired4813(_TwoMandates4813):
    """Marks that were cleared before this fix. No daily job rewrites them."""

    def _with_wrong_marks(self):
        dues, donation = self._both()
        cancelled = self._mandate(OTHER_IBAN, donations=1, status="Draft")
        cancelled.status = "Cancelled"
        cancelled.save()
        self._set_mark(donation.name, 0)
        self._set_mark(cancelled.name, 1)
        right = {
            dues.name: ("Active", 1),
            donation.name: ("Active", 1),
            cancelled.name: ("Cancelled", 0),
        }
        self.assertNotEqual(self._marks(), right)
        return right

    def test_the_next_save_of_the_member_repairs_it(self):
        right = self._with_wrong_marks()
        frappe.get_doc("Member", self.member.name).save()
        self.assertEqual(self._marks(), right)

    def test_nobody_can_set_it_by_hand(self):
        right = self._with_wrong_marks()
        member = frappe.get_doc("Member", self.member.name)
        for row in member.sepa_mandates:
            row.is_current = 0
        member.save()
        self.assertEqual(self._marks(), right)
        self.assertTrue(frappe.get_meta("Member SEPA Mandate Link").get_field("is_current").read_only)

    def test_the_diagnostics_page_lists_it_and_its_fix_button_repairs_it(self):
        right = self._with_wrong_marks()
        self.assertIn(self.member.name, self._outdated())
        self.assertTrue(fix_member_mandate_issues(self.member.name)["success"])
        self.assertEqual(self._marks(), right)
        self.assertNotIn(self.member.name, self._outdated())

    def test_each_wrong_mark_is_listed_on_its_own(self):
        dues, _donation = self._both()
        self._set_mark(dues.name, 0)
        self.assertIn(self.member.name, self._outdated())
        self._set_mark(dues.name, 1)
        self.assertNotIn(self.member.name, self._outdated())

    def _difference_shown(self):
        """What the page data and the report say about the one outdated row of this member."""
        rows = [
            m
            for m in get_mandate_issues()["issues"]["outdated_child_table_data"]["members"]
            if m["member_id"] == self.member.name
        ]
        columns, data, *_rest = sepa_mandate_issues.execute({"issue_type": "outdated_child_table_data"})
        self.assertIn("differences", [c["fieldname"] for c in columns])
        reported = [r["differences"] for r in data if r["member_id"] == self.member.name]
        self.assertEqual(reported, [m["differences"] for m in rows])
        self.assertEqual(len(rows), 1)
        return reported[0]

    def test_page_and_report_say_what_is_wrong(self):
        dues = self._mandate(DUES_IBAN, memberships=1)
        self._set_mark(dues.name, 0)
        self.assertEqual(self._difference_shown(), "Is Current: No, should be Yes")
        link = {"parent": self.member.name, "sepa_mandate": dues.name}
        frappe.db.set_value("Member SEPA Mandate Link", link, {"is_current": 1, "status": "Suspended"})
        self.assertEqual(self._difference_shown(), "Status: Suspended, should be Active")
        frappe.db.set_value("Member SEPA Mandate Link", link, {"is_current": 0, "status": "Active"})
        frappe.db.set_value("Member SEPA Mandate Link", link, {"mandate_reference": "WRONG-4813"})
        self.assertEqual(
            self._difference_shown(),
            f"Mandate Reference: WRONG-4813, should be {dues.mandate_id}; Is Current: No, should be Yes",
        )

    def test_page_and_report_say_which_date_is_wrong(self):
        dues = self._mandate(DUES_IBAN, memberships=1)
        frappe.db.set_value("SEPA Mandate", dues.name, {"sign_date": "2026-02-01", "expiry_date": "2099-02-01"})
        frappe.db.set_value(
            "Member SEPA Mandate Link",
            {"parent": self.member.name, "sepa_mandate": dues.name},
            {"valid_from": "2026-01-01", "valid_until": "2099-01-01"},
        )
        self.assertEqual(
            self._difference_shown(),
            f"Valid From: {formatdate('2026-01-01')}, should be {formatdate('2026-02-01')}; "
            f"Valid Until: {formatdate('2099-01-01')}, should be {formatdate('2099-02-01')}",
        )

    def _outdated(self):
        return {m["member_id"] for m in get_mandate_issues()["issues"]["outdated_child_table_data"]["members"]}


class TestReadersOfTheMark4813(_TwoMandates4813):
    def _search(self):
        rows = member_optimizer.bulk_load_members_optimized({"search_term": self.member.last_name}, 50)
        self.assertEqual([row.name for row in rows], [self.member.name])
        return rows[0]

    def _dashboard(self):
        member_optimizer.clear_member_cache(self.member.name)
        return member_optimizer.get_member_dashboard_cached(self.member.name)

    def _mandate_alerts(self, dashboard):
        return [a["message"] for a in dashboard["dashboard_alerts"] if "mandate" in a["message"]]

    def _assert_shows(self, mandate, iban):
        found = self._search()
        self.assertEqual((found.current_mandate, _plain(found.iban), found.mandate_status), (mandate, iban, "Active"))
        dashboard = self._dashboard()
        self.assertEqual((_plain(dashboard["iban"]), dashboard["mandate_status"]), (iban, "Active"))
        self.assertEqual(self._mandate_alerts(dashboard), [])

    def test_search_and_dashboard_show_the_dues_account_whatever_the_marks_say(self):
        for dues_first in (True, False):
            if dues_first:
                dues, donation = self._both()
            else:
                donation = self._mandate(DONATION_IBAN, donations=1)
                dues = self._mandate(DUES_IBAN, memberships=1)
            for dues_mark, donation_mark in product((0, 1), repeat=2):
                with self.subTest(dues_first=dues_first, dues=dues_mark, donation=donation_mark):
                    self._set_mark(dues.name, dues_mark)
                    self._set_mark(donation.name, donation_mark)
                    self._assert_shows(dues.name, DUES_IBAN)
            for mandate in (dues, donation):
                mandate.reload()
                mandate.status = "Cancelled"
                mandate.save()

    def test_a_mandate_for_both_purposes_is_the_dues_account(self):
        self._assert_shows(self._mandate(DUES_IBAN, memberships=1, donations=1).name, DUES_IBAN)

    def test_a_donation_mandate_alone_is_not_the_dues_account(self):
        self._mandate(DONATION_IBAN, donations=1)
        self._assert_no_dues_mandate()

    def test_a_suspended_dues_mandate_is_not_shown(self):
        dues, _donation = self._both()
        dues.status = "Suspended"
        dues.save()
        self._assert_no_dues_mandate()

    def test_two_active_dues_mandates_give_one_row_and_one_account(self):
        """Only rows from before #584 have this; save() refuses it."""
        first = self._mandate(DUES_IBAN, memberships=1)
        second = self._mandate(OTHER_IBAN, memberships=1, status="Draft")
        frappe.db.set_value("SEPA Mandate", second.name, {"status": "Active", "is_active": 1})
        found = self._search()
        self.assertIn(
            (found.current_mandate, _plain(found.iban)), [(first.name, DUES_IBAN), (second.name, OTHER_IBAN)]
        )
        dashboard = self._dashboard()
        self.assertIn(
            (dashboard["mandate_reference"], _plain(dashboard["iban"])),
            [(first.mandate_id, DUES_IBAN), (second.mandate_id, OTHER_IBAN)],
        )

    def test_a_mandate_linked_twice_gives_one_row(self):
        dues = self._mandate(DUES_IBAN, memberships=1)
        self._link_again(dues)
        self._assert_shows(dues.name, DUES_IBAN)

    def test_the_lookup_of_mandates_by_member_uses_an_index(self):
        """search_index on SEPA Mandate.member: without it the search reads all mandates per member."""
        index = frappe.db.sql(
            "SHOW INDEX FROM `tabSEPA Mandate` WHERE Column_name = 'member' AND Seq_in_index = 1"
        )
        self.assertTrue(index, "tabSEPA Mandate has no index that starts with `member`")
        self.assertTrue(frappe.get_meta("SEPA Mandate").get_field("member").search_index)

    def _assert_no_dues_mandate(self):
        self.assertIsNone(self._search().iban)
        dashboard = self._dashboard()
        self.assertIsNone(dashboard["iban"])
        self.assertEqual(self._mandate_alerts(dashboard), ["No active SEPA mandate for membership dues"])


class TestDuplicatesAreCountedPerPurpose4813(_TwoMandates4813):
    def _reported(self):
        """Is the member listed as having several current mandates? Both counts must agree."""
        page = get_mandate_issues()["issues"]["multiple_current_mandates"]["members"]
        endpoint = detect_sepa_mandate_inconsistencies()["issues"]["multiple_current_mandates"]
        on_page = self.member.name in {row["member_id"] for row in page}
        self.assertEqual(on_page, self.member.name in {row["member"] for row in endpoint})
        return on_page

    def _second_active(self, **purposes):
        """Two active mandates with one purpose: save() refuses it, rows from before #584 have it."""
        mandate = self._mandate(OTHER_IBAN, status="Draft", **purposes)
        frappe.db.set_value("SEPA Mandate", mandate.name, {"status": "Active", "is_active": 1})
        self._set_mark(mandate.name, 1)

    def test_one_mandate_per_purpose_is_not_a_problem(self):
        self._both()
        self.assertEqual([mark for _status, mark in self._marks().values()], [1, 1])
        self.assertFalse(self._reported())

    def test_two_mandates_for_the_dues_are_reported(self):
        self._both()
        self._second_active(memberships=1)
        self.assertTrue(self._reported())

    def test_two_mandates_for_donations_are_reported(self):
        self._both()
        self._second_active(donations=1)
        self.assertTrue(self._reported())

    def test_two_mandates_for_other_purposes_are_reported(self):
        self._mandate(DUES_IBAN, used_for_other=1)
        self._second_active(used_for_other=1)
        self.assertTrue(self._reported())

    def test_a_mandate_for_both_next_to_a_donation_mandate_is_reported(self):
        self._mandate(DUES_IBAN, memberships=1, donations=1)
        self._second_active(donations=1)
        self.assertTrue(self._reported())


    def test_a_mandate_linked_twice_is_reported_and_repaired(self):
        self._link_again(self._mandate(DUES_IBAN, memberships=1))
        self.assertTrue(self._reported())
        self.assertTrue(fix_member_mandate_issues(self.member.name)["success"])
        self.assertEqual(len(self._marks()), 1)
        self.assertFalse(self._reported())


class TestTheDailyCheckKnowsThePurpose4813(_TwoMandates4813):
    """Member.iban is the account for the dues; a donation may come from another account."""

    def setUp(self):
        super().setUp()
        self.create_test_membership(self.member.name)  # dues to pay, or no mandate is needed (#4858)
        self.before = self._high_severity()
        frappe.db.set_value(
            "Member",
            self.member.name,
            {
                "iban": DUES_IBAN,
                "bank_account_name": self.member.full_name,
                "payment_method": "SEPA Direct Debit",
            },
        )

    def _high_severity(self):
        """Run the daily job. Staff get a message about these (#4858); other rows on the site count too."""
        result = periodic_sepa_mandate_child_table_sync()
        self.assertTrue(result["success"], result)
        return result["results"]["high_severity_issues"]

    def _mismatches(self):
        rows = get_mandate_issues()["issues"]["mandate_member_data_mismatch"]["members"]
        return {r["mandate_name"]: r["mismatch_type"] for r in rows if r["member_id"] == self.member.name}

    def _own(self, iban, holder=None, **purposes):
        return self._mandate(iban, account_holder_name=holder or self.member.full_name, **purposes).name

    def _cancel(self, name):
        mandate = frappe.get_doc("SEPA Mandate", name)
        mandate.status = "Cancelled"
        mandate.save()

    def _without_dues_mandate(self):
        rows = get_mandate_issues()["issues"]["sepa_selected_no_mandate"]["members"]
        return self.member.name in {r["member_id"] for r in rows}

    def test_no_alert_for_a_member_who_donates_from_another_account(self):
        self._own(DUES_IBAN, memberships=1)
        self._own(DONATION_IBAN, donations=1)
        self.assertEqual(self._mismatches(), {})
        self.assertEqual(self._high_severity(), self.before)

    def test_another_account_for_the_dues_is_reported(self):
        for purposes in ({"memberships": 1}, {"memberships": 1, "donations": 1}):
            with self.subTest(purposes=purposes):
                name = self._own(OTHER_IBAN, **purposes)
                self.assertEqual(self._mismatches(), {name: "iban_mismatch"})
                self.assertEqual(self._high_severity(), self.before + 1)
                self._cancel(name)

    def test_another_holder_name_is_reported_for_every_purpose(self):
        dues = self._own(DUES_IBAN, holder="Somebody Else", memberships=1)
        donation = self._own(DONATION_IBAN, holder="Somebody Else", donations=1)
        self.assertEqual(self._mismatches(), {dues: "holder_mismatch", donation: "holder_mismatch"})

    def test_another_account_and_holder_for_the_dues_is_both(self):
        name = self._own(OTHER_IBAN, holder="Somebody Else", memberships=1)
        self.assertEqual(self._mismatches(), {name: "both_mismatch"})

    def test_a_donation_mandate_does_not_cover_the_dues(self):
        self._own(DONATION_IBAN, donations=1)
        self.assertTrue(self._without_dues_mandate())

    def test_a_mandate_for_the_dues_covers_them(self):
        for purposes in ({"memberships": 1}, {"memberships": 1, "donations": 1}):
            with self.subTest(purposes=purposes):
                name = self._own(DUES_IBAN, **purposes)
                self.assertFalse(self._without_dues_mandate())
                self._cancel(name)


class TestTheMarkDoesNotChooseTheDuesMandate4813(PurposeScopedChainFixture):
    def test_the_batches_choose_the_dues_mandate_whatever_the_marks_say(self):
        chain, donation = self._chain_with_newer_donation_mandate("MarkMoney")
        member, dues = chain["member"], chain["mandate"]
        frappe.db.set_value("Member", member.name, {"payment_method": "SEPA Direct Debit", "iban": dues.iban})
        for marks in product((0, 1), repeat=2):
            for mandate, mark in zip((dues, donation), marks):
                frappe.db.set_value(
                    "Member SEPA Mandate Link",
                    {"parent": member.name, "sepa_mandate": mandate.name},
                    "is_current",
                    mark,
                )
            with self.subTest(marks=marks):
                daily = [
                    row for row in get_eligible_invoices_for_batching() if row["invoice"] == chain["invoice"].name
                ]
                self.assertEqual([row["mandate_reference"] for row in daily], [dues.mandate_id])
                listed = self._batch_row_for_invoice(
                    sepa_batch_ui.load_unpaid_invoices(
                        date_range="all", membership_type=self._membership_type(chain), limit=100
                    ),
                    chain,
                )
                self.assertEqual(
                    (listed["mandate_reference"], _plain(listed["iban"])), (dues.mandate_id, _plain(dues.iban))
                )


class TestTheMarkDoesNotChangeTheFile4813(_SEPASeqBase):
    def tearDown(self):
        # The base class commits in its teardown; nothing here is committed, so drop the rows first.
        frappe.db.rollback()
        super().tearDown()

    def test_the_file_debits_the_dues_account_whatever_the_marks_say(self):
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=1)
        row = batch.invoices[0]
        donation = self.create_test_sepa_mandate(
            member=row.member, iban=DONATION_IBAN, used_for_memberships=0, used_for_donations=1
        )
        dues = frappe.db.get_value("SEPA Mandate", {"mandate_id": row.mandate_reference})
        for marks in product((0, 1), repeat=2):
            for mandate, mark in zip((dues, donation.name), marks):
                frappe.db.set_value(
                    "Member SEPA Mandate Link",
                    {"parent": row.member, "sepa_mandate": mandate},
                    "is_current",
                    mark,
                )
            with self.subTest(marks=marks):
                xml = get_sepa_xml_adapter().generate_xml_for_batch(
                    batch_doc=frappe.get_doc("Direct Debit Batch", batch.name),
                    message_id="MSG-4813",
                    payment_info_id="PMT-4813",
                    dry_run=True,
                )
                debited = ET.fromstring(xml).findall(f".//{_q('DrctDbtTxInf')}")
                self.assertEqual(
                    [
                        (tx.findtext(f".//{_q('MndtId')}"), tx.findtext(f".//{_q('DbtrAcct')}//{_q('IBAN')}"))
                        for tx in debited
                    ],
                    [(row.mandate_reference, _plain(row.iban))],
                )
