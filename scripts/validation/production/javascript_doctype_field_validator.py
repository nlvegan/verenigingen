#!/usr/bin/env python3
"""
JavaScript Field Validator
=====================================

Context-aware JavaScript field validation that eliminates false positives by using
intelligent pattern analysis instead of simple regex matching.

Key Features:
- Context-aware validation distinguishes DocType field references from API response access
- Proper handling of callback function parameters
- Recognition of legitimate object property access patterns
- Zero false positives on valid JavaScript code

This replaces the existing regex-based approach with a much more sophisticated
analyzer that understands JavaScript code structure and context.

What `--ratchet` (pre-push and CI) judges is narrower: only fields named through `frm`, against
the forms the file registers (#4661). `frappe.model.set_value(cdt, cdn, ..)` and `fields: [..]`
name no DocType, so the guess at one (#1950) is left to the advisory scan of a path.

`// js-field-ok: <reason>` tells the ratchet that a field does exist at runtime. It covers every
`frm` reference that starts on its own line or, when nothing but the comment is on that line, on
the next line. It has no effect on the advisory guesses.
"""

import ast
import os
import re
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Set, Optional, Tuple, Any
from dataclasses import dataclass
from enum import Enum

# Import comprehensive DocType loader
sys.path.insert(0, str(Path(__file__).parent.parent))
from doctype_loader import DocTypeLoader, get_unified_doctype_loader, DocTypeMetadata, FieldMetadata


APP_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_BASELINE = Path(__file__).resolve().parents[1] / "javascript_form_field_baseline.txt"

_FORM_ON = re.compile(r"""frappe\.ui\.form\.on\(\s*(['"])([^'"]+)\1""")
_FRM = r"(?<![\w$])(?:cur_)?frm(?:\?\.|\.)"
_DOC_FIELD = re.compile(_FRM + r"(?:doc|fields_dict)(?:(?:\?\.|\.)([A-Za-z_]\w*)|(?:\?\.)?\[\s*['\"](\w+)['\"]\s*\])")
_FIELD_METHOD = re.compile(
    _FRM + r"(set_value|get_field|refresh_field|set_df_property|toggle_display|toggle_reqd|toggle_enable|add_child)"
    r"\(\s*(\[[^\]]*\]|(['\"])\w+\3)"
)
# `frm.set_query(field, fn)`, or `frm.set_query(column, table, fn)` for a grid column.
_SET_QUERY = re.compile(_FRM + r"set_query\(\s*(['\"])(\w+)\1\s*,\s*(?:(['\"])(\w+)\3)?")
# Frappe's Form has no add_field (frm.page.add_field, which exists, does not match).
_FRM_ADD_FIELD = re.compile(_FRM + r"add_field\s*\(")
# What it covers is in the module docstring; the reason is required.
_OK_MARKER = re.compile(r"//[ \t]*js-field-ok[ \t]*:[ \t]*\S")
_REGEX_LITERAL = re.compile(r"/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/")
# What can stand before a "/" that opens a regex rather than divides.
_BEFORE_REGEX = re.compile(r"(?:^|[(=,:\[!&|?;{}>+]|\b(?:return|typeof|case))\s*$")


def _read_code(source: str) -> Tuple[str, List[bool]]:
    """(source with comments blanked, per character: is it code?).

    Offsets and line numbers hold. String, regex and template text is kept (a field name is a
    string) but marked as not code; `${...}` inside a template is code again.
    """
    out, is_code = list(source), [True] * len(source)
    stack = []  # "`" inside a template, or the open-brace depth inside one of its ${...}
    i, n = 0, len(source)

    def text(start, end):
        is_code[start:end] = [False] * (end - start)
        return end

    while i < n:
        ch, pair = source[i], source[i:i + 2]
        if stack and stack[-1] == "`":
            if ch == "`":
                stack.pop()
                i += 1
            elif pair == "${":
                stack.append(0)
                i += 2
            else:
                i = text(i, min(i + (2 if ch == "\\" else 1), n))
        elif pair in ("//", "/*"):
            end = source.find("\n" if pair == "//" else "*/", i + 2)
            end = n if end == -1 else end + (0 if pair == "//" else 2)
            out[i:end] = [c if c == "\n" else " " for c in source[i:end]]
            i = end
        elif ch in "'\"":
            end = i + 1
            while end < n and source[end] not in (ch, "\n"):
                end += 2 if source[end] == "\\" else 1
            i = text(i + 1, min(end, n)) + 1
        elif ch == "/" and _BEFORE_REGEX.search("".join(out[max(0, i - 200):i])) and _REGEX_LITERAL.match(source, i):
            i = text(i, _REGEX_LITERAL.match(source, i).end())
        else:
            if ch == "`":
                stack.append("`")
            elif stack and ch == "{":
                stack[-1] += 1
            elif stack and ch == "}":
                if stack[-1] == 0:
                    stack.pop()
                else:
                    stack[-1] -= 1
            i += 1
    return "".join(out), is_code


