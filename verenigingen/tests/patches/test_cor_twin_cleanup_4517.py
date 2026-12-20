"""#4517: Critical Operation Rule fixture rows whose `name` differs from `operation_name`.

Twelve shipped rows had an underscored `name` and a dotted `operation_name`; migrate imports a
row under its `name`, after_install renames it to the dotted form, and sites ended with two
rows per operation. Maintainer ruling (option A): the 10 dead operations lose both rows, the 2
live ones keep the dotted row, and `execute_safe_termination` is 10 calls/hour on BOTH paths.

Patch tests run in the test transaction (the patches do not commit). Rows the patches delete are
re-seeded in setUp from the REAL names, since a test site may already hold them.
"""

import json
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2 import (
    remove_dead_critical_operation_rule_twins_4517 as twins_patch,
    set_execute_safe_termination_limit_4517 as limit_patch,
)
from verenigingen.setup import critical_operation_rules_setup as cor_setup
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)
from verenigingen.utils import secure_operations
from verenigingen.utils.secure_operations import CriticalOperationsRegistry
from verenigingen.utils.security.api_security_framework import APISecurityFramework
from verenigingen.utils.security.rate_limit_engine import RateLimitEngine

TABLE = "Critical Operation Rule"
FIXTURES = Path(frappe.get_app_path("verenigingen")) / "fixtures"
LIVE_DOTTED = {
    "verenigingen.monitoring.zabbix_integration.get_metrics_for_zabbix",
    "verenigingen.api.termination_api.execute_safe_termination",
}
TERMINATION_DOTTED = "verenigingen.api.termination_api.execute_safe_termination"
TERMINATION_BARE = "execute_safe_termination"
ZABBIX_DOTTED = "verenigingen.monitoring.zabbix_integration.get_metrics_for_zabbix"
ZABBIX_BARE = "get_metrics_for_zabbix"
CONTROL = "validate_sepa_xml_compliance"


def _shipped_rows_4517():
    rows = []
    for path in sorted(FIXTURES.glob("critical_operation_rule*.json")):
        rows.extend(json.loads(path.read_text()))
    return rows


def _seed_rule_4517(name, calls=None, period=None):
    frappe.db.delete(TABLE, {"name": name})
    _insert_rule(name)
    if calls is not None:
        frappe.db.set_value(TABLE, name, {"rate_limit_calls": calls, "rate_limit_period_seconds": period})


def _forget_cached_rules_4517():
    frappe.cache().delete_value("critical_operation_rules")
    frappe.cache().delete_keys("critical_operation_rule:")


class TestFixtureNamesMatchOperationNames(FrappeTestCase):
    def test_every_shipped_row_is_named_by_its_operation_name(self):
        """The mechanism: autoname is field:operation_name, so a row whose fixture `name`
        differs lands under one docname via migrate and another via after_install."""
        rows = _shipped_rows_4517()
        self.assertGreater(len(rows), 2000, "control: the scan read the real fixtures")
        diverging = sorted(r["name"] for r in rows if r["name"] != r["operation_name"])
        self.assertEqual(diverging, [])

    def test_the_dead_operations_are_gone_from_the_fixtures_in_both_forms(self):
        shipped = {r["name"] for r in _shipped_rows_4517()} | {
            r["operation_name"] for r in _shipped_rows_4517()
        }
        dead = [n for n in twins_patch.DEAD_RULES if n not in twins_patch.KEPT_DOTTED_ROWS]
        self.assertEqual(len(dead), 20)
        self.assertEqual(sorted(set(dead) & shipped), [])

    def test_each_live_operation_is_shipped_once_under_its_dotted_name(self):
        rows = _shipped_rows_4517()
        for dotted in LIVE_DOTTED:
            self.assertEqual([r["name"] for r in rows if r["operation_name"] == dotted], [dotted])

    def test_each_live_operation_also_ships_its_bare_name_row_the_critical_gate_reads(self):
        """Control for the guard above: a bare-name row is legitimate when name ==
        operation_name == the function's own name."""
        rows = _shipped_rows_4517()
        for bare in (ZABBIX_BARE, TERMINATION_BARE):
            self.assertEqual(
                [(r["name"], r["operation_name"]) for r in rows if r["name"] == bare], [(bare, bare)]
            )

    def test_the_patch_never_lists_a_name_the_fixtures_still_ship(self):
        shipped = {r["name"] for r in _shipped_rows_4517()} | {
            r["operation_name"] for r in _shipped_rows_4517()
        }
        self.assertEqual(sorted(set(twins_patch.DEAD_RULES) & shipped), [])
        self.assertFalse(LIVE_DOTTED & set(twins_patch.DEAD_RULES), "the kept dotted rows are not deleted")


