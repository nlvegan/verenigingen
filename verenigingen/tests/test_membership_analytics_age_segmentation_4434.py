"""#4434 -- Membership analytics ``get_age_segmentation`` ages members via the age owner.

CHARACTERISATION, not a red/green fix. The old SQL (``TIMESTAMPDIFF(YEAR, birth_date,
<year_end param>)``) uses a parameter, not CURDATE(), and the #3832 review measured 175
date pairs around 29 Feb with 0 differences against ``completed_years``. So the switch to
``member_age_service`` changes no output; a red test for the old code is impossible. These
tests were run on develop's SQL (green) and on the Python bucketing (green), and pin:

* each band boundary (pure label function);
* real Member rows at the year-end / 29 Feb edges, bucketed end to end (before/after
  deltas, so ambient members cannot move the result);
* the whole response (labels, order, counts, avg_fee) against the legacy SQL kept here as an
  oracle, over every member on the site, for several years.

Probe shortcut (declared): members are real rows from create_test_member, but
``dues_rate`` (a distinct fee per edge member) and ``member_since`` (so the member
exists in past reference years) are set with ``db.set_value``.
Birth years are chosen so each member is >= 16 TODAY (Member validation) while the
reference year is in the past.
"""

import frappe
from frappe.utils import getdate

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.page.membership_analytics.membership_analytics import (
    get_age_segment_label,
    get_age_segmentation,
)

_LEGACY_BANDS_4434 = (
    ("<15", None, 14),
    ("15-20", 15, 20),
    ("21-25", 21, 25),
    ("26-30", 26, 30),
    ("31-35", 31, 35),
    ("36-40", 36, 40),
    ("41-45", 41, 45),
    ("46-50", 46, 50),
    ("51-55", 51, 55),
    ("56-60", 56, 60),
    ("61-65", 61, 65),
    ("66-70", 66, 70),
    (">70", 71, None),
)


def _legacy_age_segmentation_4434(year):
    """develop's SQL before #4434 (TIMESTAMPDIFF bucketing), as an oracle."""
    year_end, year_start = f"{year}-12-31", f"{year}-01-01"
    age = "TIMESTAMPDIFF(YEAR, birth_date, %s)"
    whens = []
    for label, low, high in _LEGACY_BANDS_4434:
        if low is None:
            whens.append(f"WHEN {age} < 15 THEN '{label}'")
        elif high is None:
            whens.append(f"WHEN {age} > 70 THEN '{label}'")
        else:
            whens.append(f"WHEN {age} BETWEEN {low} AND {high} THEN '{label}'")
    case = "CASE " + " ".join(whens) + " ELSE 'Unknown' END"
    query = f"""
        SELECT {case} as name, COUNT(*) as total_members,
            AVG(COALESCE(m.dues_rate,
                (SELECT minimum_amount FROM `tabMembership Type` mt
                 JOIN `tabMembership` ms ON ms.membership_type = mt.name
                 WHERE ms.member = m.name AND ms.status = 'Active' LIMIT 1), 0)) as avg_fee
        FROM `tabMember` m
        WHERE m.member_since <= %s AND (m.member_end_date IS NULL OR m.member_end_date >= %s)
            AND m.status NOT IN ('Rejected', 'Quit', 'Banned', 'Deceased')
            AND birth_date IS NOT NULL
        GROUP BY {case}
    """
    params = (year_end,) * len(_LEGACY_BANDS_4434) + (year_end, year_start)
    params += (year_end,) * len(_LEGACY_BANDS_4434)
    rows = frappe.db.sql(query, params, as_dict=True)
    order = [label for label, _, _ in _LEGACY_BANDS_4434] + ["Unknown"]
    rows.sort(key=lambda r: order.index(r["name"]))
    return rows


# (birth_date, year whose 31 Dec is the reference, completed years there, expected label).
# Ages are worked out by hand from the calendar, not by calling any age function.
_EDGES_4434 = [
    ("2000-02-29", 2031, 31, "31-35"),  # leap-day birthday, ordinary year
    ("2000-02-29", 2028, 28, "26-30"),  # leap-day birthday, leap year
    ("2000-02-29", 2020, 20, "15-20"),  # leap-day birthday, leap year, 20 -> still 15-20
    ("1999-12-31", 2020, 21, "21-25"),  # turns 21 ON year end
    ("2000-01-01", 2020, 20, "15-20"),  # turns 21 the day after year end
    ("2005-12-31", 2020, 15, "15-20"),  # turns 15 on year end
    ("2006-01-01", 2020, 14, "<15"),  # 14 until the day after year end
    ("1950-12-31", 2020, 70, "66-70"),  # turns 70 on year end
    ("1949-12-31", 2020, 71, ">70"),
    ("1949-01-01", 2020, 71, ">70"),  # turned 71 on 1 Jan
]


class TestMembershipAnalyticsAgeSegmentation4434(EnhancedTestCase):
    def _member_born(self, birth_date, fee):
        member = self.create_test_member(
            first_name="Seg4434",
            last_name=f"B{frappe.generate_hash(length=6)}",
            birth_date=birth_date,
            status="Active",
        )
        # member_since is today for a fresh member, after the past reference years used here.
        frappe.db.set_value("Member", member.name, {"dues_rate": fee, "member_since": "1990-01-01"})
        return member

    def _counts(self, year):
        return {r["name"]: r["total_members"] for r in get_age_segmentation(year, "")}

    def test_label_function_pins_every_band_boundary(self):
        expected = {14: "<15", 15: "15-20", 20: "15-20", 21: "21-25", 25: "21-25", 26: "26-30"}
        expected.update({30: "26-30", 31: "31-35", 35: "31-35", 36: "36-40", 40: "36-40"})
        expected.update({41: "41-45", 45: "41-45", 46: "46-50", 50: "46-50", 51: "51-55"})
        expected.update({55: "51-55", 56: "56-60", 60: "56-60", 61: "61-65", 65: "61-65"})
        expected.update({66: "66-70", 70: "66-70", 71: ">70", 0: "<15", 110: ">70", None: "Unknown"})
        for age, label in expected.items():
            self.assertEqual(get_age_segment_label(age), label, f"age {age}")

    def test_real_members_at_year_end_and_leap_day_edges(self):
        for birth_date, year, _age, label in _EDGES_4434:
            before = self._counts(year)
            self._member_born(birth_date, 1)
            after = self._counts(year)
            self.assertEqual(
                after.get(label, 0) - before.get(label, 0), 1, f"{birth_date} in {year} -> {label}"
            )
            self.assertEqual(
                sum(after.values()) - sum(before.values()), 1, f"{birth_date} counted in one band only"
            )

    def test_response_matches_legacy_sql_over_every_member_on_the_site(self):
        base = getdate().year
        for i, (birth_date, _year, _age, _label) in enumerate(_EDGES_4434):
            self._member_born(birth_date, 10 + i)  # distinct fees: a wrong avg shows
        for year in (2020, 2028, 2031, base, base + 1):
            new = get_age_segmentation(year, "")
            old = _legacy_age_segmentation_4434(year)
            self.assertEqual([r["name"] for r in new], [r["name"] for r in old], f"labels/order {year}")
            self.assertEqual(
                [r["total_members"] for r in new], [r["total_members"] for r in old], f"counts {year}"
            )
            for n, o in zip(new, old):
                self.assertAlmostEqual(float(n["avg_fee"]), float(o["avg_fee"]), places=6, msg=f"{year}")
            self.assertTrue(all(set(r) == {"name", "total_members", "avg_fee"} for r in new))
