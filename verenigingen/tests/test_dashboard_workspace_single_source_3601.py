"""#3601: each Dashboard / Dashboard Chart / Workspace has ONE source, the standard doc-file.

Maintainer ruling 2026-12-03: the doc-files win. ``fixtures/{dashboard,dashboard_chart,workspace}.json``
used to carry a second copy (older ``modified``, ``is_standard=0``) of eight of them, and
``bench migrate`` flipped the rows between the two.

Two kinds of test:

* a static ratchet: no (doctype, name) is both a doc-file and a fixture entry, and no name is a
  doc-file twice;
* a behavioural test through the REAL migrate sync functions (``import_file_by_path`` as ``sync_all``
  uses it, ``import_doc`` as ``sync_fixtures`` uses it, ``sync_dashboards``, in that order) after the site is put in the state an
  existing site is in. PROBE SHORTCUT, stated: that stale state is written with ``db.set_value``
  (the fixture-shaped values measured on test_site_22: ``is_standard=0``, the Workspace's
  ``module_onboarding``), not by replaying old migrates.
"""

import glob
import importlib
import json
import os

import frappe
from frappe.tests.utils import FrappeTestCase

APP_DIR = frappe.get_app_path("verenigingen")
DOCTYPES = ("Dashboard", "Dashboard Chart", "Workspace")
FIXTURE_FILES = ("dashboard", "dashboard_chart", "workspace")
PATCH = "verenigingen.patches.v2_2.reload_dashboard_workspace_doc_files_3601"
# Present on the old fixture copy of the Workspace, absent from its doc-file.
ABSENT_IN_DOC_FILE = {("Workspace", "Verenigingen"): "module_onboarding"}
FORMER_FIXTURE_DUPLICATES = [
    ("Dashboard", "Member payment development"),
    ("Dashboard Chart", "Member Count by Chapter"),
    ("Dashboard Chart", "Member Count Trends"),
    ("Dashboard Chart", "Members with Outstanding Invoices"),
    ("Dashboard Chart", "Member Pronoun Distribution"),
    ("Workspace", "Verenigingen"),
    ("Workspace", "Verenigingen Payments"),
    ("Workspace", "E-Boekhouden"),
]
SKIP_KEYS = {"creation", "owner", "modified_by", "last_synced_on", "docstatus", "idx"}


def _doc_file_records():
    """{(doctype, name): [paths]} for every standard doc-file of the three doctypes."""
    found = {}
    for path in glob.glob(os.path.join(APP_DIR, "**", "*.json"), recursive=True):
        if os.sep + "fixtures" + os.sep in path:
            continue
        try:
            with open(path) as f:
                data = json.load(f)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("doctype") in DOCTYPES and data.get("name"):
            found.setdefault((data["doctype"], data["name"]), []).append(path)
    return found


def _fixture_records():
    found = set()
    for fname in FIXTURE_FILES:
        path = os.path.join(APP_DIR, "fixtures", fname + ".json")
        if not os.path.exists(path):
            continue
        with open(path) as f:
            found.update((d["doctype"], d["name"]) for d in json.load(f))
    return found


def _overlap_3601(doc_records, fixture_records):
    return sorted(set(doc_records) & set(fixture_records))


class TestDashboardWorkspaceSingleSource3601Static(FrappeTestCase):
    def test_no_record_is_both_a_doc_file_and_a_fixture(self):
        overlap = _overlap_3601(_doc_file_records(), _fixture_records())
        self.assertEqual(overlap, [], f"defined as doc-file AND in fixtures/*.json: {overlap}")

    def test_the_overlap_scan_can_fail(self):
        """Control: the scan sees the real doc-files and flags a planted fixture entry."""
        docs = _doc_file_records()
        self.assertIn(("Workspace", "Verenigingen"), docs)
        self.assertIn(("Dashboard", "Member payment development"), docs)
        self.assertEqual(
            _overlap_3601(docs, {("Workspace", "Verenigingen")}), [("Workspace", "Verenigingen")]
        )

    def test_no_name_is_a_doc_file_twice(self):
        """``member_pronoun_distribution_simple`` was a second doc-file for the same chart name."""
        pronouns = _doc_file_records()[("Dashboard Chart", "Member Pronoun Distribution")]
        self.assertEqual(len(pronouns), 1, pronouns)

    def test_the_fixture_hook_no_longer_lists_these_doctypes(self):
        from verenigingen.hooks.fixtures import fixtures

        listed = {f["doctype"] if isinstance(f, dict) else f for f in fixtures}
        self.assertEqual(listed & set(DOCTYPES), set())


