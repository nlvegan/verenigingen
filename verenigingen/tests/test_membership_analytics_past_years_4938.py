"""#4938: Membership Analytics showed members in the wrong province, left later leavers out of past years, and
did not count deaths; retention and one goal counted rejected applications, and one age was in two groups.

Probe shortcut (declared): as in the tests of #4914, members, chapters, memberships and payments are real
documents, and only the dates, the status and the links that the figures read are set with ``db.set_value``.
``test_each_way_of_leaving_has_a_date`` runs real terminations. Figures of the whole site are compared before
and after; the other tests filter on a chapter that only they use.
"""

import json
import re
from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_years, flt, getdate, today

from verenigingen.tests.support.sepa_test_company import ensure_default_gl_bank_account, get_eur_test_company
from verenigingen.tests.support.termination_request import execute_real_termination
from verenigingen.tests.test_membership_analytics_figures_4914 import AnalyticsFigures4914
from verenigingen.utils.dutch_provinces import ABROAD, PROVINCE_RANGES, PROVINCES, UNKNOWN_POSTCODE, region_of
from verenigingen.verenigingen.doctype.membership_analytics_snapshot.membership_analytics_snapshot import (
    calculate_segmentation_data,
)
from verenigingen.verenigingen.page.membership_analytics import membership_analytics as analytics


