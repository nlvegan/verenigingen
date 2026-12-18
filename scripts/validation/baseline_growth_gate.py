#!/usr/bin/env python3
"""Per-KEY "Baseline did not grow" gate shared by every count-baseline ratchet (#4223).

THE HOLE THIS CLOSES
--------------------
Each ratchet in ``code-validation.yml`` used to compare only the SUM of its baseline's
counts. A PR that fixed one baselined site, added a different one and regenerated the
baseline left the sum unchanged and passed every step: the new defect was recorded, not
fixed (measured on #4202's ratchet, 140 -> 140 sites, exit 0).

WHAT THIS DOES INSTEAD
----------------------
Compares the PR's baseline to the base's KEY BY KEY. A key that is new, or whose count is
higher, fails, even when the total shrank.

* Validator UNCHANGED in the PR: the base is the baseline committed at the base sha, which
  the "Baseline is in sync with the tree" step keeps equal to the base tree's census.
* Validator CHANGED in the PR (the old steps simply ``exit 0``; #950 is the same hole in
  the order-dependence ratchet): the HEAD validator is copied INTO a worktree of the base
  sha and re-scans the BASE tree. A PR that widens detection sees the widening on both
  sides and passes; one that records a new site, or edits the validator to hide it, fails.
  Fail closed: a validator that crashes on the base tree fails the gate, with exit 2
  (exit 1 means growth), so the workflow can say which of the two happened.
* File renames (``git diff -M``) re-key the base entries, so a pure move is not growth.
  A moved or renamed function inside a file IS growth (new key): it needs the review a
  new site gets, or a fix, or the validator's own ``-ok`` marker.

Baseline line shape: ``<key>::<count>`` with an optional trailing ``  # comment``; the key may
itself contain ``::``. A line with no ``::<count>`` is one entry. A repeated key is summed.

CENSUS COMMAND: after ``--``, the arguments for the HEAD validator run on the base tree, with
``{baseline}`` replaced by the path it must write (default: ``--update-baseline``, which the
validators that regenerate in place accept). Example:
``-- --update-baseline {baseline}`` for the validators that take the path as an argument.
"""
import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

EXIT_GROWTH = 1  # a key is new or higher
EXIT_FAILED_CLOSED = 2  # the comparison itself was impossible (census crashed, base unreadable)
LINE = re.compile(r"^(?P<key>.+)::(?P<count>\d+)$")
COMMENT = re.compile(r"\s+#.*$")  # a trailing `  # comment`; `#` inside a key has no space before it
# A literal token in validator args, substituted with str.replace(), not an f-string placeholder (#3096 census).
BASELINE_TOKEN = "{baseline}"


def parse_counts(text: str, marker: str = "") -> dict[str, int]:
    """Baseline text -> {key: count}. With `marker`, only lines containing it count."""
    out: dict[str, int] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or (marker and marker not in line):
            continue
        line = COMMENT.sub("", line)
        match = LINE.match(line)
        # A line with no `::<count>` (the harness / admin-label / teardown baselines) is one entry.
        key, count = (match["key"], int(match["count"])) if match else (line, 1)
        out[key] = out.get(key, 0) + count
    return out


def parse_renames(name_status: str) -> dict[str, str]:
    """`git diff -M --name-status` text -> {old path: new path}, renames only."""
    out: dict[str, str] = {}
    for line in name_status.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].startswith("R"):
            out[parts[1]] = parts[2]
    return out


def apply_renames(base: dict[str, int], renames: dict[str, str], prefix: str = "") -> dict[str, int]:
    """Re-key base entries whose FILE was renamed.

    The path is the key's first `::` segment (after an optional leading `KIND `, as the
    order-dependence baseline writes it). `prefix` is what the baseline strips from repo paths.
    """
    out: dict[str, int] = {}
    for key, count in base.items():
        head, sep, rest = key.partition("::")
        lead, space, path = head.rpartition(" ")
        new_path = renames.get(prefix + path)
        if new_path is not None and new_path.startswith(prefix):
            path = new_path[len(prefix):]
        new_key = f"{lead}{space}{path}{sep}{rest}"
        out[new_key] = out.get(new_key, 0) + count
    return out


def growth_problems(base: dict[str, int], head: dict[str, int]) -> list[str]:
    """Per-KEY growth: a new key, or a higher count, fails even if the total shrank."""
    return [
        f"{key}: {base.get(key, 0)} -> {count}"
        for key, count in sorted(head.items())
        if count > base.get(key, 0)
    ]


def _gate_git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)


