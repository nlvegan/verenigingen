#!/usr/bin/env python3
"""
Permission Bypass Validator

Detects new ignore_permissions=True usages in code changes.
Flags additions that lack security justification comments.

This validator ensures that permission bypasses are:
1. Intentional and documented
2. In appropriate locations (tests, patches, setup are LOW risk)
3. Accompanied by security justification comments for HIGH risk code

Risk Classification:
- LOW: Tests, patches, setup files, fixtures
- MEDIUM: Background jobs, webhooks with auth, admin utilities
- HIGH: API endpoints, services, user-facing code

Usage:
    # Check staged files (pre-commit)
    python permission_bypass_validator.py --pre-commit

    # Check specific files
    python permission_bypass_validator.py file1.py file2.py

    # Check all files (full scan)
    python permission_bypass_validator.py --all

    # Check with baseline (only new additions)
    python permission_bypass_validator.py --baseline

Known blind spot (#3388): text inside a string literal is never a finding, so
an EXECUTED string is not flagged: frappe.safe_eval / exec / eval of a code
string, or a code template written to a file and imported later. Review those
by hand; the AST cannot tell a docstring from a program held in a string.

Exit Codes:
    0 - No issues found
    1 - Issues found (new permission bypasses without justification)
    2 - Error during execution
"""

import argparse
import ast
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple


class RiskLevel(Enum):
    """Risk classification for permission bypass locations"""
    LOW = "low"       # Tests, patches, setup
    MEDIUM = "medium" # Background jobs, webhooks
    HIGH = "high"     # API, services, user-facing


@dataclass
class PermissionBypassFinding:
    """Represents a found permission bypass instance"""
    file_path: str
    line_number: int
    line_content: str
    risk_level: RiskLevel
    has_justification: bool
    justification_text: Optional[str] = None


# How many lines above a bypass a justification comment still counts (#971:
# the old window of 5 missed a real "# Security:" block 7 lines up).
JUSTIFICATION_LOOKBACK_LINES = 10

# Patterns that indicate security justification comments
JUSTIFICATION_PATTERNS = [
    r'#\s*Security:',
    r'#\s*SECURITY:',
    r'#\s*security\s+justification',
    r'#\s*Security\s+justification',
    r'#\s*ignore_permissions\s+acceptable',
    r'#\s*Permission\s+bypass\s+justified',
    r'""".*Security.*ignore_permissions.*"""',
    r"'''.*Security.*ignore_permissions.*'''",
]

# LOW risk path patterns (acceptable with minimal review)
LOW_RISK_PATTERNS = [
    r'/tests/',
    r'/test_',
    r'_test\.py$',
    r'/patches/',
    r'/setup/',
    r'/fixtures/',
    r'setup\.py$',
    r'install\.py$',
    r'/migration/',
]

# MEDIUM risk path patterns (acceptable with authentication/admin context)
MEDIUM_RISK_PATTERNS = [
    r'/utils/background',
    r'/utils/bulk_',
    r'/utils/cleanup',
    r'/utils/migration',
    r'/email/',
    r'_sync\.py$',
    r'/e_boekhouden/',
    r'/workspace_',
    r'webhook.*\.py$',
]

# scripts/ files are rated by content, not path (see classify_risk_level)
SCRIPTS_PATH_PATTERN = re.compile(r'(?:^|/)scripts/')

# HIGH risk path patterns (require explicit justification)
HIGH_RISK_PATTERNS = [
    r'/api/',
    r'/services/',
    r'/web_form/',
    r'/www/',
    r'/templates/pages/',
    r'permissions\.py$',
    r'/doctype/.*/[^/]+\.py$',  # DocType controllers
]


def _is_whitelist_decorator(node: ast.expr) -> bool:
    """True for `@whitelist`, `@frappe.whitelist` and their called forms."""
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr == "whitelist"
    return isinstance(node, ast.Name) and node.id == "whitelist"


