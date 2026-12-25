"""#4289: the harness's Fiscal Year un-restriction must not strip #3898's company-scoped rows.

``EnhancedTestCase._ensure_master_data`` and ``ensure_test_fiscal_year_for_all_companies``
used to call the production ``ensure_fiscal_year_exists`` (first covering row, ``LIMIT 1``,
no ORDER BY) and then delete every ``Fiscal Year Company`` row of whatever it returned.
When that was a ``FY-<company>-<year>`` row, the scoped fixture became a shared one.

Each test drives the REAL function. The one injected precondition is the Fiscal Year table
itself: every Fiscal Year covering today is disabled for the duration (a site's own rows
would otherwise decide which row the unordered lookup returns), then a scoped fixture row
``S`` and a shared row ``U`` restricted to a decoy company (the CI shape: erpnext restricts
the current year to ``_Test Company``) are written, and everything is restored afterwards.
``U`` is named to sort AFTER ``S`` so the unordered lookup returns ``S`` first.
"""

import frappe
from frappe.utils import getdate, nowdate

from verenigingen.tests.fixtures.enhanced_test_factory import (
    EnhancedTestCase,
    suspend_insert_capture,
)
from verenigingen.tests.support.hand_driven_setup_flags import restoring_local_flags

_YEAR = getdate().year


def _fy_companies_4289(name):
    return sorted(frappe.get_all("Fiscal Year Company", filters={"parent": name}, pluck="company"))


def _write_fy_4289(name, companies):
    """Insert a current-year Fiscal Year row below the overlap check (a polluted site holds
    several rows that already overlap) with exactly ``companies`` listed."""
    fy = frappe.get_doc(
        {
            "doctype": "Fiscal Year",
            "year": name,
            "year_start_date": f"{_YEAR}-01-01",
            "year_end_date": f"{_YEAR}-12-31",
        }
    )
    fy.flags.ignore_validate = True
    fy.insert()  # tests run as Administrator
    for company in companies:
        frappe.get_doc(
            {
                "doctype": "Fiscal Year Company",
                "parent": name,
                "parenttype": "Fiscal Year",
                "parentfield": "companies",
                "company": company,
            }
        ).db_insert()


