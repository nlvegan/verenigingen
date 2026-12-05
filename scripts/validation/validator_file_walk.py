"""Shared .py-file walk for the baseline-ratchet validators (#2932).

Moved here verbatim from four byte-identical copies (`error_swallow_validator`,
`failed_write_validator`, `log_error_arg_order_validator`,
`db_clock_date_window_validator`), each of which keeps `_iter_py` as an import alias so
its callers (and tests that patch `module._iter_py`) are unchanged.
"""

import os
from pathlib import Path


def iter_py_files(paths: list[str]):
    """Yield the .py files under `paths`, each PHYSICAL file exactly once.

    A symlinked module and its target are two `os.walk` entries but one file, and
    the validators key findings by `path.resolve()` -- so both visits would land on the
    SAME baseline key and double its count (#588: `templates/pages/me.py` is a symlink
    to `member_portal.py`, which recorded four swallow sites as `::2`; the gate fires on
    `count > baseline`, so `2 > 2` is false and a second real swallow went unnoticed).

    Deduping here rather than in the path-relativiser also means the file is parsed once
    instead of twice. The real file is preferred over the link so the baseline key names a
    path a reader can open, and the walk is sorted so which of two links to the same target
    wins does not depend on directory order.
    """
    candidates: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            for dirpath, dirnames, filenames in os.walk(p):
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d not in {"node_modules", ".git", "__pycache__", "worktrees", ".claude", "archived"}
                ]
                candidates.extend(Path(dirpath) / fn for fn in filenames if fn.endswith(".py"))
        elif p.suffix == ".py" and p.exists():
            candidates.append(p)

    seen: set[Path] = set()
    for path in sorted(candidates, key=lambda q: (q.is_symlink(), str(q))):
        target = path.resolve()
        if target in seen:
            continue
        seen.add(target)
        yield path