def has_whitelisted_function(content: str) -> bool:
    """Whether the source defines any `@frappe.whitelist()` function (#3388).

    Falls back to a text match when the file does not parse, so a syntax error
    cannot downgrade an endpoint file to MEDIUM.
    """
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return re.search(r'^\s*@(?:frappe\.)?whitelist\b', content, re.MULTILINE) is not None
    return any(
        _is_whitelist_decorator(dec)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for dec in node.decorator_list
    )


def classify_risk_level(file_path: str, content: Optional[str] = None) -> RiskLevel:
    """Classify risk level based on file path (and, for scripts/, its content)"""
    path_str = str(file_path)

    # Check LOW risk first
    for pattern in LOW_RISK_PATTERNS:
        if re.search(pattern, path_str):
            return RiskLevel.LOW

    # #3388: scripts/ files have no /api/ in their path, so a whitelisted
    # function there fell through to MEDIUM, where the check is comment-only
    # (exit 1 needs HIGH). A bare scripts/ module is not HTTP-dispatchable
    # (frappe.get_attr raises AppNotInstalledError), but a wrapper under
    # verenigingen/ can expose it (verenigingen/monitoring/zabbix_integration.py
    # does), so HIGH is a deliberately conservative tier, not "user-facing".
    if content is not None and SCRIPTS_PATH_PATTERN.search(path_str) and has_whitelisted_function(content):
        return RiskLevel.HIGH

    # Check HIGH risk
    for pattern in HIGH_RISK_PATTERNS:
        if re.search(pattern, path_str):
            return RiskLevel.HIGH

    # Check MEDIUM risk
    for pattern in MEDIUM_RISK_PATTERNS:
        if re.search(pattern, path_str):
            return RiskLevel.MEDIUM

    # Default to MEDIUM for unclassified
    return RiskLevel.MEDIUM


def has_security_justification(lines: List[str], line_number: int) -> Tuple[bool, Optional[str]]:
    """
    Check if there's a security justification comment near the permission bypass.

    Looks for justification in:
    - Same line (inline comment)
    - Previous JUSTIFICATION_LOOKBACK_LINES lines (comment block before)
    - Docstring of containing function
    """
    # Check same line
    current_line = lines[line_number - 1] if line_number <= len(lines) else ""
    for pattern in JUSTIFICATION_PATTERNS:
        if re.search(pattern, current_line, re.IGNORECASE):
            match = re.search(r'#\s*(.+)$', current_line)
            return True, match.group(1) if match else current_line

    # Check previous JUSTIFICATION_LOOKBACK_LINES lines
    start_idx = max(0, line_number - 1 - JUSTIFICATION_LOOKBACK_LINES)
    for i in range(line_number - 2, start_idx - 1, -1):
        if i < 0 or i >= len(lines):
            continue
        line = lines[i]
        for pattern in JUSTIFICATION_PATTERNS:
            if re.search(pattern, line, re.IGNORECASE):
                # Extract the justification text
                match = re.search(r'#\s*(.+)$', line)
                return True, match.group(1) if match else line

    # Check for docstring justification (look back for def/class and docstring)
    for i in range(line_number - 2, max(0, line_number - 30), -1):
        line = lines[i].strip()
        if line.startswith('"""') or line.startswith("'''"):
            # Found a docstring, check for security mention
            docstring_lines = []
            for j in range(i, min(len(lines), i + 20)):
                docstring_lines.append(lines[j])
                if (lines[j].strip().endswith('"""') or lines[j].strip().endswith("'''")) and j > i:
                    break
            docstring = '\n'.join(docstring_lines)
            if 'security' in docstring.lower() and 'ignore_permissions' in docstring.lower():
                return True, "Documented in docstring"

    return False, None


def find_variable_bypass_lines(content: str) -> List[int]:
    """Line numbers of `f(..., ignore_permissions=<non-literal>)` keyword arguments.

    #971: a caller-controlled bypass forwarded as a variable
    (`doc.save(ignore_permissions=ignore_permissions)`) never matched the
    literal-True regex. Literal True is still found by the regex in
    find_permission_bypasses; literal False/None are not bypasses.
    """
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return []
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for kw in node.keywords:
            if kw.arg != "ignore_permissions" or isinstance(kw.value, ast.Constant):
                continue
            lines.append(kw.value.lineno)
    return sorted(set(lines))