def _call_end(code: str, is_code: List[bool], start: int) -> int:
    """The offset after the `)` that closes the first call at or after `start`."""
    depth = 0
    for i in range(code.index("(", start), len(code)):
        if is_code[i] and code[i] in "()":
            depth += 1 if code[i] == "(" else -1
            if depth == 0:
                return i + 1
    return len(code)


def _custom_fields_created_in_python(app_root: Path) -> Dict[str, Set[str]]:
    """{doctype: fieldnames} of the Custom Fields this app's setup code and patches create.

    Literal definitions only: `{doctype: [{"fieldname": ..}]}`, `create_custom_field(doctype, {..})`
    and `{"dt": doctype, "fieldname": ..}`. A name built at runtime needs the js-field-ok marker.
    """
    found: Dict[str, Set[str]] = {}

    def literal(node):
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None

    def add(doctype, definition):
        if doctype and isinstance(definition, ast.Dict):
            for key, value in zip(definition.keys, definition.values):
                if literal(key) == "fieldname" and literal(value):
                    found.setdefault(doctype, set()).add(value.value)

    for path in (app_root / "verenigingen").rglob("*.py"):
        if "tests" in path.parts or path.name.startswith("test_"):
            continue
        source = path.read_text(encoding="utf-8")
        if "custom_field" not in source and "Custom Field" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if literal(key) == "dt":
                        add(literal(value), node)
                    elif isinstance(value, ast.List):
                        for item in value.elts:
                            add(literal(key), item)
            elif isinstance(node, ast.Call) and len(node.args) > 1:
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if name == "create_custom_field":
                    add(literal(node.args[0]), node.args[1])
    return found


class JavaScriptContext(Enum):
    """JavaScript context types for field reference validation"""
    DOCTYPE_FIELD_REFERENCE = "doctype_field"      # frm.set_value("field", value)
    API_RESPONSE_ACCESS = "api_response"            # response.message.field
    CALLBACK_PARAMETER = "callback_param"          # .then(r => r.field)
    DYNAMIC_OBJECT_ACCESS = "dynamic_object"       # obj.property
    ARRAY_ITERATION = "array_iteration"            # items.forEach(d => d.field)
    UNKNOWN = "unknown"


@dataclass
class FieldReference:
    """Represents a field reference found in JavaScript code"""
    field_name: str
    line_number: int
    context: JavaScriptContext
    expression: str
    doctype: Optional[str] = None
    confidence: float = 0.0


@dataclass
class ValidationIssue:
    """Represents a validation issue found in JavaScript code"""
    line_number: int
    field_name: str
    doctype: str
    description: str
    severity: str
    suggestion: str
    expression: str
    key: str = ""  # what the ratchet counts it under; the field name when empty