class TestDashboardWorkspaceDocFileWins3601(FrappeTestCase):
    def _doc_file_expected_3601(self):
        """The doc-file content for each record the fixtures used to duplicate."""
        docs = _doc_file_records()
        out = {}
        for key in FORMER_FIXTURE_DUPLICATES:
            # on develop "Member Pronoun Distribution" has a second, `_simple` doc-file: take the real one
            path = [p for p in docs[key] if not p.endswith("_simple.json")][0]
            with open(path) as f:
                out[key] = json.load(f)
        return out

    def _doc_file_paths_3601(self):
        docs = _doc_file_records()
        return [
            [p for p in docs[key] if not p.endswith("_simple.json")][0] for key in FORMER_FIXTURE_DUPLICATES
        ]

    def _make_site_stale(self, expected):
        """The state existing sites are in: the old fixture values won."""
        for (doctype, name), data in expected.items():
            # `modified` is left alone: measured on test_site_22, the fixture copy's stamp equals the doc-file's
            values = {}
            if doctype != "Workspace":
                values["is_standard"] = 0
            if (doctype, name) in ABSENT_IN_DOC_FILE:
                values[ABSENT_IN_DOC_FILE[(doctype, name)]] = "Verenigingen"
            if values and frappe.db.exists(doctype, name):
                frappe.db.set_value(doctype, name, values, update_modified=False)

    def _migrate_sync_sequence(self):
        """The order bench migrate uses: sync_all, post-model-sync patch, sync_fixtures, sync_dashboards."""
        from frappe.modules.import_file import import_file_by_path
        from frappe.utils.dashboard import sync_dashboards
        from frappe.utils.fixtures import import_doc

        # sync_all, narrowed to these records' files: the same non-forced, hash/modified-gated import
        # (the full app sync takes minutes and is irrelevant to them)
        for path in self._doc_file_paths_3601():
            import_file_by_path(path, force=False)
        importlib.import_module(PATCH).execute()
        # sync_fixtures, narrowed to the three fixture files this issue is about (the full call takes
        # minutes): the same import_doc(path, sort=True) it makes for each file in fixtures/
        for fname in FIXTURE_FILES:
            path = os.path.join(APP_DIR, "fixtures", fname + ".json")
            if os.path.exists(path):
                import_doc(path, sort=True)
        sync_dashboards("verenigingen")

    def _db_state_3601(self, expected):
        state = {}
        for (doctype, name), data in expected.items():
            row = frappe.db.get_value(doctype, name, ["modified", "is_standard"] if doctype != "Workspace" else ["modified"], as_dict=True)
            state[(doctype, name)] = dict(row or {})
        return state

    def _assert_rows_equal_doc_files(self, expected):
        for (doctype, name), data in expected.items():
            with self.subTest(record=(doctype, name)):
                doc = frappe.get_doc(doctype, name).as_dict()
                for key, want in data.items():
                    if key in SKIP_KEYS or isinstance(want, (list, dict)):
                        continue
                    if key == "modified":
                        self.assertEqual(str(doc.modified), str(frappe.utils.get_datetime(want)), (doctype, name))
                        continue
                    if key == "content":  # Workspace.validate re-serialises the JSON: compare the data
                        self.assertEqual(json.loads(doc.get(key)), json.loads(want), f"{doctype} {name}: {key}")
                        continue
                    self.assertEqual(doc.get(key) or None, want or None, f"{doctype} {name}: {key}")
                for key, want in data.items():
                    if isinstance(want, list) and key in ("links", "charts", "cards", "roles"):
                        self.assertEqual(len(doc.get(key) or []), len(want), f"{doctype} {name}: {key} rows")
                absent = ABSENT_IN_DOC_FILE.get((doctype, name))
                if absent:
                    self.assertFalse(doc.get(absent), f"{doctype} {name}: {absent} survives from the fixture")

    def test_the_doc_file_is_the_final_state_after_migrate_and_does_not_flip(self):
        expected = self._doc_file_expected_3601()
        # controls: the scenario covers the Workspace, a Dashboard and a Chart, and the rows exist.
        self.assertIn(("Workspace", "Verenigingen"), expected)
        self.assertIn(("Dashboard", "Member payment development"), expected)
        self.assertIn(("Dashboard Chart", "Member Pronoun Distribution"), expected)
        self._make_site_stale(expected)

        self._migrate_sync_sequence()
        first = self._db_state_3601(expected)
        self._assert_rows_equal_doc_files(expected)

        self._migrate_sync_sequence()
        self.assertEqual(self._db_state_3601(expected), first, "the second migrate flipped a row")
        self._assert_rows_equal_doc_files(expected)

    def test_the_patch_is_registered_as_a_post_model_sync_fragment(self):
        fragments = glob.glob(os.path.join(APP_DIR, "patches.d", "post_model_sync", "*3601*.txt"))
        self.assertEqual(len(fragments), 1, fragments)
        with open(fragments[0]) as f:
            self.assertIn(PATCH, f.read())