def _census_with_head_validator(repo: Path, base_sha: str, baseline: str, validator: str,
                                validator_args: list[str], marker: str) -> dict[str, int]:
    """Run the HEAD validator over the BASE tree and read the baseline it writes there.

    The validator is copied into the base tree because every one of them derives its repo
    root, and so its keys, from its own file location.
    """
    validator_args = validator_args or ["--update-baseline"]
    with tempfile.TemporaryDirectory() as tmp:
        base_wt = Path(tmp) / "base-tree"
        added = _gate_git("worktree", "add", "--detach", str(base_wt), base_sha, cwd=repo)
        if added.returncode != 0:
            raise RuntimeError(f"cannot check out base tree {base_sha}: {added.stderr.strip()}")
        try:
            target = base_wt / validator
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(repo / validator, target)
            ran = subprocess.run(
                [sys.executable, validator, *[a.replace(BASELINE_TOKEN, str(base_wt / baseline)) for a in validator_args]],
                cwd=str(base_wt), capture_output=True, text=True,
            )
            if ran.returncode != 0:
                raise RuntimeError(f"HEAD validator failed on the base tree:\n{(ran.stdout + ran.stderr)[-2000:]}")
            return parse_counts((base_wt / baseline).read_text(encoding="utf-8"), marker)
        finally:
            _gate_git("worktree", "remove", "--force", str(base_wt), cwd=repo)


def base_counts(repo: Path, args: argparse.Namespace) -> dict[str, int] | None:
    """The base side of the comparison, or None when the base has no baseline yet."""
    # Only "the path is absent at a valid base commit" means no baseline yet (#4431). Any other
    # git failure (bad/unfetched/shallow-missing sha, not a commit, git itself erroring) must
    # not read as absence, so probe the commit and the path separately instead of parsing stderr.
    commit = _gate_git("cat-file", "-e", f"{args.base_sha}^{{commit}}", cwd=repo)
    if commit.returncode != 0:
        raise RuntimeError(f"base {args.base_sha} is not a commit in this checkout: {commit.stderr.strip()}")
    # ls-tree separates "absent" (exit 0, empty) from a broken tree (non-zero); cat-file -e
    # returns 1 for a path whose blob is merely missing, which would read as absent.
    listed = _gate_git("ls-tree", args.base_sha, "--", args.baseline, cwd=repo)
    if listed.returncode != 0:
        raise RuntimeError(f"cannot list {args.baseline} at {args.base_sha}: {listed.stderr.strip()}")
    if not listed.stdout.strip():
        return None
    shown = _gate_git("show", f"{args.base_sha}:{args.baseline}", cwd=repo)
    if shown.returncode != 0:
        raise RuntimeError(f"cannot read {args.baseline} at {args.base_sha}: {shown.stderr.strip()}")
    unchanged = _gate_git("diff", "--quiet", args.base_sha, "HEAD", "--", args.validator, cwd=repo).returncode == 0
    if unchanged:
        return parse_counts(shown.stdout, args.marker)
    print(f"{args.validator} changed in this PR: re-scanning the base tree with the PR's validator.")
    return _census_with_head_validator(
        repo, args.base_sha, args.baseline, args.validator, args.validator_args, args.marker
    )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-sha", required=True)
    ap.add_argument("--baseline", required=True, help="repo-relative baseline path")
    ap.add_argument("--validator", required=True, help="repo-relative path of the validator/scanner")
    ap.add_argument("--marker", default="", help="only count lines containing this text (e.g. '# clone family')")
    ap.add_argument("--path-prefix", default="", help="prefix the baseline strips from repo paths")
    ap.add_argument("--repo", default=".", help="the head checkout (default: cwd)")
    ap.add_argument("validator_args", nargs=argparse.REMAINDER,
                    help="after `--`: extra arguments for the census run, e.g. -- --root scripts")
    args = ap.parse_args(argv)
    args.validator_args = [a for a in args.validator_args if a != "--"]

    try:
        return _check(args)
    except Exception as exc:  # noqa: BLE001 - fail closed: exit 1 must only ever mean genuine growth
        # Not BaseException: Ctrl-C / SystemExit must still propagate.
        print(f"::error::baseline growth gate failed closed: {type(exc).__name__}: {exc}")
        return EXIT_FAILED_CLOSED


def _check(args) -> int:
    repo = Path(args.repo).resolve()
    base = base_counts(repo, args)
    if base is None:
        print("No baseline on the base branch yet - nothing to compare.")
        return 0

    renames = parse_renames(_gate_git("diff", "-M", "--name-status", args.base_sha, "HEAD", cwd=repo).stdout)
    base = apply_renames(base, renames, args.path_prefix)
    head = parse_counts((repo / args.baseline).read_text(encoding="utf-8"), args.marker)
    problems = growth_problems(base, head)
    print(f"baseline entries: base={sum(base.values())}  head={sum(head.values())}  (compared per key)")
    if problems:
        print(f"::error file={args.baseline}::{len(problems)} baseline key(s) are new or higher than at the base:")
        print("\n".join(problems))
        return EXIT_GROWTH
    print("Baseline did not grow.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