class TestTwinPatch(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for name in (*twins_patch.DEAD_RULES, *LIVE_DOTTED, ZABBIX_BARE, TERMINATION_BARE, CONTROL):
            _seed_rule_4517(name)

    def test_execute_deletes_both_forms_of_every_dead_operation(self):
        twins_patch.execute()
        for name in twins_patch.DEAD_RULES:
            self.assertFalse(frappe.db.exists(TABLE, name), name)

    def test_execute_keeps_the_dotted_row_of_each_live_operation_and_the_control(self):
        twins_patch.execute()
        for name in (*LIVE_DOTTED, ZABBIX_BARE, TERMINATION_BARE, CONTROL):
            self.assertTrue(frappe.db.exists(TABLE, name), name)

    def test_the_kept_dotted_row_is_the_one_the_rate_limit_path_reads(self):
        frappe.db.set_value(TABLE, TERMINATION_DOTTED, "rate_limit_calls", 4242)
        _forget_cached_rules_4517()
        twins_patch.execute()
        config = RateLimitEngine()._get_cor_config(TERMINATION_DOTTED)
        self.assertEqual(config["rate_limit_calls"], 4242)

    def test_a_twin_is_kept_when_the_site_has_no_dotted_row(self):
        twin = "verenigingen_api_termination_api_execute_safe_termination"
        frappe.db.delete(TABLE, {"name": TERMINATION_DOTTED})
        twins_patch.execute()
        self.assertTrue(frappe.db.exists(TABLE, twin), "the only copy is not deleted")
        self.assertTrue(frappe.db.exists(TABLE, ZABBIX_BARE), "the bare gate row is not a twin")

    def test_execute_is_idempotent(self):
        twins_patch.execute()
        twins_patch.execute()
        self.assertEqual(frappe.db.count(TABLE, {"name": ["in", twins_patch.DEAD_RULES]}), 0)
        self.assertTrue(frappe.db.exists(TABLE, TERMINATION_DOTTED))

    def test_the_patch_is_registered_as_a_fragment(self):
        from frappe.modules import patch_handler

        from verenigingen.setup import patch_fragments

        patch_fragments.install()
        registered = patch_handler.get_patches_from_app("verenigingen")
        self.assertIn("verenigingen.patches.v2_2.remove_dead_critical_operation_rule_twins_4517", registered)
        self.assertIn("verenigingen.patches.v2_2.set_execute_safe_termination_limit_4517", registered)


class TestExecuteSafeTerminationLimit(FrappeTestCase):
    """10 calls per hour on both paths: the rate-limit engine's dotted row and the critical
    gate's bare-name row."""

    def _seed_from_fixture(self):
        shipped = {r["name"]: r for r in _shipped_rows_4517()}
        for name in (TERMINATION_DOTTED, TERMINATION_BARE):
            frappe.db.delete(TABLE, {"name": name})
            frappe.get_doc(shipped[name]).insert()
        _forget_cached_rules_4517()

    def _both_paths(self):
        path_a = RateLimitEngine()._get_cor_config(TERMINATION_DOTTED)
        path_b = CriticalOperationsRegistry().get_operation_config(TERMINATION_BARE)["rate_limit"]
        return (
            (path_a["rate_limit_calls"], path_a["rate_limit_period_seconds"]),
            (path_b["calls"], path_b["period_seconds"]),
        )

    def test_a_site_seeded_from_the_shipped_fixture_limits_both_paths_to_ten_per_hour(self):
        self._seed_from_fixture()
        self.assertEqual(self._both_paths(), ((10, 3600), (10, 3600)))

    def test_the_patch_moves_an_existing_site_on_both_paths(self):
        _seed_rule_4517(TERMINATION_DOTTED, *limit_patch.OLD_SHIPPED_LIMITS[TERMINATION_DOTTED])
        _seed_rule_4517(TERMINATION_BARE, *limit_patch.OLD_SHIPPED_LIMITS[TERMINATION_BARE])
        _forget_cached_rules_4517()
        self.assertEqual(
            self._both_paths(), ((10, 300), (5, 3600)), "control: the old limits are what was read"
        )
        limit_patch.execute()
        self.assertEqual(self._both_paths(), ((10, 3600), (10, 3600)))

    def test_a_row_an_operator_tuned_is_left_alone(self):
        _seed_rule_4517(TERMINATION_DOTTED, 7, 120)
        _seed_rule_4517(TERMINATION_BARE, 5, 3600)
        limit_patch.execute()
        self.assertEqual(
            frappe.db.get_value(TABLE, TERMINATION_DOTTED, ["rate_limit_calls", "rate_limit_period_seconds"]),
            (7, 120),
        )
        self.assertEqual(
            frappe.db.get_value(TABLE, TERMINATION_BARE, ["rate_limit_calls", "rate_limit_period_seconds"]),
            (10, 3600),
        )

    def test_execute_is_idempotent(self):
        _seed_rule_4517(TERMINATION_DOTTED, 10, 300)
        _seed_rule_4517(TERMINATION_BARE, 5, 3600)
        limit_patch.execute()
        limit_patch.execute()
        _forget_cached_rules_4517()
        self.assertEqual(self._both_paths(), ((10, 3600), (10, 3600)))

    def test_migrate_restore_does_not_undo_the_patch(self):
        """before_migrate snapshots, patches run, after_migrate restores the snapshot over any
        row that differs from it: without the snapshot update the patch is reverted."""
        _seed_rule_4517(TERMINATION_DOTTED, 10, 300)
        _seed_rule_4517(TERMINATION_BARE, 5, 3600)
        cor_setup.snapshot_critical_operation_rules()
        limit_patch.execute()
        cor_setup.restore_site_critical_operation_rules()
        _forget_cached_rules_4517()
        self.assertEqual(self._both_paths(), ((10, 3600), (10, 3600)))


class TestCriticalGateStillFindsGetMetricsForZabbix(FrappeTestCase):
    """The bare-name row is what the critical gate reads for this endpoint (its candidate names
    are the bare function name, <module>_<name>, api_<name>); deleting it would make the endpoint
    non-critical."""

    def _gate(self):
        from verenigingen.monitoring import zabbix_integration

        func = zabbix_integration.get_metrics_for_zabbix
        frappe.cache().delete_value(f"critical_op_check:{func.__module__}.{func.__name__}")
        _forget_cached_rules_4517()
        # The registry keeps the rules it loaded when first built; rebuild it from this test's rows.
        secure_operations._critical_operations_registry = None
        self.addCleanup(setattr, secure_operations, "_critical_operations_registry", None)
        return APISecurityFramework().check_critical_operation_integration(func)

    def _seed_shipped(self, name):
        shipped = {r["name"]: r for r in _shipped_rows_4517()}
        frappe.db.delete(TABLE, {"name": name})
        frappe.get_doc(shipped[name]).insert()

    def test_a_site_seeded_from_the_fixture_is_still_critical_to_the_gate(self):
        self._seed_shipped(ZABBIX_BARE)
        info = self._gate()
        self.assertTrue(info["is_critical"])
        self.assertEqual(info["operation_name"], ZABBIX_BARE)
        self.assertEqual(info["config"]["security_level"], "low")

    def test_the_twin_patch_leaves_it_critical(self):
        self._seed_shipped(ZABBIX_BARE)
        self._seed_shipped(ZABBIX_DOTTED)
        twins_patch.execute()
        self.assertTrue(self._gate()["is_critical"])

    def test_control_without_the_row_the_gate_finds_nothing(self):
        frappe.db.delete(TABLE, {"name": ZABBIX_BARE})
        self.assertFalse(self._gate()["is_critical"])
