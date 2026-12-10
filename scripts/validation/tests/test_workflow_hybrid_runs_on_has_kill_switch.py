"""Every runs-on that can pick the self-hosted `hybrid` runners is the canonical expression (#4118).

The expression carries two guards: the repo variable HYBRID_RUNNERS_DISABLED (manual
fallback to GitHub-hosted during a runner outage) and the fork-PR guard (fork PRs never
run on the self-hosted runners). A hand-edited variant (broken `&&`/`||` precedence, a
`hybird` typo, a block list) would silently lose one of them, so a string runs-on that
mentions the self-hosted runners must be BYTE-EQUAL to the canonical text, and any list
or dict form that mentions them fails.

Required checks stay hosted until runner capacity is proven (2 runners shared org-wide;
a 44 minute wait and a 71 minute pylint leg were measured on #4120).

Parses YAML, so PyYAML is needed (CI and the bench both have it).
"""

import re
import unittest
from pathlib import Path

import yaml

_WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"

CANONICAL = (
    "${{ (vars.HYBRID_RUNNERS_DISABLED == 'true' || (github.event_name == 'pull_request' "
    "&& github.event.pull_request.head.repo.full_name != github.repository)) "
    "&& fromJSON('[\"ubuntu-latest\"]') || fromJSON('[\"self-hosted\",\"linux\",\"x64\",\"hybrid\"]') }}"
)

# Control: hybrid jobs when this was written. A scan that matches nothing must not pass.
_MIN_HYBRID_JOBS = 20

# A runs-on that merely LOOKS self-hosted-ish (typo included) is caught by this loose match.
_MENTIONS_SELF_HOSTED = re.compile(r"hybrid|hybird|self-hosted|selfhosted", re.I)

# Required status check contexts of ruleset 22094017 "Merge gates for default branch",
# read with `gh api repos/nlvegan/verenigingen/rulesets/22094017` on 2026-12-10. They
# stay on GitHub-hosted runners; keep this list in sync with the ruleset.
REQUIRED_CONTEXTS = {
    "Code Quality",
    "Security Scan",
    "Basic Validation",  # matrix legs "(3.10)" / "(3.11)"
    "API Security Audit",
    "Documentation Check",
    "API Contract Validation",
    "Controller Testing",
    "Integration Validation",
    "Quality Gate Summary",
    "validation",
    "fast-validation",
    "👯 Duplicate Helper Guard (ratchet)",
    "🕳️ Swallowed-Exception Guard (ratchet)",
    "🚨 Test Quality Guard (ratchet)",
    "Test Summary",
}


def _jobs():
    for path in sorted(_WORKFLOWS.glob("*.yml")):
        doc = yaml.safe_load(path.read_text())
        for key, job in (doc.get("jobs") or {}).items():
            if isinstance(job, dict) and "runs-on" in job:
                yield path.name, key, job.get("name", key), job["runs-on"]


def _selects_self_hosted(runs_on):
    return bool(_MENTIONS_SELF_HOSTED.search(yaml.safe_dump(runs_on)))


def _hybrid_jobs():
    return [j for j in _jobs() if _selects_self_hosted(j[3])]


class TestHybridRunsOn(unittest.TestCase):
    def test_the_scan_finds_the_hybrid_jobs(self):
        self.assertGreaterEqual(len(_hybrid_jobs()), _MIN_HYBRID_JOBS)

    def test_every_hybrid_runs_on_is_the_canonical_expression(self):
        bad = [
            f"{f}:{key}"
            for f, key, _name, runs_on in _hybrid_jobs()
            if not (isinstance(runs_on, str) and runs_on == CANONICAL)
        ]
        self.assertEqual(bad, [], "hybrid runs-on that is not byte-equal to CANONICAL (or is a list/dict)")

    def test_no_required_check_runs_on_hybrid(self):
        on_hybrid = [
            f"{f}:{key} ({name})"
            for f, key, name, _runs_on in _hybrid_jobs()
            if re.sub(r" \(.*\)$", "", str(name)) in REQUIRED_CONTEXTS or name in REQUIRED_CONTEXTS
        ]
        self.assertEqual(on_hybrid, [], "required checks must stay GitHub-hosted")

    def test_the_required_list_matches_real_jobs(self):
        # Control for the previous test: the names must exist, else it passes vacuously.
        names = {re.sub(r" \(.*\)$", "", str(n)) for _f, _k, n, _r in _jobs()} | {str(n) for _f, _k, n, _r in _jobs()}
        names |= {k for _f, k, _n, _r in _jobs()}
        for context in ("Basic Validation", "API Contract Validation", "fast-validation", "validation"):
            self.assertIn(context, names)


if __name__ == "__main__":
    unittest.main()