class TestRegions4938(AnalyticsFigures4914):
    CITIES = {
        "1012 AB": "Noord-Holland",  # Amsterdam
        "2011 AB": "Noord-Holland",  # Haarlem
        "2511 AB": "Zuid-Holland",  # Den Haag
        "3011 AB": "Zuid-Holland",  # Rotterdam
        "3511 AB": "Utrecht",
        "1315 AB": "Flevoland",  # Almere
        "4331 AB": "Zeeland",  # Middelburg
        "5038 AB": "Noord-Brabant",  # Tilburg
        "6211 AB": "Limburg",  # Maastricht
        "6811 AB": "Gelderland",  # Arnhem
        "7511 AB": "Overijssel",  # Enschede
        "8011 AB": "Overijssel",  # Zwolle
        "8911 AB": "Fryslân",  # Leeuwarden
        "9401 AB": "Drenthe",  # Assen
        "9711 AB": "Groningen",
    }

    def _member_at_4938(self, pincode, country="Netherlands"):
        address = frappe.get_doc(
            {
                "doctype": "Address",
                "address_title": f"T4938 {frappe.generate_hash(length=6)}",
                "address_type": "Personal",
                "address_line1": "Teststraat 1",
                "city": "Teststad",
                "country": country,
            }
        ).insert()
        # As it can stand in imported data: without the checks of the form.
        frappe.db.set_value("Address", address.name, "pincode", pincode)
        return self._member_4914(primary_address=address.name)

    def test_cities_are_in_their_province(self):
        for pincode, province in self.CITIES.items():
            with self.subTest(pincode=pincode):
                self.assertEqual(region_of(pincode, "Netherlands"), province)

    def test_two_digits_can_be_in_more_than_one_province(self):
        for pincode, province in (
            ("8251", "Flevoland"),  # Dronten
            ("8261", "Overijssel"),  # Kampen
            ("1382", "Noord-Holland"),  # Weesp
            ("1391", "Utrecht"),  # Abcoude
            ("4691", "Zeeland"),  # Tholen
            ("4611", "Noord-Brabant"),  # Bergen op Zoom
        ):
            with self.subTest(pincode=pincode):
                self.assertEqual(region_of(pincode, "Netherlands"), province)

    def test_every_postcode_has_at_most_one_province(self):
        last = 999
        for start, end, province in PROVINCE_RANGES:
            with self.subTest(start=start):
                self.assertGreater(start, last)
                self.assertGreaterEqual(end, start)
                self.assertIn(province, PROVINCES)
                last = end
        self.assertLessEqual(last, 9999)
        self.assertEqual({province for *_, province in PROVINCE_RANGES}, set(PROVINCES))
        self.assertEqual(len(PROVINCES), 12)

    def test_the_first_and_last_postcode_of_a_range_belong_to_it(self):
        for pincode, region in (
            ("1010", UNKNOWN_POSTCODE),
            ("1011", "Noord-Holland"),
            ("1277", "Noord-Holland"),
            ("1278", UNKNOWN_POSTCODE),
            ("1308", UNKNOWN_POSTCODE),
            ("1309", "Flevoland"),
            ("9999", "Groningen"),
        ):
            with self.subTest(pincode=pincode):
                self.assertEqual(region_of(pincode, None), region)

    def test_abroad_and_unknown_are_groups_of_their_own(self):
        for pincode, country, region in (
            ("1000", "Belgium", ABROAD),
            ("3511 AB", "Germany", ABROAD),
            (None, "Belgium", ABROAD),
            (None, "Netherlands", UNKNOWN_POSTCODE),
            ("", None, UNKNOWN_POSTCODE),
            ("35 11 AB", "Netherlands", UNKNOWN_POSTCODE),
            ("0111 AB", "Netherlands", UNKNOWN_POSTCODE),
            ("35111", "Netherlands", UNKNOWN_POSTCODE),
            ("abc", "Netherlands", UNKNOWN_POSTCODE),
            (" 3511ab ", "Netherlands", "Utrecht"),
            ("3511", None, "Utrecht"),
        ):
            with self.subTest(pincode=pincode, country=country):
                self.assertEqual(region_of(pincode, country), region)

    def test_the_filter_puts_each_member_in_one_region(self):
        def total(region):
            filters = {"region": region}
            return analytics.get_summary_metrics(getdate().year, filters=filters)["total_members"]

        regions = [*PROVINCES, ABROAD, UNKNOWN_POSTCODE]
        everyone = total(None)
        before = {region: total(region) for region in regions}
        self.assertEqual(sum(before.values()), everyone)
        for pincode in self.CITIES:
            self._member_at_4938(pincode)
        self._member_at_4938("1000", "Belgium")
        self._member_at_4938("9999999")
        self._member_4914(primary_address=None)
        expected = {region: list(self.CITIES.values()).count(region) for region in PROVINCES}
        expected |= {ABROAD: 1, UNKNOWN_POSTCODE: 2}
        self.assertEqual({region: total(region) - before[region] for region in regions}, expected)
        self.assertEqual(total("Atlantis"), 0)

    def test_a_new_snapshot_has_the_same_regions(self):
        def by_region():
            snapshot = frappe._dict()
            calculate_segmentation_data(snapshot, {"start_date": getdate(), "end_date": getdate()})
            return {row["region"]: row["member_count"] for row in json.loads(snapshot.by_region)}

        before = by_region()
        self._member_at_4938("4331 AB")
        self._member_at_4938("7511 AB")
        self._member_at_4938("1000", "Belgium")
        self._member_4914(primary_address=None)
        after = by_region()
        changed = {r: n - before.get(r, 0) for r, n in after.items() if n != before.get(r, 0)}
        self.assertEqual(changed, {"Zeeland": 1, "Overijssel": 1, ABROAD: 1, UNKNOWN_POSTCODE: 1})

    def test_the_page_offers_the_regions_and_ages_that_the_server_knows(self):
        with open(frappe.get_app_path("verenigingen", *analytics.__name__.split(".")[1:-1], "membership_analytics.js")) as page:
            source = page.read()

        def listed(name):
            return re.findall(r"'([^']+)'", re.search(rf"const {name} = \[(.*?)\];", source, re.S)[1])

        self.assertEqual(listed("regions"), [*PROVINCES, ABROAD, UNKNOWN_POSTCODE])
        self.assertEqual(listed("ageGroups"), list(analytics.AGE_FILTER_BANDS))


