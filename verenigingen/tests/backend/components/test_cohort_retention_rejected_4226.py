# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt

"""#4226: cohort retention must use the same population as the cohort's initial count.

get_cohort_analysis counts `initial` without Rejected members, so `retained` must exclude
them too, otherwise rate = retained / initial exceeds 100%.

get_cohort_analysis reads every Member on the site and cannot be scoped, so the seeded
cohort sits in Jun 2002 (monthly), Q2 2002 (quarterly) and 2002 (yearly) and the exact
assertions are DELTAS against a before-snapshot.

PROBE SHORTCUT: the Rejected status and the member_since / member_end_date values are written
with frappe.db.set_value after a plain Member insert, not through the application-review flow.
The analytics queries read only those columns, which is what the test pins.
"""

import frappe

from verenigingen.tests.test_utils import BaseTestCase
from verenigingen.verenigingen.page.membership_analytics import membership_analytics as analytics

# (member_since, member_end_date, status)
SEEDED_4226 = [
    ("2002-06-05", None, "Active"),
    ("2002-06-12", "2002-08-15", "Active"),
    ("2002-06-20", None, "Rejected"),
]


class TestCohortRetentionRejected4226(BaseTestCase):
    def setUp(self):
        super().setUp()
        self._tok = frappe.generate_hash(length=6)

    def _row_4226(self, interval, label):
        rows = [c for c in analytics.get_cohort_analysis(cohort_interval=interval) if c["cohort"] == label]
        self.assertLessEqual(len(rows), 1)
        return rows[0] if rows else {"initial": 0, "retention": []}

    def _seed_4226(self):
        for i, (since, end, status) in enumerate(SEEDED_4226):
            member = frappe.get_doc(
                {
                    "doctype": "Member",
                    "first_name": "CohortRej",
                    "last_name": f"M{i}-{self._tok}",
                    "email": f"cohortrej{i}-{self._tok}@test.com",
                    "status": "Active",
                }
            )
            member.insert()
            self.track_test_record("Member", member.name)
            frappe.db.set_value(
                "Member",
                member.name,
                {"member_since": since, "member_end_date": end, "status": status},
                update_modified=False,
            )

    def _check_4226(self, interval, label, key, expected_deltas):
        before = self._row_4226(interval, label)
        self._seed_4226()
        after = self._row_4226(interval, label)

        # Two non-Rejected members; the Rejected one is outside the population.
        self.assertEqual(after["initial"] - before["initial"], 2)
        before_counts = {r[key]: r["count"] for r in before["retention"]}
        after_counts = {r[key]: r["count"] for r in after["retention"]}
        for offset, expected in expected_deltas.items():
            self.assertEqual(
                after_counts[offset] - before_counts.get(offset, 0),
                expected,
                f"{interval} retention offset {offset}",
            )
        # Retained can never exceed the initial population.
        for r in after["retention"]:
            self.assertLessEqual(r["count"], after["initial"], f"{interval} offset {r[key]}")
            self.assertLessEqual(r["rate"], 100)

    def test_monthly_retention_excludes_rejected(self):
        # Offset m = end empty or after the 1st of (Jun + m): Jul/Aug keep A and B, 1 Sep keeps A.
        self._check_4226("monthly", "Jun 2002", "month", {0: 2, 1: 2, 2: 2, 3: 1})

    def test_quarterly_retention_excludes_rejected(self):
        # Offset 0 checks 1 Jul (A, B), offset 1 checks 1 Oct (A; B ended 15 Aug).
        self._check_4226("quarterly", "Q2 2002", "quarter", {0: 2, 1: 1})

    def test_yearly_retention_excludes_rejected(self):
        # Offset 0 checks end of 2002 (A only; B ended in August).
        self._check_4226("yearly", "2002", "year", {0: 1, 1: 1})

    def test_rejected_only_cohort_month_is_not_a_cohort(self):
        """Control: a Rejected-only month yields no row, so retention is not computed for it."""
        before = self._row_4226("monthly", "Jul 2002")
        member = frappe.get_doc(
            {
                "doctype": "Member",
                "first_name": "CohortRej",
                "last_name": f"Solo-{self._tok}",
                "email": f"cohortrejsolo-{self._tok}@test.com",
                "status": "Active",
            }
        )
        member.insert()
        self.track_test_record("Member", member.name)
        frappe.db.set_value(
            "Member",
            member.name,
            {"member_since": "2002-07-10", "status": "Rejected"},
            update_modified=False,
        )
        after = self._row_4226("monthly", "Jul 2002")
        self.assertEqual(after["initial"], before["initial"])
