"""Every runs-on that can pick the self-hosted `hybrid` runners must carry the kill switch (#4118).

Two guards live in the expression: the repo variable HYBRID_RUNNERS_DISABLED (manual
fallback to GitHub-hosted during a runner outage) and the fork-PR guard (fork PRs
never run on the self-hosted runners). A job added later with only one of them, or
with a bare `runs-on: [self-hosted, ...]`, would either strand required checks in an
outage or hand a fork PR our runner.

Stdlib-only and line-based, like its siblings.
"""

import re
import unittest
from pathlib import Path

_WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"
_RUNS_ON = re.compile(r"^\s*runs-on:\s*(.*)$")
_SELECTS_SELF_HOSTED = re.compile(r"hybrid|self-hosted")

# Control: jobs known to use the hybrid expression when this was written (32). A scan
# that matches nothing must not pass vacuously.
_MIN_HYBRID_JOBS = 30

_KILL_SWITCH = "vars.HYBRID_RUNNERS_DISABLED == 'true'"
_FORK_GUARD = "github.event.pull_request.head.repo.full_name != github.repository"


def _hybrid_runs_on():
    found = []
    for path in sorted(_WORKFLOWS.glob("*.yml")):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            match = _RUNS_ON.match(line)
            if match and _SELECTS_SELF_HOSTED.search(match.group(1)):
                found.append((path.name, number, match.group(1)))
    return found


class TestHybridRunsOnKillSwitch(unittest.TestCase):
    def test_the_scan_finds_the_hybrid_jobs(self):
        self.assertGreaterEqual(len(_hybrid_runs_on()), _MIN_HYBRID_JOBS)

    def test_every_hybrid_runs_on_has_kill_switch_and_fork_guard(self):
        missing = [
            f"{name}:{number}"
            for name, number, expr in _hybrid_runs_on()
            if _KILL_SWITCH not in expr or _FORK_GUARD not in expr
        ]
        self.assertEqual(
            missing,
            [],
            "runs-on can select the hybrid runners without both the "
            "HYBRID_RUNNERS_DISABLED kill switch and the fork-PR guard",
        )


if __name__ == "__main__":
    unittest.main()