def _is_bypass_value(node: ast.AST) -> bool:
    """False only for a literal falsy constant (False/None/0); anything else may bypass."""
    return not (isinstance(node, ast.Constant) and not node.value)


def _dict_expr_sets_bypass(node: ast.AST) -> bool:
    """True for a literal `{"ignore_permissions": X}` or `dict(ignore_permissions=X)`."""
    if isinstance(node, ast.Dict):
        return any(
            isinstance(k, ast.Constant) and k.value == "ignore_permissions" and _is_bypass_value(v)
            for k, v in zip(node.keys, node.values)
        )
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        return any(kw.arg == "ignore_permissions" and _is_bypass_value(kw.value) for kw in node.keywords)
    return False


def _scope_bypass_names(scope: ast.AST) -> Set[str]:
    """Names bound, directly in this scope (not nested defs), to a bypass dict.

    Binding = `n = {...}` / `n = dict(...)` / `n: T = ...`, or a later
    `n["ignore_permissions"] = X`. Flow order is ignored on purpose: a name that
    carries the key anywhere in the scope is treated as carrying it at the call.
    """
    names: Set[str] = set()
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(node))
        targets, value = [], None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        if value is None:
            continue
        for t in targets:
            if isinstance(t, ast.Name) and _dict_expr_sets_bypass(value):
                names.add(t.id)
            elif (
                isinstance(t, ast.Subscript)
                and isinstance(t.value, ast.Name)
                and isinstance(t.slice, ast.Constant)
                and t.slice.value == "ignore_permissions"
                and _is_bypass_value(value)
            ):
                names.add(t.value.id)
    return names


def find_unpacked_bypass_lines(content: str) -> List[int]:
    """Line numbers of `f(**D)` where D carries an `ignore_permissions` key (#3532).

    Scope, stated precisely: D is either a dict literal / `dict(...)` written in
    the call itself, or a plain local name bound (in the same or an enclosing
    function/module scope) to such a literal or assigned
    `name["ignore_permissions"] = ...`. A dict built elsewhere (a parameter, a
    call result, `dict.update`, `setdefault`, a comprehension) is NOT resolved.
    """
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return []
    lines: Set[int] = set()

    def visit(scope: ast.AST, inherited: Set[str]) -> None:
        bound = inherited | _scope_bypass_names(scope)
        stack = list(ast.iter_child_nodes(scope))
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                visit(node, bound)
                continue
            stack.extend(ast.iter_child_nodes(node))
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg is None and (
                    _dict_expr_sets_bypass(kw.value)
                    or (isinstance(kw.value, ast.Name) and kw.value.id in bound)
                ):
                    lines.add(kw.value.lineno)

    visit(tree, set())
    return sorted(lines)


def find_string_literal_spans(content: str) -> List[Tuple[int, int, int, int]]:
    """(lineno, col, end_lineno, end_col) of every str literal / f-string.

    Columns are UTF-8 byte offsets, as the ast module reports them. Returns []
    when the source does not parse, which keeps the plain text scan.
    """
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return []
    return [
        (n.lineno, n.col_offset, n.end_lineno, n.end_col_offset)
        for n in ast.walk(tree)
        if isinstance(n, ast.JoinedStr) or (isinstance(n, ast.Constant) and isinstance(n.value, str))
    ]


def _inside_string_literal(spans, line_number: int, line: str, char_col: int) -> bool:
    """Whether the text at char_col of the line sits inside a string literal.

    A bypass named in a docstring or in a code template held in a string is
    not executed, so it is not a finding.
    """
    pos = (line_number, len(line[:char_col].encode("utf-8")))
    return any(s[0] <= line_number <= s[2] and (s[0], s[1]) <= pos < (s[2], s[3]) for s in spans)