class TestFiscalYearStripKeepsScopedRows4289(EnhancedTestCase):
    def setUp(self):
        # Registered BEFORE anything is disabled (and before super().setUp()), so a crash
        # part-way through setUp still restores the site's Fiscal Years.
        self._saved = {}
        self._names_before = None
        self.addCleanup(self._cleanup_restore_fiscal_years)
        super().setUp()
        self.owner_company, self.decoy_company = self._two_companies_4289()
        self.scoped = f"FY-{self.owner_company}-{_YEAR}"
        self.shared = f"FY-zzz-4289-{_YEAR}"
        self._names_before = self._fiscal_year_names()
        self._saved = {
            name: (disabled, _fy_companies_4289(name))
            for name, disabled in frappe.db.sql(
                """SELECT name, disabled FROM `tabFiscal Year`
                WHERE %s BETWEEN year_start_date AND year_end_date""",
                (nowdate(),),
            )
        }
        for name in self._saved:
            frappe.db.set_value("Fiscal Year", name, "disabled", 1, update_modified=False)
            # erpnext's overlap check ignores `disabled`: restrict the disabled rows to the decoy
            # so a new unrestricted row (the fix's fallback) does not collide with them.
            frappe.db.delete("Fiscal Year Company", {"parent": name})
            frappe.get_doc(
                {
                    "doctype": "Fiscal Year Company",
                    "parent": name,
                    "parenttype": "Fiscal Year",
                    "parentfield": "companies",
                    "company": self.decoy_company,
                }
            ).db_insert()
        # A leftover row of OUR OWN name is dropped; the scoped name, though, can be a
        # pre-existing #3898 fixture of the shared shard: never delete it. It is in _saved,
        # so the restore puts back its disabled flag and companies (#4289 r3).
        if self.shared in self._saved:
            frappe.delete_doc("Fiscal Year", self.shared, force=True)
        if self.scoped in self._saved:
            frappe.db.set_value("Fiscal Year", self.scoped, "disabled", 0, update_modified=False)
            frappe.db.delete("Fiscal Year Company", {"parent": self.scoped})
            frappe.get_doc(
                {
                    "doctype": "Fiscal Year Company",
                    "parent": self.scoped,
                    "parenttype": "Fiscal Year",
                    "parentfield": "companies",
                    "company": self.owner_company,
                }
            ).db_insert()
        else:
            _write_fy_4289(self.scoped, [self.owner_company])

    def _fiscal_year_names(self):
        # sql_list, not get_all: a snapshot of every row, not a "reuse whatever is there" pick
        return set(frappe.db.sql_list("SELECT name FROM `tabFiscal Year`"))

    def _two_companies_4289(self):
        """Any two companies do: they are only names listed on rows this test writes."""
        companies = frappe.get_all("Company", pluck="name", order_by="name asc", limit=2)
        self.assertEqual(len(companies), 2, "needs two companies: precondition absent")
        return companies

    def _add_shared_row(self):
        _write_fy_4289(self.shared, [self.decoy_company])
        self.assertEqual(_fy_companies_4289(self.shared), [self.decoy_company])  # control: restricted

    def _cleanup_assert_created_fy_survived_drains(self, created):
        survivors = [name for name in created if frappe.db.exists("Fiscal Year", name)]
        self.assertEqual(
            sorted(survivors),
            sorted(created),
            "the captured-insert drain deleted the shared Fiscal Year the helper built",
        )

    def _cleanup_restore_fiscal_years(self):
        for name in (self.scoped, self.shared):
            if name not in self._saved and frappe.db.exists("Fiscal Year", name):
                frappe.delete_doc("Fiscal Year", name, force=True)
        if self._names_before is not None:
            # every row the code under test created (its name is not known up front)
            for extra in self._fiscal_year_names() - self._names_before:
                frappe.delete_doc("Fiscal Year", extra, force=True)
        for name, (disabled, companies) in self._saved.items():
            if not frappe.db.exists("Fiscal Year", name):
                continue
            frappe.db.set_value("Fiscal Year", name, "disabled", disabled, update_modified=False)
            frappe.db.delete("Fiscal Year Company", {"parent": name})
            for company in companies:
                frappe.get_doc(
                    {
                        "doctype": "Fiscal Year Company",
                        "parent": name,
                        "parenttype": "Fiscal Year",
                        "parentfield": "companies",
                        "company": company,
                    }
                ).db_insert()
        # The functions under test commit, so the restore has to as well: the per-test
        # rollback would otherwise throw the restore away and leave the site disabled.
        frappe.db.commit()
        frappe.cache().delete_key("fiscal_years")

    def test_session_setup_helper_keeps_the_scoped_row_and_unrestricts_the_shared_one(self):
        from verenigingen.tests.setup import ensure_test_fiscal_year_for_all_companies

        self._add_shared_row()

        ensure_test_fiscal_year_for_all_companies()

        self.assertEqual(_fy_companies_4289(self.scoped), [self.owner_company])
        # control: the strip still happens on the shared row it exists for
        self.assertEqual(_fy_companies_4289(self.shared), [])

    def test_ensure_master_data_keeps_the_scoped_row_and_unrestricts_the_shared_one(self):
        self._add_shared_row()

        self._ensure_master_data()

        self.assertEqual(_fy_companies_4289(self.scoped), [self.owner_company])
        self.assertEqual(_fy_companies_4289(self.shared), [])

    def test_when_only_a_scoped_row_covers_today_an_unrestricted_row_is_added(self):
        from verenigingen.tests.setup import ensure_test_fiscal_year_for_all_companies

        ensure_test_fiscal_year_for_all_companies()
        created = self._fiscal_year_names() - self._names_before - {self.scoped}
        self.assertTrue(created, "the helper created no Fiscal Year: precondition absent")
        # Registered after the restore, so it runs BEFORE it (cleanups are LIFO) and AFTER
        # tearDown's two drains: the row has to survive them (#4289 r2).
        self.addCleanup(self._cleanup_assert_created_fy_survived_drains, created)

        self.assertEqual(_fy_companies_4289(self.scoped), [self.owner_company])
        unrestricted = [
            name
            for name in frappe.get_all(
                "Fiscal Year",
                filters={
                    "disabled": 0,
                    "year_start_date": ["<=", nowdate()],
                    "year_end_date": [">=", nowdate()],
                },
                pluck="name",
            )
            if name != self.scoped and not _fy_companies_4289(name)
        ]
        self.assertTrue(unrestricted, "no unrestricted Fiscal Year covers today")

    def test_unrestrict_current_fiscal_years_keeps_the_scoped_row(self):
        """The four e-Boekhouden test helpers that looped over EVERY covering row."""
        from verenigingen.tests.setup import unrestrict_current_fiscal_years

        self._add_shared_row()

        cleared = unrestrict_current_fiscal_years()

        self.assertEqual(_fy_companies_4289(self.scoped), [self.owner_company])
        self.assertEqual(_fy_companies_4289(self.shared), [])
        self.assertIn(self.shared, cleared)  # control: it did strip something

    def test_when_nothing_covers_today_the_production_helper_builds_a_row_that_survives_the_drains(self):
        """The ``else`` branch of ensure_unrestricted_fiscal_year: no covering row at all, so
        the production ensure_fiscal_year_exists builds one (under suspend_insert_capture)."""
        from verenigingen.tests.setup import ensure_test_fiscal_year_for_all_companies

        # Injected precondition: the scoped row is disabled too, so nothing covers today.
        frappe.db.set_value("Fiscal Year", self.scoped, "disabled", 1, update_modified=False)
        ensure_test_fiscal_year_for_all_companies()
        created = self._fiscal_year_names() - self._names_before - {self.scoped}
        self.assertTrue(created, "the production helper created no Fiscal Year: precondition absent")
        # LIFO: runs before the restore, after tearDown's two drains.
        self.addCleanup(self._cleanup_assert_created_fy_survived_drains, created)