class AdvancedJavaScriptFieldValidator:
    """
    JavaScript field validator with context awareness
    
    Uses sophisticated pattern analysis to distinguish between legitimate
    JavaScript property access and actual DocType field references.
    """
    
    def __init__(self, app_root: Path = APP_ROOT):
        # Use comprehensive DocType loader (standardized)
        # Read DocTypes from the checkout this script lives in, the way #1905 taught the other
        # validators to. The old `parent x5` was the bench's apps/ dir, not the bench, so the
        # loader scanned apps/apps and loaded nothing and every reference passed (#1899).
        self.doctype_loader = get_unified_doctype_loader(str(app_root), verbose=False)
        self.doctypes = self._convert_doctypes_for_js_validation()
        for doctype, fields in _custom_fields_created_in_python(app_root).items():
            if doctype in self.doctypes:
                self.doctypes[doctype] = self.doctypes[doctype] | fields
        
        # Patterns for different types of field references
        self.doctype_field_patterns = [
            # `frm.*` is not here: _form_reference_issues checks it against the whole file (#4661).

            # frappe.model patterns (SHOULD be validated)
            r'frappe\.model\.get_value\([^,]+,\s*[^,]+,\s*[\'"]([^\'\"]+)[\'"]',
            r'frappe\.model\.set_value\([^,]+,\s*[^,]+,\s*[\'"]([^\'\"]+)[\'"]',
            
            # frappe.db patterns with fields array (SHOULD be validated)
            r'fields\s*:\s*\[[^\]]*[\'"]([^\'\"]+)[\'"][^\]]*\]'
        ]
        
        # Patterns that should NOT be validated (legitimate JavaScript)
        self.ignore_patterns = [
            # API response patterns
            r'response\.message\.([a-zA-Z_][a-zA-Z0-9_]*)',
            r'r\.message\.([a-zA-Z_][a-zA-Z0-9_]*)',
            r'result\.message\.([a-zA-Z_][a-zA-Z0-9_]*)',
            
            # Callback parameter patterns
            r'\.then\([^)]*\s*=>\s*[^.]*\.([a-zA-Z_][a-zA-Z0-9_]*)',
            r'\.forEach\([^)]*\s*=>\s*[^.]*\.([a-zA-Z_][a-zA-Z0-9_]*)',
            r'\.map\([^)]*\s*=>\s*[^.]*\.([a-zA-Z_][a-zA-Z0-9_]*)',
            r'\.filter\([^)]*\s*=>\s*[^.]*\.([a-zA-Z_][a-zA-Z0-9_]*)',
            
            # Array iteration patterns
            r'\.forEach\(function\([^)]+\)\s*\{[^}]*\.([a-zA-Z_][a-zA-Z0-9_]*)',
            r'for\s*\([^)]*of[^)]*\)\s*\{[^}]*\.([a-zA-Z_][a-zA-Z0-9_]*)',
            
            # jQuery/DOM patterns
            r'\$\([^)]+\)\.data\([\'"]([^\'\"]+)[\'"]\)',
            r'element\.([a-zA-Z_][a-zA-Z0-9_]*)',
            
            # Generic object access in known contexts
            r'data\.([a-zA-Z_][a-zA-Z0-9_]*)',
            r'item\.([a-zA-Z_][a-zA-Z0-9_]*)',
            r'obj\.([a-zA-Z_][a-zA-Z0-9_]*)',
            r'config\.([a-zA-Z_][a-zA-Z0-9_]*)',
            r'options\.([a-zA-Z_][a-zA-Z0-9_]*)'
        ]
    
    def _convert_doctypes_for_js_validation(self) -> Dict[str, Set[str]]:
        """Convert comprehensive DocType loader format for JavaScript validation"""
        doctypes = {}
        doctype_metas = self.doctype_loader.get_doctypes()
        
        for doctype_name, doctype_meta in doctype_metas.items():
            # Get all field names as a set for fast lookup
            field_names = self.doctype_loader.get_field_names(doctype_name)
            doctypes[doctype_name] = field_names
            
        return doctypes
    
    def validate_javascript_file(self, file_path: str, guess: bool = True) -> List[ValidationIssue]:
        """
        Validate JavaScript field references in a file
        
        Args:
            file_path: Path to JavaScript file
            guess: also check references that name no DocType, against one named nearby (advisory)
            
        Returns:
            List of validation issues (empty if no issues)
        """
        issues = []
        
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                content = f.read()
                lines = content.split('\n')
        except Exception as e:
            return [ValidationIssue(
                line_number=0,
                field_name="",
                doctype="",
                description=f"Could not read file: {e}",
                severity="error",
                suggestion="Check file permissions and encoding",
                expression=""
            )]
        
        # Analyze each line for field references
        for line_num, line in enumerate(lines if guess else [], 1):
            line_issues = self._analyze_line(line, line_num, content)
            issues.extend(line_issues)
        
        issues.extend(self._form_reference_issues(content))
        return sorted(issues, key=lambda issue: issue.line_number)

    def _form_doctypes(self, code: str, is_code: List[bool]) -> Tuple[Set[str], List[Tuple[int, int]]]:
        """The DocTypes `frm` can be in this file, and the (start, end) offsets where that holds.

        `frm` is always the parent form, also inside a child table's handlers, so a file that
        registers only child DocTypes is checked against the forms that hold those tables.

        Only this app's own DocTypes: CI checks the app out without frappe or ERPNext, and a
        field added to their forms can come from a Custom Field the loader does not read. A file
        that also registers another DocType is checked inside its own forms' `form.on(..)` calls
        only: in a shared helper or a child table's handlers, `frm` can be the other form.
        """
        metas = {
            name: meta for name, meta in self.doctype_loader.get_doctypes().items()
            if meta.app == self.doctype_loader.local_app_name
        }
        registrations = [m for m in _FORM_ON.finditer(code) if is_code[m.start()]]
        registered = {m.group(2) for m in registrations}
        forms = {d for d in registered if d in metas and not metas[d].istable}
        if not registered <= set(metas):
            return forms, [
                (m.start(), _call_end(code, is_code, m.start())) for m in registrations if m.group(2) in forms
            ]
        parents = {
            name for name, meta in metas.items() if {child for _field, child in meta.child_tables} & registered
        }
        return forms or parents, [(0, len(code))]

    def _form_reference_issues(self, content: str) -> List[ValidationIssue]:
        """Every field named through `frm` that none of the file's forms has (#4661)."""
        code, is_code = _read_code(content)
        forms, scopes = self._form_doctypes(code, is_code)
        if not forms:
            return []
        code_lines = code.split('\n')
        opted_out = set()
        for marker in _OK_MARKER.finditer(content):
            if code[marker.start()] == '/':
                continue  # text in a string or template, not a comment (those are blanked)
            line_number = content.count('\n', 0, marker.start()) + 1
            opted_out.add(line_number if code_lines[line_number - 1].strip() else line_number + 1)
        issues = []

        def report(match, name, doctypes, description, suggestion, key):
            line_number = code.count('\n', 0, match.start()) + 1
            if line_number in opted_out:
                return
            issues.append(ValidationIssue(
                line_number=line_number,
                field_name=name,
                doctype=' / '.join(sorted(doctypes)),
                description=description,
                severity="error",
                suggestion=suggestion,
                expression=match.group(0),
                key=key,
            ))

        def check(field, doctypes, match, key=""):
            # A leading underscore or `localname` is client-side state, not a field; `workflow_state`
            # is the Custom Field that saving a Workflow adds to its DocType.
            if field.startswith('_') or field in ('localname', 'workflow_state') or any(field in self.doctypes[d] for d in doctypes):
                return
            where = ' / '.join(sorted(doctypes))
            report(match, field, doctypes, f"Field '{field}' not found in {where} doctype",
                   f"Check {where} doctype fields or use correct field name", key or field)

        def matches(pattern):
            return (
                m for m in pattern.finditer(code)
                if is_code[m.start()] and any(start <= m.start() < end for start, end in scopes)
            )

        for match in matches(_DOC_FIELD):
            if not code[match.end():].startswith('('):  # frm.doc.hasOwnProperty(..) is a method
                check(match.group(1) or match.group(2), forms, match)
        for match in matches(_FIELD_METHOD):
            for field in re.findall(r"""['"](\w+)['"]""", match.group(2)):
                check(field, forms, match)
        for match in matches(_SET_QUERY):
            field, table = match.group(2), match.group(4)
            check(table or field, forms, match)
            children = {
                child for d in forms for name, child in self.doctype_loader.get_doctype(d).child_tables if name == table
            } & set(self.doctypes)
            if children:
                check(field, children, match, key=f"{table}.{field}")
        for match in matches(_FRM_ADD_FIELD):
            report(match, "frm.add_field", forms, "Frappe's Form has no add_field: this call throws",
                   "Add the field to the DocType JSON, or render into an existing wrapper", "frm.add_field")
        return issues

    def _analyze_line(self, line: str, line_num: int, full_content: str) -> List[ValidationIssue]:
        """
        Analyze a single line for field reference issues
        
        Args:
            line: Line of JavaScript code
            line_num: Line number
            full_content: Full file content for context
            
        Returns:
            List of validation issues for this line
        """
        issues = []
        
        # First, check if this line should be ignored based on context
        if self._should_ignore_line(line, line_num, full_content):
            return issues
        
        # Find potential field references
        field_references = self._extract_field_references(line, line_num)
        
        # Validate each field reference
        for field_ref in field_references:
            if field_ref.context == JavaScriptContext.DOCTYPE_FIELD_REFERENCE:
                # This is a DocType field reference that should be validated
                doctype = self._determine_doctype_context(line, full_content, line_num)
                if doctype and doctype in self.doctypes:
                    if (field_ref.field_name not in self.doctypes[doctype] and 
                        not self._is_system_field(field_ref.field_name) and
                        not self._is_sql_expression(field_ref.field_name)):
                        issues.append(ValidationIssue(
                            line_number=line_num,
                            field_name=field_ref.field_name,
                            doctype=doctype,
                            description=f"Field '{field_ref.field_name}' not found in {doctype} doctype",
                            severity="error",
                            suggestion=f"Check {doctype} doctype fields or use correct field name",
                            expression=field_ref.expression
                        ))
        
        return issues
    
    def _should_ignore_line(self, line: str, line_num: int, full_content: str) -> bool:
        """
        Check if a line should be ignored based on context
        
        Args:
            line: Line of JavaScript code
            line_num: Line number
            full_content: Full file content
            
        Returns:
            True if line should be ignored, False otherwise
        """
        # First check if this line contains DocType field patterns that should be validated
        # Don't ignore lines with frm.set_value, frm.get_field, etc.
        doctype_field_indicators = [
            r'frm\.set_value\s*\(',
            r'frm\.get_field\s*\(',
            r'frm\.toggle_display\s*\(',
            r'frappe\.model\.get_value\s*\(',
            r'frappe\.model\.set_value\s*\(',
        ]
        
        for indicator in doctype_field_indicators:
            if re.search(indicator, line, re.IGNORECASE):
                return False  # Don't ignore - this should be validated
        
        # Check for patterns that should always be ignored
        for pattern in self.ignore_patterns:
            if re.search(pattern, line, re.IGNORECASE):
                return True
        
        # Check for callback/promise contexts (but only for non-DocType operations)
        if self._is_in_callback_context(line) and not self._contains_doctype_operations(line):
            return True
        
        # Check for API response contexts (but only for non-DocType operations)
        if self._is_api_response_context(line) and not self._contains_doctype_operations(line):
            return True
        
        # Check for array iteration contexts (but only for non-DocType operations)
        if self._is_array_iteration_context(line) and not self._contains_doctype_operations(line):
            return True
        
        return False
    
    def _extract_field_references(self, line: str, line_num: int) -> List[FieldReference]:
        """
        Extract field references from a line with context analysis
        
        Args:
            line: Line of JavaScript code
            line_num: Line number
            
        Returns:
            List of field references found
        """
        field_references = []
        
        # Check DocType field patterns
        for pattern in self.doctype_field_patterns:
            matches = re.finditer(pattern, line, re.IGNORECASE)
            for match in matches:
                field_name = match.group(1)
                
                # Determine context based on the pattern match
                context = self._determine_field_context(line, match, pattern)
                
                field_references.append(FieldReference(
                    field_name=field_name,
                    line_number=line_num,
                    context=context,
                    expression=match.group(0),
                    confidence=0.9 if context == JavaScriptContext.DOCTYPE_FIELD_REFERENCE else 0.1
                ))
        
        return field_references
    
    def _determine_field_context(self, line: str, match: re.Match, pattern: str) -> JavaScriptContext:
        """
        Determine the context of a field reference
        
        Args:
            line: Line containing the match
            match: Regex match object
            pattern: Pattern that matched
            
        Returns:
            JavaScriptContext enum value
        """
        # Analyze the pattern to determine context
        if 'frm\\.' in pattern or 'cur_frm\\.' in pattern:
            return JavaScriptContext.DOCTYPE_FIELD_REFERENCE
        
        if 'frappe\\.model\\.' in pattern:
            return JavaScriptContext.DOCTYPE_FIELD_REFERENCE
        
        if 'fields\\s*:\\s*\\[' in pattern:
            return JavaScriptContext.DOCTYPE_FIELD_REFERENCE
        
        # Check the actual matched text for DocType operations
        matched_text = match.group(0)
        if any(indicator in matched_text for indicator in ['frm.', 'cur_frm.', 'frappe.model.']):
            return JavaScriptContext.DOCTYPE_FIELD_REFERENCE
        
        # Check surrounding context for API response patterns (only if not a DocType operation)
        if re.search(r'response\.|\.message\.|\.then\(|\.forEach\(', line):
            if not re.search(r'frm\.|cur_frm\.|frappe\.model\.', line):
                return JavaScriptContext.API_RESPONSE_ACCESS
        
        return JavaScriptContext.DOCTYPE_FIELD_REFERENCE  # Default to validating unless clearly API response
    
    def _is_in_callback_context(self, line: str) -> bool:
        """Check if line is in a callback/promise context"""
        callback_indicators = [
            r'\.then\s*\(',
            r'\.catch\s*\(',
            r'\.forEach\s*\(',
            r'\.map\s*\(',
            r'\.filter\s*\(',
            r'function\s*\([^)]*\)\s*\{',
            r'=>\s*[^.]*\.',
            r'callback\s*\(',
        ]
        
        return any(re.search(pattern, line, re.IGNORECASE) for pattern in callback_indicators)
    
    def _is_api_response_context(self, line: str) -> bool:
        """Check if line is accessing API response data"""
        api_response_indicators = [
            r'response\.message',
            r'result\.message',
            r'r\.message',
            r'data\.',
            r'\.message\.',
            r'response\.',
            r'ajax.*success',
            r'frappe\.call.*callback'
        ]
        
        return any(re.search(pattern, line, re.IGNORECASE) for pattern in api_response_indicators)
    
    def _is_array_iteration_context(self, line: str) -> bool:
        """Check if line is in array iteration context"""
        iteration_indicators = [
            r'\.forEach\s*\(',
            r'\.map\s*\(',
            r'\.filter\s*\(',
            r'for\s*\([^)]*of[^)]*\)',
            r'for\s*\([^)]*in[^)]*\)',
            r'\.reduce\s*\('
        ]
        
        return any(re.search(pattern, line, re.IGNORECASE) for pattern in iteration_indicators)
    
    def _contains_doctype_operations(self, line: str) -> bool:
        """Check if line contains DocType operations that should be validated"""
        doctype_operations = [
            r'frm\.',
            r'cur_frm\.',
            r'frappe\.model\.',
            r'frappe\.db\.get_value',
            r'frappe\.db\.set_value',
            r'fields\s*:\s*\['
        ]
        
        return any(re.search(pattern, line, re.IGNORECASE) for pattern in doctype_operations)
    
    def _determine_doctype_context(self, line: str, full_content: str, line_num: int) -> Optional[str]:
        """
        Determine the DocType context for a field reference
        
        Args:
            line: Current line
            full_content: Full file content
            line_num: Line number
            
        Returns:
            DocType name if determinable, None otherwise
        """
        # First check the current line for inline DocType references
        current_line = line
        
        # Pattern for frappe.model.get_value("DocType", ...)
        model_match = re.search(r'frappe\.model\.get_value\s*\(\s*[\'"]([^\'"]+)[\'"]', current_line)
        if model_match:
            return model_match.group(1)
        
        # Pattern for frappe.model.set_value("DocType", ...)
        model_set_match = re.search(r'frappe\.model\.set_value\s*\(\s*[\'"]([^\'"]+)[\'"]', current_line)
        if model_set_match:
            return model_set_match.group(1)
        
        # Pattern for frappe.db.get_list("DocType", ...)
        getlist_current_match = re.search(r'get_list\s*\(\s*[\'"]([^\'"]+)[\'"]', current_line)
        if getlist_current_match:
            return getlist_current_match.group(1)
        
        lines = full_content.split('\n')
        
        # Look backwards from current line for doctype reference
        search_range = max(0, line_num - 20)
        for i in range(line_num - 1, search_range, -1):
            if i < len(lines):
                search_line = lines[i]
                
                # Pattern 1: frappe.ui.form.on('DocType', ...)
                form_match = re.search(r'frappe\.ui\.form\.on\s*\(\s*[\'"]([^\'"]+)[\'"]', search_line)
                if form_match:
                    return form_match.group(1)
                
                # Pattern 2: doctype: 'DocType'
                doctype_match = re.search(r'doctype\s*:\s*[\'"]([^\'"]+)[\'"]', search_line)
                if doctype_match:
                    return doctype_match.group(1)
                
                # Pattern 3: frappe.db.get_list('DocType', ...)
                getlist_match = re.search(r'get_list\s*\(\s*[\'"]([^\'"]+)[\'"]', search_line)
                if getlist_match:
                    return getlist_match.group(1)
        
        return None
    
    def _is_system_field(self, field: str) -> bool:
        """Check if field is a system field that exists on all doctypes"""
        system_fields = {
            'name', 'creation', 'modified', 'modified_by', 'owner',
            'docstatus', 'idx', '__islocal', '__unsaved', 'parent',
            'parentfield', 'parenttype', 'doctype', 'title',
            'naming_series', '_user_tags', '_comments', '_assign',
            '_liked_by', 'reference_doctype', 'reference_name'
        }
        return field in system_fields
    
    def _is_sql_expression(self, field: str) -> bool:
        """Check if field is a SQL expression rather than a field name"""
        # Common SQL aggregate functions and expressions
        sql_patterns = [
            r'count\(',
            r'sum\(',
            r'avg\(',
            r'max\(',
            r'min\(',
            r'distinct\s+',
            r'\s+as\s+',
            r'case\s+when',
            r'ifnull\(',
            r'coalesce\(',
            r'group_concat\(',
            r'date\(',
            r'year\(',
            r'month\(',
        ]
        
        field_lower = field.lower().strip()
        for pattern in sql_patterns:
            if re.search(pattern, field_lower):
                return True
        
        # Check for "field as alias" patterns
        if ' as ' in field_lower:
            return True
            
        return False
    
    def validate_directory(self, directory_path: str, guess: bool = True) -> Dict[str, List[ValidationIssue]]:
        """
        Validate all JavaScript files in a directory
        
        Args:
            directory_path: Path to directory to validate
            guess: as for validate_javascript_file
            
        Returns:
            Dictionary mapping file paths to validation issues
        """
        results = {}
        
        for root, dirs, files in os.walk(directory_path):
            for file in files:
                if file.endswith('.js'):
                    file_path = os.path.join(root, file)
                    
                    # Skip node_modules and other irrelevant directories
                    if 'node_modules' in file_path or '__pycache__' in file_path:
                        continue
                    
                    issues = self.validate_javascript_file(file_path, guess)
                    if issues:
                        relative_path = os.path.relpath(file_path, directory_path)
                        results[relative_path] = issues
        
        return results
    
    def generate_report(self, validation_results: Dict[str, List[ValidationIssue]]) -> str:
        """
        Generate a formatted validation report
        
        Args:
            validation_results: Results from validation
            
        Returns:
            Formatted report string
        """
        report = []
        report.append("🔍 JavaScript Field Validation Report")
        report.append("=" * 55)
        
        total_files = len(validation_results)
        total_issues = sum(len(issues) for issues in validation_results.values())
        
        report.append(f"Files with issues: {total_files}")
        report.append(f"Total issues found: {total_issues}")
        report.append("")
        
        if total_issues == 0:
            report.append("✅ No JavaScript field reference issues found!")
            report.append("🎉 All JavaScript files pass validation!")
            return "\n".join(report)
        
        # Group issues by severity
        error_count = sum(len([i for i in issues if i.severity == 'error']) 
                         for issues in validation_results.values())
        warning_count = sum(len([i for i in issues if i.severity == 'warning']) 
                           for issues in validation_results.values())
        
        report.append(f"❌ Errors: {error_count}")
        report.append(f"⚠️  Warnings: {warning_count}")
        report.append("")
        
        # Show detailed issues
        for file_path, issues in validation_results.items():
            report.append(f"📄 {file_path}:")
            
            for issue in issues:
                severity_icon = "❌" if issue.severity == "error" else "⚠️"
                report.append(f"  {severity_icon} Line {issue.line_number}: {issue.description}")
                report.append(f"     Expression: {issue.expression}")
                report.append(f"     💡 {issue.suggestion}")
                report.append("")
        
        return "\n".join(report)


