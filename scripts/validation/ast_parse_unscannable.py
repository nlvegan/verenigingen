"""Shared stdlib-only AST helper (#2815/#1094): parse a file, or record that it was unscannable.

`harness_method_shadow_validator.py` and `submittability_drift_validator.py` each carried a
near-identical `_parse(path, unscannable)`. A file that cannot be read or parsed must fail the
gate rather than count as clean, so both append it to a caller-owned list. They differ only in
what they record (the shadow validator a formatted string, the submittability one the Path),
which `describe` carries. Stdlib only, so the pre-commit-style CI job (no frappe) can import it.
"""

import ast
from pathlib import Path


def parse_or_record(path: Path, unscannable: list | None = None, describe=None):
    """Parse `path`; on a read/decode/syntax failure return None and append
    `describe(path, exc)` (default: the Path itself) to `unscannable` when one is given."""
    try:
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (SyntaxError, UnicodeDecodeError, OSError) as exc:
        if unscannable is not None:
            unscannable.append(describe(path, exc) if describe else path)
        return None