class TestPreexistingScopedRowSurvivesTheModuleCycle4289(EnhancedTestCase):
    """The module's own setUp/restore must not delete a shared #3898 fixture (#4289 r3)."""

    def test_a_preexisting_scoped_row_and_its_company_survive_setup_and_restore(self):
        inner = TestFiscalYearStripKeepsScopedRows4289(
            "test_unrestrict_current_fiscal_years_keeps_the_scoped_row"
        )
        owner = inner._two_companies_4289()[0]  # the company the module's setUp picks
        name = f"FY-{owner}-{_YEAR}"
        if not frappe.db.exists("Fiscal Year", name):
            self.addCleanup(self._cleanup_seeded_row, name)
            with suspend_insert_capture():  # the drain must not claim the seed's parent or child
                _write_fy_4289(name, [owner])  # seed: the shared-fixture shape
        before = self._snapshot_fiscal_years()
        self.assertEqual(before[name][1], [owner], "control: the row is scoped to the picked company")
        # Runs AFTER tearDown's two drains (cleanups are LIFO and the drains sit in tearDown), so
        # a drain that claims a row the inner restore re-inserted shows up as a failure here
        # instead of being deleted after an inline assertion already passed.
        self.addCleanup(self._cleanup_assert_fiscal_years_unchanged, before)

        # The inner restore re-inserts children of EVERY Fiscal Year covering today (not only the
        # scoped one); the outer capture would claim them and the drain would delete them.
        # restoring_local_flags: a hand-driven setUp() outside the class lifecycle must not leave
        # frappe.local.flags changed for the next test (#3961).
        with suspend_insert_capture(), restoring_local_flags():
            inner.setUp()
            inner.doCleanups()

    def _snapshot_fiscal_years(self):
        return {
            name: (disabled, _fy_companies_4289(name))
            for name, disabled in frappe.db.sql("SELECT name, disabled FROM `tabFiscal Year`")
        }

    def _cleanup_assert_fiscal_years_unchanged(self, before):
        after = self._snapshot_fiscal_years()
        missing = sorted(set(before) - set(after))
        self.assertEqual(missing, [], "the module deleted a pre-existing Fiscal Year")
        for name, state in before.items():
            self.assertEqual(after[name], state, f"{name}: disabled flag or companies changed")

    def _cleanup_seeded_row(self, name):
        if frappe.db.exists("Fiscal Year", name):
            frappe.delete_doc("Fiscal Year", name, force=True)
        # the inner restore committed the seed, so its removal has to commit too
        frappe.db.commit()