class TestPastYears4938(AnalyticsFigures4914):
    def setUp(self):
        super().setUp()
        self.chapter = self._chapter_4914()
        self.filters = {"chapter": self.chapter}
        self.year = getdate().year
        self.long_ago = f"{self.year - 3}-03-10"

    def _left_4938(self, on, status="Quit", since=None):
        member = self._member_4914([self.chapter], member_since=since or self.long_ago)
        self._leave_4914(member, on=on)
        frappe.db.set_value("Member", member, {"status": status, "member_end_date": on})
        return member

    def _summary_4938(self, year, period="year", **filters):
        return analytics.get_summary_metrics(year, period, {**self.filters, **filters})

    def _years_4938(self):
        """Two years ago 1 left. Last year 2 left, 1 died and 1 joined. This year 3 left, one of them died."""
        for _ in range(4):
            self._member_4914([self.chapter], member_since=self.long_ago)
        self._left_4938(f"{self.year - 2}-06-01")
        self._left_4938(f"{self.year - 1}-01-01")
        self._left_4938(f"{self.year - 1}-12-31")
        self._left_4938(f"{self.year - 1}-06-01", "Deceased")
        self._member_4914([self.chapter], member_since=f"{self.year - 1}-05-01")
        for status in ("Quit", "Banned", "Deceased"):
            self._left_4938(f"{self.year}-01-01", status)
        self._member_4914([self.chapter], member_since=self.long_ago, status="Rejected")

    def test_who_left_later_counts_in_a_past_year(self):
        self._years_4938()
        past, before = self._summary_4938(self.year - 1), self._summary_4938(self.year - 2)
        self.assertEqual((past["total_members"], before["total_members"]), (8, 10))
        self.assertEqual((past["new_members"], past["lost_members"], past["deceased_members"]), (1, 3, 1))
        self.assertEqual((past["net_growth"], past["growth_rate"]), (-2, -20))
        now = self._summary_4938(self.year)
        self.assertEqual((now["total_members"], now["lost_members"], now["deceased_members"]), (5, 3, 1))
        self.assertEqual(now["growth_rate"], -37.5)

    def test_the_examples_of_the_issue(self):
        for _ in range(10):
            self._member_4914([self.chapter], member_since=self.long_ago)
        for _ in range(4):
            self._left_4938(f"{self.year - 1}-06-01")
        self.assertEqual(self._summary_4938(self.year - 2)["total_members"], 14)
        self.assertAlmostEqual(self._summary_4938(self.year - 1)["growth_rate"], -28.6, 1)
        self.filters = {"chapter": self._chapter_4914()}
        self.chapter = self.filters["chapter"]
        for _ in range(5):
            self._member_4914([self.chapter], member_since=self.long_ago)
        self._left_4938(f"{self.year - 1}-06-01")
        for _ in range(4):
            self._member_4914([self.chapter], member_since=self.long_ago, status="Rejected")
        self.assertAlmostEqual(analytics.calculate_retention_rate(self.year - 1, self.filters), 83.3, 1)

    def test_who_joined_on_the_last_day_and_left_later_was_a_member_that_day(self):
        self._left_4938(f"{self.year}-01-01", since=f"{self.year - 1}-12-31")
        self.assertEqual(self._summary_4938(self.year - 1)["total_members"], 1)
        self.assertEqual(self._summary_4938(self.year - 2)["total_members"], 0)

    def test_the_parts_of_a_past_year_have_the_same_members_as_the_card(self):
        self._years_4938()
        for year, total in ((self.year, 5), (self.year - 1, 8), (self.year - 2, 10)):
            with self.subTest(year=year):
                segments = analytics.get_segmentation_data(year, filters=self.filters)
                self.assertEqual(sum(r["total_members"] for r in segments["by_chapter"]), total)
                self.assertEqual(sum(r["total_members"] for r in segments["by_age"]), total)
                self.assertEqual(sum(r["total_members"] for r in segments["by_join_year"]), total)
                line = segments["chapter_growth_over_time"]["time_series"][self.chapter]
                self.assertEqual(line[-1]["member_count"], total)

    def test_the_line_of_a_chapter_goes_down_when_people_leave(self):
        self._years_4938()
        line = analytics.get_segmentation_data(self.year, filters=self.filters)["chapter_growth_over_time"]
        points = line["time_series"][self.chapter]
        on = {
            str(day): [p["member_count"] for p in points if p["date"] <= str(day)][-1]
            for day in (f"{self.year - 3}-12-31", f"{self.year - 2}-12-31", f"{self.year - 1}-12-31", today())
        }
        self.assertEqual(list(on.values()), [11, 10, 8, 5])

    def test_the_membership_types_of_a_past_year_include_who_left_later(self):
        old, last = (self.create_test_membership_type(name).name for name in ("Old type", "Last type"))

        def person(end=None, types=(last,)):
            member = self._member_4914([self.chapter], member_since=self.long_ago, dues_rate=20)
            for number, membership_type in enumerate(types):
                self.create_test_membership(
                    member,
                    membership_type,
                    start_date=add_days(self.long_ago, number * 400),
                    skip_dues_schedule_creation=True,
                    sync_member_since=False,
                )
                if end or number < len(types) - 1:
                    frappe.db.set_value("Membership", {"member": member, "status": "Active"}, "status", "Cancelled")
            frappe.db.set_value("Member", member, "member_since", self.long_ago)
            if end:
                self._leave_4914(member, on=end)

        person()
        person(end=f"{self.year}-01-01", types=(old, last))
        person(end=f"{self.year - 1}-12-31")
        for year, count in ((self.year, 1), (self.year - 1, 2), (self.year - 2, 3)):
            with self.subTest(year=year):
                rows = analytics.get_membership_breakdown(year, self.filters)
                self.assertEqual(
                    [(r["membership_type"], r["count"], r["revenue"]) for r in rows], [(last, count, count * 20)]
                )

    def test_who_left_without_a_date_is_in_no_past_figure_and_the_page_can_say_so(self):
        self._member_4914([self.chapter], member_since=self.long_ago)
        self.assertEqual(self._summary_4938(self.year)["left_without_date"], 0)
        _quit, banned, _died = [self._left_4938(None, status) for status in ("Quit", "Banned", "Deceased")]
        for year in (self.year, self.year - 1):
            with self.subTest(year=year):
                summary = self._summary_4938(year)
                self.assertEqual((summary["total_members"], summary["lost_members"]), (1, 0))
                self.assertEqual(summary["left_without_date"], 3)
                self.assertEqual(analytics.calculate_retention_rate(year, self.filters), 100)
                segments = analytics.get_segmentation_data(year, filters=self.filters)
                self.assertEqual(sum(r["total_members"] for r in segments["by_chapter"]), 1)
                line = segments["chapter_growth_over_time"]["time_series"][self.chapter]
                self.assertEqual(line[-1]["member_count"], 1)
        [cohort] = analytics.get_cohort_analysis(cohort_interval="yearly", filters=self.filters)
        self.assertEqual(cohort["initial"], 1)
        # Control: who is only suspended has not left.
        frappe.db.set_value("Member", banned, "status", "Suspended")
        self.assertEqual(self._summary_4938(self.year)["left_without_date"], 2)

    def test_who_leaves_in_the_future_has_left_today(self):
        """An executed termination ends the membership at once, also with a later date."""
        self._left_4938(add_days(getdate(), 3))
        self._member_4914([self.chapter], member_since=self.long_ago)
        self.assertEqual(self._summary_4938(self.year)["total_members"], 1)
        self.assertEqual(self._summary_4938(self.year - 1)["total_members"], 2)
        line = analytics.get_segmentation_data(self.year, filters=self.filters)["chapter_growth_over_time"]
        self.assertEqual(line["time_series"][self.chapter][-1]["member_count"], 1)

    def test_deaths_are_apart_in_each_period_of_the_trend(self):
        first = getdate().replace(day=1)
        self._left_4938(first, "Deceased")
        self._left_4938(first)
        for period in ("year", "quarter", "month"):
            with self.subTest(period=period):
                trend = analytics.get_growth_trend(self.year, period, self.filters)
                parts = [
                    (p["lost_members"], p["deceased_members"], p["net_growth"]) for p in trend if p["lost_members"]
                ]
                self.assertEqual(parts, [(2, 1, -2)])
                self.assertEqual(sum(p["deceased_members"] for p in trend), 1)

    def test_the_file_has_the_deaths_in_a_row_and_a_column_of_their_own(self):
        self._years_4938()
        data = analytics.get_dashboard_data(self.year - 1, filters=self.filters)
        summary = {row[0]: row[1] for row in analytics.prepare_summary_sheet(data)}
        self.assertEqual((summary["Lost Members"], summary["Of Whom Deceased"]), (3, 1))
        self.assertEqual(summary["Left Without a Date"], 0)
        heading, *rows = analytics.prepare_growth_sheet(data)
        self.assertEqual(heading, ["Period", "New Members", "Lost Members", "Of Whom Deceased", "Net Growth"])
        self.assertEqual([sum(row[i] for row in rows) for i in range(1, 5)], [1, 3, 1, -2])

    def test_retention_is_about_who_was_a_member_at_the_start(self):
        self._years_4938()
        self._left_4938(f"{self.year - 1}-08-01", since=f"{self.year - 1}-02-01")  # not there at the start
        self.assertEqual(analytics.calculate_retention_rate(self.year - 1, self.filters), 70)
        self.assertEqual(analytics.calculate_retention_rate(self.year, self.filters), 62.5)
        self.assertEqual(analytics.calculate_retention_rate(self.year - 9, self.filters), 0)

    def test_each_way_of_leaving_has_a_date(self):
        left_on = add_days(getdate(), -20)
        for termination_type, status in (
            ("Voluntary", "Quit"),
            ("Non-payment", "Quit"),
            ("Administrative", "Quit"),
            ("Expulsion", "Banned"),
            ("Deceased", "Deceased"),
        ):
            with self.subTest(termination_type=termination_type):
                member = self._member_4914([self.chapter], member_since=self.long_ago)
                execute_real_termination(self, member, left_on, termination_type)
                found = frappe.db.get_value("Member", member, ["status", "member_end_date"])
                self.assertEqual(found, (status, getdate(left_on)))
        summary = self._summary_4938(getdate(left_on).year)
        self.assertEqual((summary["lost_members"], summary["deceased_members"]), (5, 1))


