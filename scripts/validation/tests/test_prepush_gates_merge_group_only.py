"""The Pre-push gates workflow runs on merge-queue builds only.

Every commit pushed from the bench already passes these hooks in the local pre-push hook, and
in 563 CI runs (2026-12-10..17) the job never failed. Running it on every push and PR queued it
on the two shared hybrid runners for hours and starved the ratchet jobs behind it, which stalled
auto-approval and the merge queue. The maintainer kept only the merge_group trigger
(2026-12-17). This pins that, so a per-push trigger does not quietly come back.
"""

import pathlib
import unittest

import yaml

WORKFLOW = pathlib.Path(__file__).resolve().parents[3] / ".github" / "workflows" / "prepush-gates.yml"


def _triggers(text):
    doc = yaml.safe_load(text)
    # PyYAML (YAML 1.1) parses the bare key `on` as the boolean True.
    on = doc.get("on", doc.get(True))
    return set(on) if isinstance(on, dict) else set(on or [])


class TestPrepushGatesMergeGroupOnly(unittest.TestCase):
    def test_the_workflow_triggers_on_merge_group_only(self):
        self.assertEqual(_triggers(WORKFLOW.read_text()), {"merge_group"})

    def test_control_a_push_or_pull_request_trigger_is_seen(self):
        text = "on:\n  merge_group:\n    types: [checks_requested]\n  push:\n    branches: [develop]\n  pull_request:\n"
        self.assertEqual(_triggers(text), {"merge_group", "push", "pull_request"})


if __name__ == "__main__":
    unittest.main()