def find_permission_bypasses(file_path: str) -> List[PermissionBypassFinding]:
    """Find all ignore_permissions=True usages in a file"""
    findings = []

    try:
        with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
            lines = content.split('\n')
    except (IOError, OSError) as e:
        print(f"Warning: Could not read {file_path}: {e}", file=sys.stderr)
        return findings

    risk_level = classify_risk_level(file_path, content)

    # Pattern to find ignore_permissions=True
    pattern = r'ignore_permissions\s*=\s*True'

    variable_lines = set(find_variable_bypass_lines(content)) | set(find_unpacked_bypass_lines(content))
    string_spans = None  # parsed lazily: most lines never match

    for i, line in enumerate(lines, 1):
        # Every match on the line is examined: a string mention must not hide a
        # real bypass later on the same line.
        matches = list(re.finditer(pattern, line))
        if matches and string_spans is None:
            string_spans = find_string_literal_spans(content)
        match = any(not _inside_string_literal(string_spans, i, line, m.start()) for m in matches)
        if matches and not match and i not in variable_lines:
            continue
        if match or i in variable_lines:
            # Skip commented lines
            stripped = line.strip()
            if stripped.startswith('#'):
                continue

            has_justification, justification_text = has_security_justification(lines, i)

            finding = PermissionBypassFinding(
                file_path=file_path,
                line_number=i,
                line_content=line.strip(),
                risk_level=risk_level,
                has_justification=has_justification,
                justification_text=justification_text,
            )
            findings.append(finding)

    return findings


def get_staged_files() -> List[str]:
    """Get list of staged Python files for pre-commit"""
    try:
        result = subprocess.run(
            ['git', 'diff', '--cached', '--name-only', '--diff-filter=ACMR'],
            capture_output=True,
            text=True,
            check=True
        )
        files = result.stdout.strip().split('\n')
        return [f for f in files if f.endswith('.py') and f]
    except subprocess.CalledProcessError:
        return []


def get_changed_files() -> List[str]:
    """Get list of changed Python files (staged + unstaged)"""
    try:
        result = subprocess.run(
            ['git', 'diff', '--name-only', 'HEAD'],
            capture_output=True,
            text=True,
            check=True
        )
        files = result.stdout.strip().split('\n')
        return [f for f in files if f.endswith('.py') and f]
    except subprocess.CalledProcessError:
        return []


def get_all_python_files(base_paths=('verenigingen', 'scripts')) -> List[str]:
    """Get all Python files in the codebase.

    #1076: the old single-root default ('verenigingen') meant `--all` never
    looked at scripts/ -- a real importable package holding permission-bypass
    usages of its own that have never been triaged. Accepts a single string
    too, for any external caller still passing one positionally.
    """
    if isinstance(base_paths, str):
        base_paths = (base_paths,)

    files = []
    for base_path in base_paths:
        base = Path(base_path)
        if not base.exists():
            continue

        for path in base.rglob('*.py'):
            # Skip archived directories
            path_str = str(path)
            if any(skip in path_str for skip in ['archived_', '/archived/', '__pycache__']):
                continue
            files.append(str(path))

    return files