class TestGoalsAndAges4938(AnalyticsFigures4914):
    def _goal_4938(self, start, end):
        goal = frappe.new_doc("Membership Goal")
        goal.update({"start_date": start, "end_date": end})
        return goal

    def test_retention_and_churn_of_a_goal_are_those_of_the_page(self):
        year = getdate().year - 1
        since = f"{year - 2}-03-10"
        for _ in range(3):
            self._member_4914(member_since=since)
        self._leave_4914(self._member_4914(member_since=since), on=f"{year}-06-01")
        goal = self._goal_4938(f"{year}-01-01", f"{year}-12-31")
        before = (goal.calculate_retention_rate(), goal.calculate_churn_rate())
        self.assertAlmostEqual(before[0], analytics.calculate_retention_rate(year))
        self.assertAlmostEqual(sum(before), 100)
        self.assertLess(before[0], 100)
        # Neither a rejected application nor who left before the start was a member at the start.
        self._member_4914(member_since=since, status="Rejected")
        self._leave_4914(self._member_4914(member_since=since), on=f"{year - 1}-06-01")
        self.assertEqual((goal.calculate_retention_rate(), goal.calculate_churn_rate()), before)

    def test_a_goal_without_members_at_the_start_has_no_rates(self):
        goal = self._goal_4938("1801-01-01", "1801-12-31")
        self.assertEqual((goal.calculate_retention_rate(), goal.calculate_churn_rate()), (0, 0))

    def test_a_chapter_with_only_a_rejected_application_is_no_expansion(self):
        goal = self._goal_4938("1931-01-01", "1931-12-31")
        chapter = self._chapter_4914()
        self._member_4914([chapter], member_since="1931-05-01", status="Rejected")
        self.assertEqual(goal.calculate_chapter_expansion(), 0)
        self._member_4914([chapter], member_since="1931-05-01")
        self.assertEqual(goal.calculate_chapter_expansion(), 1)

    def test_every_age_is_in_exactly_one_group(self):
        for age in range(0, 121):
            groups = [
                name
                for name, (lowest, highest) in analytics.AGE_FILTER_BANDS.items()
                if (lowest is None or age >= lowest) and (highest is None or age <= highest)
            ]
            with self.subTest(age=age):
                self.assertEqual(len(groups), 1, groups)

    def test_someone_of_25_is_found_with_one_age_group(self):
        chapter = self._chapter_4914()
        self._member_4914([chapter], birth_date=add_years(getdate(), -25))
        found = [
            band
            for band in analytics.AGE_FILTER_BANDS
            if analytics.get_summary_metrics(getdate().year, filters={"chapter": chapter, "age_group": band})[
                "total_members"
            ]
        ]
        self.assertEqual(found, ["25-34"])


