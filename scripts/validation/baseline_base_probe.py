#!/usr/bin/env python3
"""Is a baseline file present at the PR's base commit? (#4504)

The one canonical answer to "did this baseline exist at the base?", used by the shrink
and growth gates (imported) and by every `code-validation.yml` step that compares a
baseline against its base (CLI). It was hand-written nine times and the copies drifted
fail-open twice (#4431, #4499): a bad or missing base commit read as "the baseline is
absent", which skips the check.

Exit codes (the CLI, and `probe()`'s return value):

  0  present at the base
  3  absent at the base: a valid base commit that does not contain the path, i.e. a
     legitimately new baseline. The ONLY value a caller may treat as "nothing to compare".
  2  anything else: bad/empty SHA, not a commit in this checkout (shallow clone that
     lacks it), not a repo, git erroring, or a listed blob that cannot be read. Callers
     must fail closed.

Usage: baseline_base_probe.py [--repo DIR] BASE_SHA REPO_RELATIVE_PATH
"""
import argparse
import subprocess
import sys
from pathlib import Path

PRESENT = 0
ABSENT = 3
FAILED_CLOSED = 2


def _probe_run_git(repo, *args):
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True)


def probe_detail(repo, base_sha: str, path: str) -> tuple[int, str]:
    """``(exit_code, reason)``; `reason` is empty unless the probe failed closed."""
    if not base_sha or base_sha.startswith("-"):
        return FAILED_CLOSED, f"base SHA {base_sha!r} is empty or not a revision"
    try:
        commit = _probe_run_git(repo, "cat-file", "-e", f"{base_sha}^{{commit}}")
        if commit.returncode != 0:
            return FAILED_CLOSED, f"base commit {base_sha!r} does not resolve to a commit in this checkout"
        # ls-tree tells an absent path (exit 0, empty) from a broken tree (non-zero);
        # cat-file -e returns 1 for both, so it cannot be the probe for the path.
        listed = _probe_run_git(repo, "ls-tree", base_sha, "--", path)
        if listed.returncode != 0:
            return FAILED_CLOSED, f"git ls-tree failed for {base_sha}: {listed.stderr.strip()}"
        if not listed.stdout.strip():
            return ABSENT, ""
        blob = _probe_run_git(repo, "cat-file", "-e", f"{base_sha}:{path}")
        if blob.returncode != 0:
            return FAILED_CLOSED, f"{path} is listed at {base_sha} but its blob cannot be read"
    except OSError as exc:  # git missing, cwd missing
        return FAILED_CLOSED, f"cannot run git: {exc}"
    return PRESENT, ""


def probe(repo, base_sha: str, path: str) -> int:
    return probe_detail(repo, base_sha, path)[0]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument("base_sha")
    ap.add_argument("path")
    args = ap.parse_args(argv)
    code, reason = probe_detail(Path(args.repo), args.base_sha, args.path)
    if code == FAILED_CLOSED:
        print(f"::error file={args.path}::{reason}; refusing to skip or guess the baseline comparison.")
    return code


if __name__ == "__main__":
    sys.exit(main())