def format_findings(findings: List[PermissionBypassFinding], verbose: bool = False) -> str:
    """Format findings for display"""
    if not findings:
        return "✅ No permission bypass issues found.\n"

    output = []

    # Group by risk level
    high_risk = [f for f in findings if f.risk_level == RiskLevel.HIGH and not f.has_justification]
    medium_risk = [f for f in findings if f.risk_level == RiskLevel.MEDIUM and not f.has_justification]
    low_risk = [f for f in findings if f.risk_level == RiskLevel.LOW and not f.has_justification]
    documented = [f for f in findings if f.has_justification]

    # Report HIGH risk issues (blocking)
    if high_risk:
        output.append("\n🚨 HIGH RISK - Permission bypasses requiring security justification:")
        output.append("-" * 70)
        for f in high_risk:
            output.append(f"  {f.file_path}:{f.line_number}")
            output.append(f"    {f.line_content}")
            output.append(f"    ⚠️  Add security justification comment: # Security: <reason>")
            output.append("")

    # Report MEDIUM risk issues (warning)
    if medium_risk:
        output.append("\n⚠️  MEDIUM RISK - Permission bypasses (consider adding justification):")
        output.append("-" * 70)
        for f in medium_risk:
            output.append(f"  {f.file_path}:{f.line_number}")
            output.append(f"    {f.line_content}")
            output.append("")

    # Report LOW risk (info only in verbose mode)
    if verbose and low_risk:
        output.append("\nℹ️  LOW RISK - Permission bypasses (tests/patches/setup):")
        output.append("-" * 70)
        for f in low_risk:
            output.append(f"  {f.file_path}:{f.line_number}")
            output.append("")

    # Report documented items in verbose mode
    if verbose and documented:
        output.append("\n✅ DOCUMENTED - Permission bypasses with security justification:")
        output.append("-" * 70)
        for f in documented:
            output.append(f"  {f.file_path}:{f.line_number}")
            if f.justification_text:
                output.append(f"    Justification: {f.justification_text[:80]}...")
            output.append("")

    # Summary
    output.append("\n" + "=" * 70)
    output.append("SUMMARY:")
    output.append(f"  🚨 HIGH risk without justification: {len(high_risk)}")
    output.append(f"  ⚠️  MEDIUM risk without justification: {len(medium_risk)}")
    output.append(f"  ℹ️  LOW risk (acceptable): {len(low_risk)}")
    output.append(f"  ✅ Documented: {len(documented)}")
    output.append("")

    if high_risk:
        output.append("❌ FAILED: Add security justification comments to HIGH risk files.")
        output.append("   Example: # Security: Authenticated via webhook HMAC signature")
    else:
        output.append("✅ PASSED: No undocumented HIGH risk permission bypasses found.")

    return '\n'.join(output)


def main():
    """Main entry point"""
    parser = argparse.ArgumentParser(
        description='Validate permission bypass usages (ignore_permissions=True)'
    )
    parser.add_argument(
        '--pre-commit',
        action='store_true',
        help='Check only staged files (for pre-commit hook)'
    )
    parser.add_argument(
        '--all',
        action='store_true',
        help='Check all Python files in codebase'
    )
    parser.add_argument(
        '--baseline',
        action='store_true',
        help='Check only changed files (staged + unstaged)'
    )
    parser.add_argument(
        '--verbose', '-v',
        action='store_true',
        help='Show all findings including LOW risk and documented'
    )
    parser.add_argument(
        '--strict',
        action='store_true',
        help='Fail on MEDIUM risk findings too'
    )
    parser.add_argument(
        'files',
        nargs='*',
        help='Specific files to check'
    )

    args = parser.parse_args()

    # Determine which files to check
    if args.files:
        files_to_check = [f for f in args.files if f.endswith('.py')]
    elif args.pre_commit:
        files_to_check = get_staged_files()
        if not files_to_check:
            print("ℹ️  No staged Python files to check.")
            return 0
    elif args.all:
        files_to_check = get_all_python_files()
        if not files_to_check:
            # A misconfigured run (wrong cwd, both scan roots renamed/moved)
            # must hard-fail here, distinct from the "nothing staged" case
            # below -- otherwise "scanned nothing" and "scanned everything and
            # it's clean" print the identical "0 issues found" success message.
            print("❌ Neither scan root ('verenigingen', 'scripts') was found.")
            return 2
    elif args.baseline:
        files_to_check = get_changed_files()
    else:
        # Default: check staged files
        files_to_check = get_staged_files()
        if not files_to_check:
            print("ℹ️  No staged Python files. Use --all for full scan.")
            return 0

    print(f"🔍 Checking {len(files_to_check)} Python file(s) for permission bypass issues...\n")

    # Find all permission bypass usages
    all_findings: List[PermissionBypassFinding] = []
    for file_path in files_to_check:
        if os.path.exists(file_path):
            findings = find_permission_bypasses(file_path)
            all_findings.extend(findings)

    # Format and print results
    print(format_findings(all_findings, verbose=args.verbose))

    # Determine exit code
    high_risk_issues = [f for f in all_findings if f.risk_level == RiskLevel.HIGH and not f.has_justification]
    medium_risk_issues = [f for f in all_findings if f.risk_level == RiskLevel.MEDIUM and not f.has_justification]

    if high_risk_issues:
        return 1
    if args.strict and medium_risk_issues:
        return 1

    return 0


if __name__ == '__main__':
    sys.exit(main())
