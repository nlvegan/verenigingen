#!/usr/bin/env python3
"""Run the pre-push whole-tree ratchets concurrently, as ONE pre-commit hook.

pre-commit runs hooks one after another. The six always_run validators below each walk the whole
tree on their own, so at pre-push they cost their SUM: 590 s of a measured 1134 s push
(2026-12-09, load ~23; harness-method-shadow 147 s, duplicate-helper 123 s, harness-factory-shadow
116 s, submittability-drift 99 s, reimported-testcase 74 s, harness-super-skip 29 s). Run together
they cost roughly the slowest one.

Contract (pinned by scripts/validation/tests/test_run_whole_tree_ratchets.py):
* every check runs to completion; the hook fails if ANY check fails;
* each check's output is printed whole, under its own id, in a stable order;
* ``SKIP=<id>[,<id>...]`` skips a check by its former hook id, as pre-commit's SKIP did.

    python scripts/validation/run_whole_tree_ratchets.py            # the six defaults
    python scripts/validation/run_whole_tree_ratchets.py --list
    python scripts/validation/run_whole_tree_ratchets.py --check ID CMD... [--check ID CMD...]
"""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

PY = sys.executable
DEFAULT_CHECKS = [
    ("harness-method-shadow-validator", [PY, "scripts/validation/harness_method_shadow_validator.py"]),
    ("duplicate-helper-validator", [PY, "scripts/validation/duplicate_helper_validator.py"]),
    ("harness-factory-shadow-validator", [PY, "scripts/validation/harness_factory_shadow_validator.py"]),
    ("submittability-drift-validator", [PY, "scripts/validation/submittability_drift_validator.py"]),
    ("reimported-testcase-validator", [PY, "scripts/validation/reimported_testcase_validator.py"]),
    ("harness-super-skip-validator", [PY, "scripts/validation/harness_super_skip_validator.py"]),
]


def parse_checks(argv):
    """`--check ID CMD...` groups; no groups means the defaults."""
    checks, current = [], None
    for arg in argv:
        if arg == "--check":
            current = [None, []]
            checks.append(current)
        elif current is None:
            raise SystemExit(f"unexpected argument {arg!r}; use --check ID CMD...")
        elif current[0] is None:
            current[0] = arg
        else:
            current[1].append(arg)
    for check_id, cmd in checks:
        if not check_id or not cmd:
            raise SystemExit("each --check needs an id and a command")
    return [(check_id, cmd) for check_id, cmd in checks] or DEFAULT_CHECKS


def run_one(check):
    check_id, cmd = check
    start = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return check_id, proc.returncode, proc.stdout + proc.stderr, time.monotonic() - start


def main(argv):
    if argv == ["--list"]:
        print("\n".join(check_id for check_id, _ in DEFAULT_CHECKS))
        return 0
    checks = parse_checks(argv)
    skip = {s.strip() for s in os.environ.get("SKIP", "").split(",") if s.strip()}
    to_run = [c for c in checks if c[0] not in skip]
    for check_id, _ in checks:
        if check_id in skip:
            print(f"=== {check_id}: SKIPPED (SKIP env)")
    with ThreadPoolExecutor(max_workers=min(len(to_run), os.cpu_count() or 1) or 1) as pool:
        results = list(pool.map(run_one, to_run))
    failed = []
    for check_id, rc, output, seconds in results:
        status = "ok" if rc == 0 else f"FAILED (exit {rc})"
        print(f"=== {check_id}: {status} in {seconds:.1f}s")
        if output.strip():
            print(output.rstrip())
        if rc != 0:
            failed.append(check_id)
    if failed:
        print(f"\nwhole-tree ratchets failed: {', '.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
