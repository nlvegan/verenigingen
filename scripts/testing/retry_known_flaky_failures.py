#!/usr/bin/env python3
"""Retry known-flaky test failures once, inside the shard job (#3525).

Runs between "Run Tests" and "Gate on new test failures". A failure of a known
order-dependent flake used to fail the whole job, and the merge queue then rebuilt
everything behind it (~1-2 h per drop). This step re-runs such a failure once, alone.

Rules (each one is a test in scripts/testing/tests/test_retry_known_flaky_failures.py):

* The NEW failures are computed with check_new_test_failures.py's own parser and baseline;
  nothing is parsed twice.
* Retry happens only if EVERY new failure is on verenigingen/tests/known_flaky_tests.txt.
  One unlisted failure (or a setUpClass/import error, which is never a listed test) means
  no retry at all and the gate fails exactly as before.
* The shard is forgiven only if EVERY retry is green. "Forgiven" means this script writes
  the retried ids to --forgiven-out, which the gate reads (--forgiven) and subtracts.
  This script never turns a red result green by itself.
* Never silent: each retry prints a ::warning:: naming test, issue and result, and adds a
  line to $GITHUB_STEP_SUMMARY.
* Fail closed: an unreadable/invalid list exits 2; a retry whose output has no unittest
  summary is "unjudgeable" and forgives nothing.

Exit codes: 0 = done (see --forgiven-out for whether anything was forgiven), 2 = usage/IO/list error.
"""

import argparse
import os
import re
import subprocess
import sys
from collections import namedtuple
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_new_test_failures as gate  # noqa: E402  (reuse, do not duplicate, the parser)

# Fully qualified: dotted module (>=1 segment) + Class + test_method. No wildcard or regex
# characters can match this, and an issue reference is mandatory.
_LINE = re.compile(
    r"^(?P<dotted>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+\.[A-Z][A-Za-z0-9_]*\.test_[A-Za-z0-9_]+)"
    r"\s+#(?P<issue>\d+)\b"
)
_ID = re.compile(r"^(?P<name>\S+) \((?P<dotted>[A-Za-z0-9_.]+)\)$")

Verdict = namedtuple("Verdict", "action to_retry reason")


def parse_flaky_list(text: str) -> dict:
    """{dotted test id: issue number}. Raises ValueError on any malformed line."""
    entries = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            raise ValueError(
                f"line {n}: {line!r} is not '<module>.<Class>.<test_method>  #<issue>' "
                "(no wildcards, no regexes, an issue number is required)"
            )
        if m["dotted"] in entries:
            raise ValueError(f"line {n}: duplicate entry {m['dotted']}")
        entries[m["dotted"]] = int(m["issue"])
    return entries


def failure_id_to_dotted(failure_id: str):
    """'test_x (a.b.C.test_x)' -> 'a.b.C.test_x'; None for hooks (setUpClass ...) and oddities."""
    m = _ID.match(failure_id)
    if not m or not m["dotted"].endswith("." + m["name"]):
        return None
    return m["dotted"]


def decide(results_text: str, baseline: set, flaky: dict) -> Verdict:
    completed = gate.run_completed(results_text)
    if completed is None:
        return Verdict("skip", [], "no end-of-run sentinel; the gate will fail this shard")
    failures = gate.extract_failures(results_text)
    new = sorted(failures - baseline)
    if not new:
        return Verdict("skip", [], "no new failures")
    if sum(completed) != len(failures):
        # Sub-tests or an unparsed result line: something failed that we cannot name.
        return Verdict("skip", [], "suite-reported failures != parsed ids; refusing to retry")
    unlisted = [f for f in new if failure_id_to_dotted(f) not in flaky]
    if unlisted:
        return Verdict("skip", [], f"non-flaky failures present: {unlisted}")
    return Verdict("retry", [failure_id_to_dotted(f) for f in new], "")


_RAN_ONE = re.compile(r"^Ran 1 test in ", re.M)
# Bare OK only: `OK (skipped=1)` / `OK (expected failures=1)` mean the test did not really pass.
_OK = re.compile(r"^OK$", re.M)
_FAILED = re.compile(r"^FAILED \(", re.M)


def judge_retry(rc: int, out: str) -> str:
    """'green' | 'red' | 'unjudgeable'. Green needs exit 0, exactly one test run, an OK line."""
    clean = gate._ANSI.sub("", out)
    if _FAILED.search(clean):
        return "red"
    if not _RAN_ONE.search(clean):
        return "unjudgeable"
    if rc == 0 and _OK.search(clean):
        return "green"
    return "red" if rc != 0 else "unjudgeable"


RETRY_TIMEOUT_SECONDS = 900


def bench_runner(dotted: str, app: str, site: str):
    """Run one test by itself. `--test` takes a bare method name, so the module and
    class are pinned with --module/--case (verified: it runs exactly 'Ran 1 test')."""
    module, cls, method = dotted.rsplit(".", 2)
    try:
        proc = subprocess.run(
            ["bench", "--site", site, "run-tests", "--app", app, "--module", module, "--case", cls, "--test", method],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=RETRY_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        # No unittest summary in this text, so judge_retry calls it unjudgeable.
        return -1, f"retry timed out after {RETRY_TIMEOUT_SECONDS}s"
    return proc.returncode, proc.stdout


def _summary(path, lines):
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def main(argv=None, runner=bench_runner) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--results", required=True)
    ap.add_argument("--baseline", default=str(gate.DEFAULT_BASELINE))
    ap.add_argument("--flaky-list", required=True)
    ap.add_argument("--forgiven-out", required=True)
    ap.add_argument("--app", required=True)
    ap.add_argument("--site", required=True)
    ap.add_argument("--summary-file", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    args = ap.parse_args(argv)

    forgiven_out = Path(args.forgiven_out)
    forgiven_out.unlink(missing_ok=True)  # a stale file must never forgive this run

    try:
        flaky = parse_flaky_list(Path(args.flaky_list).read_text(encoding="utf-8"))
        results_text = Path(args.results).read_text(encoding="utf-8", errors="replace")
        baseline = gate.load_baseline(Path(args.baseline))
    except (OSError, ValueError) as exc:
        print(f"::error::cannot evaluate flaky retry (failing closed): {exc}", file=sys.stderr)
        return 2

    verdict = decide(results_text, baseline, flaky)
    if verdict.action != "retry":
        print(f"No flaky retry: {verdict.reason}")
        return 0

    forgiven, results = [], []
    for dotted in verdict.to_retry:
        issue = flaky[dotted]
        print(f"::group::retry {dotted}")
        rc, out = runner(dotted, args.app, args.site)
        print(out)
        print("::endgroup::")
        result = judge_retry(rc, out)
        results.append(result)
        print(f"::warning::Known flaky test {dotted} (#{issue}) failed in the shard; retried once alone: {result}")
        _summary(args.summary_file, [f"- flaky retry: `{dotted}` (#{issue}) -> **{result}**"])
        if result == "green":
            forgiven.append(f"{dotted.rsplit('.', 1)[1]} ({dotted})")

    if all(r == "green" for r in results):
        forgiven_out.write_text("\n".join(forgiven) + "\n", encoding="utf-8")
        print(f"All {len(results)} retried flaky test(s) green; the gate will not count them.")
    else:
        print("At least one retry was not green; nothing is forgiven and the gate decides.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