def load_baseline(path: Path) -> Counter:
    """`<js file>::<field>::<count>` lines -> {key: count}."""
    counts = Counter()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#"):
                key, _, count = line.strip().rpartition("::")
                counts[key] += int(count)
    return counts


def write_baseline(path: Path, counts: Counter) -> None:
    header = [
        "# Known form-script references to fields that do not exist (#4661): the ratchet baseline for",
        "# scripts/validation/production/javascript_doctype_field_validator.py. Format:",
        "#     <js file>::<field>::<count>        (a grid column is <table>.<column>)",
        "# The DocType is not in the key: a child script's forms change when a table is reused.",
        "# This file should only shrink: fix a reference, then regenerate with --update-baseline.",
    ]
    body = [f"{key}::{counts[key]}" for key in sorted(counts)]
    path.write_text("\n".join(header + body) + "\n", encoding="utf-8")


def _unreadable_doctype_jsons(app_root: Path) -> List[str]:
    """The loader skips these silently, which would leave their forms unchecked."""
    bad = []
    for path in (app_root / "verenigingen").rglob("doctype/*/*.json"):
        if path.stem == path.parent.name:
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                bad.append(f"{path.relative_to(app_root)}: {exc}")
    return bad


def ratchet(update: bool, app_root: Path = APP_ROOT) -> int:
    """Scan the whole app's `frm` references; 1 on a finding the baseline does not hold, 2 when the scan cannot be trusted."""
    refusals = [f"unreadable DocType JSON {bad}" for bad in _unreadable_doctype_jsons(app_root)]
    validator = AdvancedJavaScriptFieldValidator(app_root)
    if not any(meta.app == validator.doctype_loader.local_app_name
               for meta in validator.doctype_loader.get_doctypes().values()):
        refusals.append(f"no DocTypes of this app found under {app_root}")
    found = {}
    for rel, issues in validator.validate_directory(str(app_root / "verenigingen"), guess=False).items():
        for issue in issues:
            if not issue.field_name:
                refusals.append(f"{rel}: {issue.description}")
            found.setdefault(f"verenigingen/{rel}::{issue.key or issue.field_name}", []).append(issue)
    if refusals:
        print("\n".join(f"❌ {refusal}" for refusal in refusals))
        return 2
    counts = Counter({key: len(issues) for key, issues in found.items()})
    if update:
        write_baseline(DEFAULT_BASELINE, counts)
        print(f"baseline written: {sum(counts.values())} references, {len(counts)} keys")
        return 0
    known = load_baseline(DEFAULT_BASELINE)
    new = [key for key in sorted(counts) if counts[key] > known[key]]
    for key in new:
        lines = ", ".join(str(issue.line_number) for issue in found[key])
        print(f"❌ {key} (line {lines}): {counts[key]} found, {known[key]} in the baseline")
        print(f"   {found[key][0].description}")
    if new:
        print("frm.set_value, frm.add_child and a grid set_query throw on a missing field; frm.doc.X is undefined;")
        print("toggle_*, set_df_property, refresh_field and a plain set_query do nothing. Fix the name or remove the")
        print("reference; before correcting a name, check what the code will start doing once it runs.")
        print("If the field does exist at runtime, end its line with: // js-field-ok: <reason>")
        return 1
    print(f"No new references to missing fields ({sum(counts.values())} in the baseline).")
    return 0


