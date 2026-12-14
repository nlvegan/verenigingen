"""Dashboard doc-files must be ones Frappe actually syncs, and must not collide (#3785).

Pure filesystem checks: no site, no database.
"""

import json
import unittest
from collections import defaultdict
from pathlib import Path

APP_MODULES = Path(__file__).resolve().parents[1]


def _chart_doc_files_by_name(modules_root):
    """Map Dashboard Chart name -> doc-files, for every `<module>/dashboard_chart/*/*.json`."""
    found = defaultdict(list)
    for path in modules_root.glob("*/dashboard_chart/*/*.json"):
        found[json.loads(path.read_text())["name"]].append(path)
    return found


def _unsynced_dashboard_files(modules_root):
    # frappe/model/sync.py:382 syncs a Dashboard only from `<module>_dashboard/`; a plain
    # `<module>/dashboard/` folder is never read.
    return sorted(modules_root.glob("*/dashboard/*/*.json"))


class TestDashboardDocFiles3785(unittest.TestCase):
    def test_member_status_distribution_is_defined_by_exactly_one_doc_file(self):
        # Scoped to this name: the Member Pronoun Distribution duplicate is #3601/#3788's.
        files = _chart_doc_files_by_name(APP_MODULES)["Member Status Distribution"]
        self.assertEqual([p.parent.name for p in files], ["member_status_distribution"])

    def test_control_the_chart_scan_finds_a_planted_duplicate(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            for folder in ("a", "b"):
                path = Path(tmp) / "m" / "dashboard_chart" / folder / f"{folder}.json"
                path.parent.mkdir(parents=True)
                path.write_text('{"name": "Dup"}')
            self.assertEqual(len(_chart_doc_files_by_name(Path(tmp))["Dup"]), 2)

    def test_no_dashboard_doc_file_sits_in_an_unsynced_folder(self):
        self.assertEqual(_unsynced_dashboard_files(APP_MODULES), [])

    def test_control_the_unsynced_scan_finds_a_planted_file(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            planted = Path(tmp) / "some_module" / "dashboard" / "x" / "x.json"
            planted.parent.mkdir(parents=True)
            planted.write_text("{}")
            self.assertEqual(_unsynced_dashboard_files(Path(tmp)), [planted])

    def test_control_the_synced_dashboard_folder_is_scanned_and_nonempty(self):
        # Guards the scan itself: the synced payments dashboard must be seen by a
        # `*_dashboard` glob, so an empty result above cannot mean a wrong glob.
        self.assertTrue(list(APP_MODULES.glob("*/*_dashboard/*/*.json")))