class TestSharedCustomer4938(AnalyticsFigures4914):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = get_eur_test_company()
        cls.bank = ensure_default_gl_bank_account(cls.company)
        cls.receivable, cls.income, cls.cost_center = frappe.db.get_value(
            "Company", cls.company, ["default_receivable_account", "default_income_account", "cost_center"]
        )

    def setUp(self):
        super().setUp()
        self.chapters = [self._chapter_4914(), self._chapter_4914()]
        self.members = [self._member_4914([chapter]) for chapter in self.chapters]
        self.customer = frappe.db.get_value("Member", self.members[0], "customer")
        self.assertTrue(self.customer, "control: the member needs a customer")
        frappe.db.set_value("Member", self.members[1], "customer", self.customer)

    def _pay_4938(self, amount, *invoices, booked_as_income=0, **fields):
        payment = frappe.get_doc(
            {
                "doctype": "Payment Entry",
                "payment_type": "Receive",
                "company": self.company,
                "posting_date": today(),
                "party_type": "Customer",
                "party": self.customer,
                "paid_from": self.receivable,
                "paid_to": self.bank,
                "paid_amount": amount,
                "received_amount": amount,
                "reference_no": f"T4938-{frappe.generate_hash(length=8)}",
                "reference_date": today(),
                "remarks": "Contributie",
                "custom_remarks": 1,
                "references": [
                    {"reference_doctype": "Sales Invoice", "reference_name": name, "allocated_amount": 10}
                    for name in invoices
                ],
                **fields,
            }
        )
        if booked_as_income:
            row = {"account": self.income, "cost_center": self.cost_center, "amount": -booked_as_income}
            payment.append("deductions", row)
        payment.insert()
        payment.submit()

    def _invoice_4938(self, member):
        invoice = self.create_test_sales_invoice(
            self.members[0], company=self.company, grand_total=10, is_membership_invoice=1
        )
        if invoice.docstatus == 0:
            invoice.submit()
        frappe.db.set_value("Sales Invoice", invoice.name, "member", member)
        return invoice.name

    def _direct_4938(self, chapter=None, income_account=None):
        settings = frappe.get_single("Verenigingen Payments Settings")
        settings.update({"dues_keywords": "contributie", "dues_income_account": income_account})
        with patch.object(analytics, "get_payments_settings", return_value=settings):
            revenue = analytics.get_current_year_revenue(getdate().year, {"chapter": chapter})
        self.assertNotIn("error", revenue)
        return flt(revenue["breakdown"]["direct_payments"])

    def test_the_rest_of_a_payment_belongs_to_the_member_on_its_invoice(self):
        everyone = self._direct_4938()
        self._pay_4938(30, self._invoice_4938(self.members[1]))
        self.assertEqual([self._direct_4938(chapter) for chapter in self.chapters], [0, 20])
        self.assertEqual(self._direct_4938() - everyone, 20)

    def test_a_payment_that_names_no_single_member_still_counts_for_both(self):
        self._pay_4938(5)
        self.assertEqual([self._direct_4938(chapter) for chapter in self.chapters], [5, 5])
        self._pay_4938(50, *[self._invoice_4938(member) for member in self.members])
        self.assertEqual([self._direct_4938(chapter) for chapter in self.chapters], [35, 35])

    def test_what_a_payment_books_as_income_belongs_to_the_member_on_its_invoice(self):
        self._pay_4938(17, self._invoice_4938(self.members[1]), booked_as_income=7)
        for income_account in (None, self.income):
            with self.subTest(income_account=income_account):
                found = [self._direct_4938(chapter, income_account) for chapter in self.chapters]
                self.assertEqual(found, [0, 7])

    def test_a_payment_in_the_name_of_a_member_belongs_to_that_member(self):
        self._pay_4938(15, party_type="Member", party=self.members[1])
        self.assertEqual([self._direct_4938(chapter) for chapter in self.chapters], [0, 15])