def main():
    """Main validation function"""
    import sys
    
    if "--update-baseline" in sys.argv[1:] or "--ratchet" in sys.argv[1:]:
        return ratchet(update="--update-baseline" in sys.argv[1:])

    # Targets: directories are scanned whole, files (what pre-commit passes) one by one (#3117).
    # No arguments scans the default directory.
    targets = [a for a in sys.argv[1:] if not a.startswith("-")]
    if not targets:
        current_dir = Path(__file__).parent
        targets = [str(current_dir.parent.parent)]  # verenigingen app root
    
    print("🔍 JavaScript Field Validator")
    print("=" * 45)
    print(f"Validating: {', '.join(targets)}")
    print()
    
    # Create validator
    validator = AdvancedJavaScriptFieldValidator()
    
    print(f"Loaded {len(validator.doctypes)} DocTypes for validation")
    if not validator.doctypes:
        print("❌ no DocTypes loaded, so nothing can be checked")
        return 2
    print("🔍 Scanning JavaScript files with context analysis...")
    print()
    
    results = {}
    for target in targets:
        if os.path.isdir(target):
            results.update(validator.validate_directory(target))
        elif target.endswith('.js') and os.path.isfile(target) and 'node_modules' not in target:
            issues = validator.validate_javascript_file(target)
            if issues:
                results[target] = issues
    
    # Generate and print report
    report = validator.generate_report(results)
    print(report)
    
    # Return appropriate exit code
    total_errors = sum(len([i for i in issues if i.severity == 'error']) 
                      for issues in results.values())
    
    return 1 if total_errors > 0 else 0


if __name__ == "__main__":
    exit(main())