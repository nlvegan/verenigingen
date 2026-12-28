#!/usr/bin/env python3
"""Tests for scripts/validation/api_security_audit.py (#1096, #4643).

ci.yml's api-security-audit used to match ``line.startswith('@frappe.whitelist')``,
which counted decorator-shaped text inside a string literal as an endpoint.
"""
import contextlib
import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

_MOD_PATH = Path(__file__).resolve().parents[1] / "api_security_audit.py"
_spec = importlib.util.spec_from_file_location("api_security_audit", _MOD_PATH)
audit = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = audit
_spec.loader.exec_module(audit)

_CI = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "ci.yml"

# optimize_payment_dashboard.py shape: the decorator text lives in a string used
# to rewrite another file.
_REWRITER_SOURCE = textwrap.dedent(
    '''
    content = content.replace(
        "@frappe.whitelist()\\ndef get_dashboard_data(",
        """@cache_with_ttl(ttl=300)
    @handle_api_errors
    @frappe.whitelist()
    def get_dashboard_data("""
    )
    '''
)


class TestStringLiteralIsNotAnEndpoint(unittest.TestCase):
    def test_ast_audit_finds_no_endpoint_in_the_rewriter_shape(self):
        self.assertEqual(audit.find_api_endpoints(_REWRITER_SOURCE), [])

    def test_docstring_and_comment_mentions_are_not_endpoints(self):
        source = textwrap.dedent(
            '''
            def helper():
                """Usage:

                @frappe.whitelist()
                def example(): ...
                """
                # @frappe.whitelist()
            '''
        )
        self.assertEqual(audit.find_api_endpoints(source), [])


class TestRealEndpointsAreStillFound(unittest.TestCase):
    def _names(self, source):
        return [e[0] for e in audit.find_api_endpoints(textwrap.dedent(source))]

    def test_plain_decorator(self):
        self.assertEqual(self._names("@frappe.whitelist()\ndef a():\n    pass\n"), ["a"])

    def test_allow_guest_decorator(self):
        self.assertEqual(self._names("@frappe.whitelist(allow_guest=True)\ndef g():\n    pass\n"), ["g"])

    def test_bare_attribute_decorator(self):
        self.assertEqual(self._names("@frappe.whitelist\ndef b():\n    pass\n"), ["b"])

    def test_async_function(self):
        self.assertEqual(self._names("@frappe.whitelist()\nasync def c():\n    pass\n"), ["c"])

    def test_stacked_under_another_decorator_is_found_and_unprotected(self):
        found = audit.find_api_endpoints("@some_wrapper\n@frappe.whitelist()\ndef s():\n    pass\n")
        self.assertEqual([(e[0], e[2]) for e in found], [("s", False)])

    def test_security_decorator_stacked_either_side_marks_protected(self):
        above = "@critical_api()\n@frappe.whitelist()\ndef p():\n    pass\n"
        below = "@frappe.whitelist()\n@critical_api()\ndef q():\n    pass\n"
        self.assertEqual([e[2] for e in audit.find_api_endpoints(above)], [True])
        self.assertEqual([e[2] for e in audit.find_api_endpoints(below)], [True])

    def test_security_text_in_a_string_does_not_protect(self):
        source = '@frappe.whitelist()\ndef r():\n    return "@critical_api"\n'
        self.assertEqual([e[2] for e in audit.find_api_endpoints(source)], [False])

    def test_document_method_is_an_endpoint_named_by_its_class(self):
        source = "class D:\n    @frappe.whitelist()\n    def m(self):\n        pass\n"
        self.assertEqual([(e[0], e[2]) for e in audit.find_api_endpoints(source)], [("D.m", False)])

    def test_a_whitelist_that_is_not_frappes_is_not_an_endpoint(self):
        # Review nit: "any X.whitelist" and "whitelist anywhere" mutants survived.
        source = "@other.whitelist()\ndef o():\n    pass\n\n@cache_whitelist()\ndef w():\n    pass\n"
        self.assertEqual(self._names(source), [])


class TestUnreadableHighRiskFileFailsClosed(unittest.TestCase):
    """Review nit: the fail-closed claim had no test, and a NUL byte raised ValueError."""

    def _audit_tree(self, filename, payload):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / filename).write_bytes(payload)
            with mock.patch.object(audit, "SCAN_ROOTS", [root]):
                return [Path(p).name for p in audit.find_unprotected()[1]]

    def test_unparseable_high_risk_file_is_reported(self):
        self.assertEqual(self._audit_tree("payment_x.py", b"def (:\n"), ["payment_x.py"])

    def test_nul_byte_high_risk_file_is_reported_not_a_crash(self):
        self.assertEqual(self._audit_tree("payment_y.py", b"x = 1\x00\n"), ["payment_y.py"])

    def test_control_parseable_protected_file_is_not_reported(self):
        src = b"@critical_api()\n@frappe.whitelist()\ndef p():\n    pass\n"
        self.assertEqual(self._audit_tree("payment_z.py", src), [])


class TestScanScopeIsPathComponentsNotSubstrings(unittest.TestCase):
    """#3334: the walk skipped every __init__.py and any path containing 'test'."""

    _UNPROTECTED = "@frappe.whitelist()\ndef exposed():\n    pass\n"

    def _scan_scope_tree_3334(self, relpaths):
        with tempfile.TemporaryDirectory() as root:
            for rel in relpaths:
                f = Path(root) / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(self._UNPROTECTED)
            with mock.patch.object(audit, "SCAN_ROOTS", [root]):
                scanned = sorted(os.path.relpath(p, root) for p in audit.iter_audit_scan_files())
                flagged = sorted(os.path.relpath(k.split("::")[0], root) for k in audit.find_unprotected()[0])
        return scanned, flagged

    def test_package_init_is_scanned_and_flagged(self):
        rel = os.path.join("payment_pkg", "__init__.py")
        scanned, flagged = self._scan_scope_tree_3334([rel])
        self.assertEqual(scanned, [rel])
        self.assertEqual(flagged, [rel])

    def test_dir_named_testing_is_scanned_and_flagged(self):
        rel = os.path.join("testing", "payment_tools.py")
        scanned, flagged = self._scan_scope_tree_3334([rel])
        self.assertEqual(scanned, [rel])
        self.assertEqual(flagged, [rel])

    def test_other_test_substring_dirs_are_scanned(self):
        rels = [os.path.join(d, "x.py") for d in ("latest", "contest", "attestation")]
        scanned, _flagged = self._scan_scope_tree_3334(rels)
        self.assertEqual(scanned, sorted(rels))

    def test_dirs_named_tests_and_test_are_scanned(self):
        # #4643: they ship in the installed app, so /api/method resolves their dotted paths.
        rels = [
            os.path.join("pkg", "Tests", "nested", "c.py"),
            os.path.join("pkg", "test", "b.py"),
            os.path.join("tests", "a.py"),
        ]
        scanned, flagged = self._scan_scope_tree_3334(rels)
        self.assertEqual(scanned, rels)
        self.assertEqual(flagged, rels)

    def test_control_node_modules_and_pycache_are_skipped(self):
        kept = os.path.join("pkg", "d.py")
        skipped = [os.path.join("node_modules", "a.py"), os.path.join("pkg", "__pycache__", "b.py")]
        scanned, _flagged = self._scan_scope_tree_3334([*skipped, kept])
        self.assertEqual(scanned, [kept])


_FRAMEWORK_IMPORT = "from verenigingen.utils.security.api_security_framework import critical_api\n"
_WRITER = "def planted(name):\n    frappe.get_doc('Member', name).save()\n"


class TestPlantedEndpointsFailTheAudit(unittest.TestCase):
    """#4643: run_audit() end to end over a small tree; the exit code is what CI sees."""

    def _run_planted(self, rel, source, baseline="", others=None):
        with tempfile.TemporaryDirectory() as root:
            for name, text in {**(others or {}), rel: source}.items():
                path = Path(root) / "verenigingen" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            baseline_file = Path(root) / "baseline.txt"
            baseline_file.write_text(baseline)
            cwd = os.getcwd()
            os.chdir(root)
            try:
                with mock.patch.object(audit, "BASELINE", str(baseline_file)):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = audit.run_audit()
            finally:
                os.chdir(cwd)
        return code, out.getvalue()

    def _assert_planted_fails(self, rel, source, key="planted"):
        code, out = self._run_planted(rel, source)
        self.assertEqual(code, 1, out)
        self.assertIn(f"verenigingen/{rel}::{key} ", out)

    def test_bare_writer_fails_wherever_the_file_is(self):
        source = "import frappe\n\n@frappe.whitelist(methods=['POST'])\n" + _WRITER
        for rel in ("payment_g1.py", "member_actions_g1.py", "www/page_g1.py", "tests/helper_g1.py"):
            with self.subTest(rel=rel):
                self._assert_planted_fails(rel, source)

    def test_whitelist_is_found_under_any_name(self):
        for label, source in {
            "imported alias": "import frappe\nfrom frappe import whitelist as wl\n\n@wl()\n",
            "imported name": "import frappe\nfrom frappe import whitelist\n\n@whitelist()\n",
            "module alias": "import frappe as fr\n\n@fr.whitelist()\n",
            "star import": "from frappe import *\n\n@whitelist()\n",
            "assigned": "import frappe\nexpose = frappe.whitelist(methods=['POST'])\n\n@expose\n",
            "re-exported frappe": "from verenigingen.compat import frappe\n\n@frappe.whitelist()\n",
            "one of two bindings": (
                "import frappe\ntry:\n    from frappe import whitelist as wl\n"
                "except ImportError:\n    wl = None\n\n@wl()\n"
            ),
        }.items():
            with self.subTest(label):
                self._assert_planted_fails("member_actions_g1.py", source + _WRITER)

    def test_document_method_fails(self):
        source = "import frappe\n\nclass Doc:\n    @frappe.whitelist()\n    def planted(self):\n        self.save()\n"
        self._assert_planted_fails("member_actions_g1.py", source, key="Doc.planted")

    def test_lookalike_decorators_are_not_protection(self):
        local = "def {0}(f):\n    return f\n\n@frappe.whitelist()\n@{0}\n"
        for label, source in {
            "require_role_noop": local.format("require_role_noop"),
            "standard_api_fake": local.format("standard_api_fake"),
            "local standard_api": local.format("standard_api"),
            "from another module": "from verenigingen.other import critical_api\n\n@frappe.whitelist()\n@critical_api()\n",
            "attribute of an object": "@frappe.whitelist()\n@tools.critical_api()\n",
            "name only in an argument": "@frappe.whitelist()\n@log_as('@critical_api')\n",
            "rebound after the import": _FRAMEWORK_IMPORT + local.format("critical_api"),
            "star import may define it": "from verenigingen.other import *\n\n@frappe.whitelist()\n@critical_api()\n",
            "rebound by a loop": _FRAMEWORK_IMPORT + (
                "for critical_api in tools:\n    pass\n\n@frappe.whitelist()\n@critical_api()\n"
            ),
            "rebound by unpacking": _FRAMEWORK_IMPORT + (
                "critical_api, other = tools\n\n@frappe.whitelist()\n@critical_api()\n"
            ),
            "rebound by match-as": _FRAMEWORK_IMPORT + (
                "match tools:\n    case [critical_api]:\n        pass\n\n@frappe.whitelist()\n@critical_api()\n"
            ),
            "rebound by match-star": _FRAMEWORK_IMPORT + (
                "match tools:\n    case [*critical_api]:\n        pass\n\n@frappe.whitelist()\n@critical_api()\n"
            ),
            "rebound by match-rest": _FRAMEWORK_IMPORT + (
                "match tools:\n    case {**critical_api}:\n        pass\n\n@frappe.whitelist()\n@critical_api()\n"
            ),
            "rebound through global": _FRAMEWORK_IMPORT + (
                "def swap():\n    global critical_api\n    critical_api = tools\n\n"
                "@frappe.whitelist()\n@critical_api()\n"
            ),
            "fallback that checks nothing": (
                "try:\n    " + _FRAMEWORK_IMPORT + "except ImportError:\n    critical_api = lambda: (lambda f: f)\n\n"
                "@frappe.whitelist()\n@critical_api()\n"
            ),
            "rebound by except-as": _FRAMEWORK_IMPORT + (
                "try:\n    pass\nexcept Exception as critical_api:\n    pass\n\n"
                "@frappe.whitelist()\n@critical_api()\n"
            ),
            "marker that checks nothing": (
                "from verenigingen.utils.security.audit_logging import _development_only\n\n"
                "@frappe.whitelist()\n@_development_only\n"
            ),
        }.items():
            with self.subTest(label):
                self._assert_planted_fails("member_actions_g1.py", "import frappe\n" + source + _WRITER)

    def test_control_real_security_decorators_pass(self):
        for label, source in {
            "imported": _FRAMEWORK_IMPORT + "\n@frappe.whitelist()\n@critical_api()\n",
            "bare": _FRAMEWORK_IMPORT + "\n@frappe.whitelist()\n@critical_api\n",
            "import alias": (
                "from verenigingen.utils.security.api_security_framework import critical_api as guard\n\n"
                "@guard()\n@frappe.whitelist()\n"
            ),
            "module alias": (
                "from verenigingen.utils.security import api_security_framework as sec\n\n"
                "@frappe.whitelist()\n@sec.critical_api()\n"
            ),
            "full path": (
                "import verenigingen.utils.security.api_security_framework\n\n@frappe.whitelist()\n"
                "@verenigingen.utils.security.api_security_framework.critical_api()\n"
            ),
            "assigned": _FRAMEWORK_IMPORT + "guard = critical_api()\n\n@frappe.whitelist()\n@guard\n",
            "relative import": (
                "from .utils.security.api_security_framework import critical_api\n\n"
                "@frappe.whitelist()\n@critical_api()\n"
            ),
        }.items():
            with self.subTest(label):
                code, out = self._run_planted("payment_g1.py", "import frappe\n" + source + _WRITER)
                self.assertEqual(code, 0, out)

    def test_relative_import_inside_a_package_init_resolves(self):
        # In an __init__ file "." is the package itself, not its parent.
        source = (
            "import frappe\nfrom .api_security_framework import critical_api\n\n"
            "@frappe.whitelist()\n@critical_api()\n" + _WRITER
        )
        code, out = self._run_planted("utils/security/__init__.py", source)
        self.assertEqual(code, 0, out)

    def test_unreadable_file_fails_the_audit(self):
        code, out = self._run_planted("member_actions_g1.py", "def (:\n")
        self.assertEqual(code, 1, out)
        self.assertIn("UNREADABLE: verenigingen/member_actions_g1.py", out)

    def test_decorator_that_does_not_resolve_fails(self):
        for label, source in {
            "dict": "from verenigingen.other import TOOLS\n\n@TOOLS['expose']()\n",
            "conditional": "from verenigingen.other import a, b\n\n@(a if b else b['w'])\n",
            "loop variable": "for expose in TOOLS:\n    pass\n\n@expose()\n",
        }.items():
            with self.subTest(label):
                self._assert_planted_fails("member_actions_g1.py", source + _WRITER)

    def test_whitelist_used_other_than_as_a_decorator_fails(self):
        for label, source in {
            "call": "frappe.whitelist()(planted)\n",
            "conditional": "expose = frappe.whitelist if planted else None\n",
            "getattr": "expose = getattr(frappe, 'whitelist')\n",
            "tuple": "expose, other = frappe.whitelist, 1\n",
            "walrus": "print(expose := frappe.whitelist)\n",
            "class attribute": "class Tools:\n    expose = frappe.whitelist\n",
            "partial": "expose = functools.partial(frappe.whitelist, methods=['POST'])\n",
            "dict": "TOOLS = {'expose': frappe.whitelist}\n",
            "local wrapper": "def expose(fn):\n    return frappe.whitelist()(fn)\n",
            "imported alias": "from frappe import whitelist as wl\nTOOLS = [wl]\n",
            # frappe registers the class, and a call to it runs __init__.
            "class decorator": "@frappe.whitelist(allow_guest=True)\nclass Tool:\n    pass\n",
            "iterable of a class-level comprehension": (
                "class Tools:\n    from frappe import whitelist as wl\n    ALL = [f for f in [wl()(planted)]]\n"
            ),
        }.items():
            with self.subTest(label):
                source = "import frappe\n" + _WRITER + source
                self._assert_planted_fails("member_actions_g1.py", source, key="<indirect whitelist>")
                if label != "local wrapper":  # inside a function, which a test may do
                    self._assert_planted_fails("tests/test_g1.py", source, key="<indirect whitelist>")

    def test_control_plain_decorators_and_other_whitelists_pass(self):
        source = (
            "import frappe\nimport functools\nfrom verenigingen.other import retry\n\n"
            "@retry(times=2)\n@functools.lru_cache\n" + _WRITER
            + "\nallowed = settings.whitelist\nknown = frappe.whitelisted\n"
        )
        code, out = self._run_planted("member_actions_g1.py", source)
        self.assertEqual(code, 0, out)

    def test_ordinary_decorators_are_not_findings(self):
        body = "def planted(value):\n    pass\n"
        for label, source in {
            "property setter beside a parameter": (
                "class Doc:\n    def __init__(self, status):\n        self._status = status\n\n"
                "    @property\n    def status(self):\n        return self._status\n\n"
                "    @status.setter\n    def status(self, value):\n        self._status = value\n"
            ),
            "parameter of another function": (
                "from frappe.rate_limiter import rate_limit\n\ndef other(rate_limit):\n    return rate_limit\n\n"
                "@rate_limit(limit=5, seconds=60)\n" + body
            ),
            "local variable of another function": (
                "from verenigingen.other import retry\n\ndef other(items):\n    for retry in items:\n        pass\n\n"
                "@retry\n" + body
            ),
            "comprehension variable": (
                "from verenigingen.other import retry\nNAMES = [retry for retry in range(3)]\n\n@retry\n" + body
            ),
            "singledispatch register": (
                "import functools\n\n@functools.singledispatch\ndef f(value):\n    pass\n\n"
                "def apply(f):\n    return f()\n\n@f.register(int)\n" + body
            ),
            "optional import": (
                "try:\n    from verenigingen.other import dec\nexcept ImportError:\n    dec = None\n\n@dec\n" + body
            ),
            "optional import, no-op fallback": (
                "try:\n    from verenigingen.other import dec\nexcept ImportError:\n    dec = lambda f: f\n\n@dec\n" + body
            ),
            # tests/security_property_tests.py has this one, at class level.
            "conditional": "from hypothesis import given\n\n@given(1) if given else lambda f: f\n" + body,
            "method of self": (
                "class Registry:\n    def setup(self):\n        @self.register('x')\n"
                "        def planted(value):\n            pass\n"
            ),
        }.items():
            with self.subTest(label):
                code, out = self._run_planted("member_actions_g1.py", source)
                self.assertEqual(code, 0, out)

    def test_a_name_that_may_be_whitelist_is_found_in_any_scope(self):
        """The other side of the test above: resolving by scope must not lose a binding."""
        planted = "def planted():\n    pass\n"
        for label, (source, key) in {
            # Dropping "unknown" as soon as one binding resolves would pass this one.
            "loop over an import": (
                "from verenigingen.other import TOOLS, expose\nfor expose in TOOLS:\n    pass\n\n@expose()\n" + planted,
                "planted",
            ),
            "global statement": (
                "from verenigingen.other import TOOLS, expose\n\ndef swap():\n    global expose\n"
                "    expose = TOOLS['w']\n\nswap()\n\n@expose()\n" + planted,
                "planted",
            ),
            "nonlocal statement": (
                "from verenigingen.other import TOOLS, expose\n\ndef outer():\n    expose = None\n    def swap():\n"
                "        nonlocal expose\n        expose = TOOLS['w']\n    swap()\n    @expose()\n"
                "    def planted():\n        pass\n",
                "outer.planted",
            ),
            "enclosing parameter": (
                "def outer(expose):\n    @expose()\n    def planted():\n        pass\n",
                "outer.planted",
            ),
            "class body reads the module's name first": (
                "from frappe import whitelist\n\nclass Doc:\n    @whitelist()\n    def whitelist(self):\n        pass\n",
                "Doc.whitelist",
            ),
            "attribute of an unknown object": (
                "for module in MODULES:\n    @module.whitelist()\n    def planted():\n        pass\n",
                "planted",
            ),
            "branch of a conditional": (
                "import frappe\n\n@(None or (print if print else frappe.whitelist))()\n" + planted,
                "planted",
            ),
            "getattr with a constant": (
                "for module in MODULES:\n    @getattr(module, 'whitelist')()\n    def planted():\n        pass\n",
                "planted",
            ),
            "getattr with a computed name": (
                "import frappe\n\n@getattr(frappe, NAME)()\n" + planted,
                "planted",
            ),
            "member of a local class": (
                "class T:\n    from frappe import whitelist\n\n@T.whitelist()\n" + planted,
                "planted",
            ),
            "member of a local class that also defines one": (
                "class T:\n    def whitelist(f):\n        return f\n    from frappe import whitelist\n\n"
                "@T.whitelist()\n" + planted,
                "planted",
            ),
            "frappe as a member of a local class": (
                "class T:\n    import frappe as f\n\n@T.f.whitelist()\n" + planted,
                "planted",
            ),
            "result of a local function": (
                "import frappe\n\ndef get():\n    return frappe\n\n@get().whitelist()\n" + planted,
                "planted",
            ),
            "names defined through each other": ("a = b\nb = a\n\n@a()\n" + planted, "planted"),
            "more names than the audit follows": (
                "".join(f"from verenigingen.other import a{i} as expose\n" for i in range(audit._MAX_NAMES + 1))
                + "\n@expose()\n" + planted,
                "planted",
            ),
            "global read past an enclosing function": (
                "for expose in TOOLS:\n    pass\n\ndef outer():\n    expose = None\n    def inner():\n"
                "        global expose\n        @expose()\n        def planted():\n            pass\n",
                "outer.inner.planted",
            ),
            "walrus in a comprehension": (
                "ALL = [expose := tool for tool in TOOLS]\n\n@expose()\n" + planted,
                "planted",
            ),
            "star import after another binding": (
                "def whitelist():\n    pass\n\nfrom frappe import *\n\n@whitelist()\n" + planted,
                "planted",
            ),
        }.items():
            with self.subTest(label):
                self._assert_planted_fails("member_actions_g1.py", source, key=key)

    def test_a_security_name_rebound_as_a_parameter_protects_only_outside_that_function(self):
        source = "import frappe\n" + _FRAMEWORK_IMPORT + (
            "def make(critical_api):\n    @frappe.whitelist()\n    @critical_api()\n"
            "    def inner():\n        pass\n    return inner\n\n@frappe.whitelist()\n@critical_api()\n"
        ) + _WRITER
        self._assert_planted_fails("member_actions_g1.py", source, key="make.inner")
        self.assertNotIn("::planted ", self._run_planted("member_actions_g1.py", source)[1])

    def test_the_message_names_line_decorator_and_remedy_of_each_kind(self):
        source = (
            "import frappe\nfrom verenigingen.other import TOOLS\n\n"
            "@frappe.whitelist(methods=['POST'])\ndef bare():\n    pass\n\n"
            "@TOOLS['w'](1)\ndef odd():\n    pass\n\nexpose = frappe.whitelist\n"
        )
        _code, out = self._run_planted("member_actions_g1.py", source)
        path = "verenigingen/member_actions_g1.py"
        for key, line, text, remedy in (
            ("bare", 4, "@frappe.whitelist(methods=['POST'])", "@critical_api"),
            ("odd", 8, "@TOOLS['w'](1)", "whitelist-audit-ok: not-whitelist"),
            ("<indirect whitelist>", 12, "frappe.whitelist", "directly as a decorator"),
        ):
            with self.subTest(key):
                # A section is its findings followed by what to do; blank lines separate them.
                (section,) = [part for part in out.split("\n\n") if f"::{key} " in part]
                self.assertIn(f"{path}:{line}: {text}\n", section)
                self.assertIn(remedy, section)
                self.assertEqual("@critical_api" in section, key == "bare")

    def test_marker_exempts_only_a_decorator_that_cannot_be_resolved(self):
        marker = "  # whitelist-audit-ok: not-whitelist\n"
        imports = "import frappe\nfrom verenigingen.other import TOOLS\n\n"
        code, out = self._run_planted("member_actions_g1.py", imports + "@TOOLS['w']()" + marker + _WRITER)
        self.assertEqual(code, 0, out)
        multiline = "@TOOLS['w'](\n    1,\n)" + marker
        code, out = self._run_planted("member_actions_g1.py", imports + multiline + _WRITER)
        self.assertEqual(code, 0, out)
        for label, source in {
            "endpoint": "@frappe.whitelist()" + marker,
            "endpoint below an exempt decorator": "@TOOLS['w']()" + marker + "@frappe.whitelist()\n",
            "object that may be frappe": "for m in TOOLS:\n    pass\n\n@m.whitelist()" + marker,
            "one of two decorators": "@TOOLS['w']()" + marker + "@TOOLS['x']()\n",
            "no reason": "@TOOLS['w']()  # whitelist-audit-ok\n",
            "unknown reason": "@TOOLS['w']()  # whitelist-audit-ok: trust-me\n",
            "marker in a string": "@TOOLS['# whitelist-audit-ok: not-whitelist']()\n",
            "marker on another line": "# whitelist-audit-ok: not-whitelist\n@TOOLS['w']()\n",
        }.items():
            with self.subTest(label):
                self._assert_planted_fails("member_actions_g1.py", imports + source + _WRITER)
        source = imports + _WRITER + "\nexpose = frappe.whitelist" + marker
        self._assert_planted_fails("member_actions_g1.py", source, key="<indirect whitelist>")

    def test_module_level_shapes_in_a_test_module_fail(self):
        # verenigingen.tests.* is importable, so frappe.get_attr dispatches to it (#4643).
        source = "import frappe\nfrom verenigingen.other import TOOLS\n\n@TOOLS['w'](allow_guest=True)\n" + _WRITER
        self._assert_planted_fails("tests/test_g1.py", source)
        for label, source in {
            "rebinding": "planted = frappe.whitelist()(planted)\n",
            "class body": "class Case:\n    planted = frappe.whitelist()(planted)\n",
            "comprehension": "ALL = [frappe.whitelist()(f) for f in (planted,)]\n",
            "default argument": "def run(f=frappe.whitelist()(planted)):\n    pass\n",
        }.items():
            with self.subTest(label):
                source = "import frappe\n\n" + _WRITER + source
                self._assert_planted_fails("tests/test_g1.py", source, key="<indirect whitelist>")

    def test_control_function_local_shapes_in_a_test_module_pass(self):
        source = (
            "import frappe\nfrom verenigingen.other import TOOLS\n\nclass Case:\n    def test_x(self):\n"
            "        f = frappe.whitelist()(print)\n        @TOOLS['w']()\n        def probe():\n            pass\n"
            "        class Local:\n            g = frappe.whitelist()\n"
        )
        code, out = self._run_planted("tests/test_g1.py", source)
        self.assertEqual(code, 0, out)
        self.assertEqual(self._run_planted("member_actions_g1.py", source)[0], 1)

    def test_a_whitelist_of_the_apps_own_is_not_frappes(self):
        config = {"ip_config.py": "whitelist = ['127.0.0.1']\n"}
        net = {"net.py": "class Config:\n    whitelist = ()\n\nip_config = Config()\n\ndef whitelist(ip):\n    pass\n"}
        for label, (source, others) in {
            "module attribute": ("from verenigingen import ip_config\nALLOWED = ip_config.whitelist\n", config),
            "imported object": ("from verenigingen.net import ip_config\nALLOWED = ip_config.whitelist\n", net),
            "imported function": ("from verenigingen.net import whitelist\nwhitelist('::1')\n", net),
            "local function": ("def whitelist(ip):\n    pass\n\nwhitelist('::1')\n", {}),
            "local function as a decorator": ("def whitelist(f):\n    return f\n\n@whitelist\n" + _WRITER, {}),
            "function of a class as a decorator": (
                "class T:\n    def whitelist(f):\n        return f\n\n    @whitelist\n    def m(self):\n        pass\n\n"
                "@T.whitelist\n" + _WRITER,
                {},
            ),
            "member of an imported class, not a decorator": (
                "from verenigingen.net import Config\nALLOWED = Config.whitelist\n", net
            ),
            "submodule": (
                "from verenigingen.pkg import whitelist\nprint(whitelist)\n",
                {"pkg/__init__.py": "", "pkg/whitelist.py": "ALLOWED = ()\n"},
            ),
            "local list": ("whitelist = ['::1']\nprint(whitelist)\n", {}),
            "imported value": (
                "from verenigingen.conf import whitelist\nprint(whitelist)\n", {"conf.py": "whitelist = CONF['x']\n"}
            ),
            "getattr on a document": ("def f(doc):\n    return getattr(doc, 'whitelist', None)\n", {}),
        }.items():
            with self.subTest(label):
                code, out = self._run_planted("member_actions_g1.py", source, others=others)
                self.assertEqual(code, 0, out)

    def test_a_whitelist_an_app_module_takes_from_frappe_is_frappes(self):
        for label, compat in {
            "re-exported": "from frappe import whitelist\n",
            "star": "from frappe import *\n",
            "through a second module": "from verenigingen.second import whitelist\n",
            "one of two bindings": "whitelist = None\nfrom frappe import whitelist\n",
            "value the audit cannot follow": "whitelist = TOOLS['w']\n",
            "unreadable": "def (:\n",
        }.items():
            others = {"compat.py": compat, "second.py": "from frappe import whitelist\n"}
            with self.subTest(label):
                source = "from verenigingen.compat import whitelist\n\n@whitelist()\n" + _WRITER
                code, out = self._run_planted("member_actions_g1.py", source, others=others)
                self.assertEqual(code, 1, out)
                self.assertIn("member_actions_g1.py::planted ", out)

    def test_a_whitelist_inside_an_imported_class_or_package_is_found(self):
        others = {
            "holder.py": "import frappe\n\nclass T:\n    from frappe import whitelist\n",
            "pkg/__init__.py": "",
        }
        for label, source in {
            "class member": "from verenigingen.holder import T\n\n@T.whitelist()\n",
            "submodule that is not there": "from verenigingen.pkg.gone import whitelist\n\n@whitelist()\n",
        }.items():
            with self.subTest(label):
                code, out = self._run_planted("member_actions_g1.py", source + _WRITER, others=others)
                self.assertEqual(code, 1, out)
                self.assertIn("member_actions_g1.py::planted ", out)

    def test_resolving_a_long_chain_of_rebindings_is_not_exponential(self):
        for label, link in {
            "names": "a{1} = a{0}\na{1} = a{0}\n",
            "attributes": "a{1} = a{0}.x\na{1} = a{0}.y\n",
        }.items():
            with self.subTest(label):
                chain = "a0 = tools\n" + "".join(link.format(i, i + 1) for i in range(40))
                program = (
                    f"import sys; sys.path.insert(0, {str(_MOD_PATH.parent)!r}); import api_security_audit as a; "
                    f"a.find_api_endpoints({chain + '@a40' + chr(10) + _WRITER!r})"
                )
                # Linear work takes well under a second; the unmemoised walk needs 2**40 steps.
                subprocess.run([sys.executable, "-c", program], timeout=20, check=True)

    def test_only_a_function_local_probe_of_a_test_is_exempt(self):
        source = "import frappe\n\ndef outer():\n    @frappe.whitelist()\n    def planted():\n        pass\n"
        self.assertEqual(self._run_planted("tests/test_g1.py", source)[0], 0)
        self._assert_planted_fails("member_actions_g1.py", source, key="outer.planted")

    def test_baseline_covers_exactly_its_own_key_and_count(self):
        source = "import frappe\n\n@frappe.whitelist()\n" + _WRITER
        key = "verenigingen/member_actions_g1.py::planted"
        self.assertEqual(self._run_planted("member_actions_g1.py", source, f"# c\n\n{key}::1\n")[0], 0)
        other = "verenigingen/member_actions_g1.py::other::1\n"
        self.assertEqual(self._run_planted("member_actions_g1.py", source, other)[0], 1)
        twice = source + "\n@frappe.whitelist()\n" + _WRITER
        self.assertEqual(self._run_planted("member_actions_g1.py", twice, f"{key}::1\n")[0], 1)

    def test_stale_baseline_entry_passes_and_is_reported(self):
        # The sync step of the CI job owns the shrink; here it must not block an unrelated PR.
        code, out = self._run_planted("member_actions_g1.py", "x = 1\n", "verenigingen/gone.py::f::1\n")
        self.assertEqual(code, 0, out)
        self.assertIn("1 baseline entries no longer match", out)

    def test_update_baseline_round_trips_and_refuses_an_unreadable_tree(self):
        with tempfile.TemporaryDirectory() as root:
            tree = Path(root) / "app"
            tree.mkdir()
            (tree / "a.py").write_text("@frappe.whitelist()\n" + _WRITER)
            baseline_file = Path(root) / "baseline.txt"
            with mock.patch.multiple(audit, BASELINE=str(baseline_file), SCAN_ROOTS=[str(tree)]):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(audit.run_update_baseline(), 0)
                    written = baseline_file.read_text()
                    self.assertEqual(audit.load_audit_baseline(), audit.find_unprotected()[0])
                    (tree / "b.py").write_text("def (:\n")
                    self.assertEqual(audit.run_update_baseline(), 1)
        self.assertIn("UNREVIEWED, NOT APPROVED", written)
        self.assertIn("::planted::1\n", written)


class TestWholeTreeAndWorkflow(unittest.TestCase):
    def test_every_security_decorator_exists_where_the_audit_says(self):
        # A renamed or moved decorator must not leave a trusted name behind.
        root = Path(__file__).resolve().parents[3]
        for dotted in audit.SECURITY_DECORATORS:
            module, _dot, name = dotted.rpartition(".")
            source = (root / (module.replace(".", "/") + ".py")).read_text()
            self.assertRegex(source, rf"(?m)^def {name}\(", dotted)

    def test_baseline_holds_no_high_risk_path(self):
        # Those files had zero tolerance before the baseline existed (#4643); they keep it.
        self.assertEqual([k for k in audit.load_audit_baseline() if audit._is_high_risk(k)], [])

    def test_known_false_positive_file_is_not_an_endpoint_source(self):
        # The file that motivated #1096: decorator text at the start of a line, in a string.
        path = Path(__file__).resolve().parents[2] / "optimization" / "optimize_payment_dashboard.py"
        source = path.read_text()
        self.assertRegex(source, r"(?m)^@frappe\.whitelist")
        self.assertEqual(audit.find_api_endpoints(source), [])


class TestCiJobSteps(unittest.TestCase):
    """Runs the job's own step scripts, taken from ci.yml, on a small repository."""

    _AUDIT, _SYNC, _GROWTH = (
        "Run API Security Audit",
        "Baseline is in sync with the tree",
        "Baseline did not grow",
    )
    _ENDPOINT = "import frappe\n\n@frappe.whitelist()\ndef {0}():\n    pass\n"

    def setUp(self):
        job = re.split(r"\n  [a-z-]+:\n", _CI.read_text().split("\n  api-security-audit:\n")[1])[0]
        self.job = job
        self.steps = {}
        for step in job.split("\n    - name: ")[1:]:
            name, _nl, body = step.partition("\n")
            script = re.search(r"(?m)^      run: \|\n((?:        .*\n|\n)*)", body + "\n")
            self.steps[name] = textwrap.dedent(script.group(1)) if script else ""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        validation = self.repo / "scripts" / "validation"
        validation.mkdir(parents=True)
        for path in [_MOD_PATH, *_MOD_PATH.parent.glob("baseline_*.py")]:
            shutil.copy(path, validation)
        (self.repo / "verenigingen").mkdir()
        self._write("old.py", self._ENDPOINT.format("old"))
        # A second one, so removing "old" is a shrink and not the gate's empty-census refusal.
        self._write("kept.py", self._ENDPOINT.format("kept"))
        self._shell("python3 scripts/validation/api_security_audit.py --update-baseline", check=True)
        self._audit_repo_git("init", "-q")
        self.base = self._audit_repo_commit()

    def _audit_repo_git(self, *args):
        ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        done = subprocess.run(["git", *ident, *args], cwd=self.repo, capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def _audit_repo_commit(self):
        self._audit_repo_git("add", "-A")
        self._audit_repo_git("commit", "-q", "--no-verify", "-m", "x")
        return self._audit_repo_git("rev-parse", "HEAD")

    def _write(self, name, source):
        (self.repo / "verenigingen" / name).write_text(source)

    def _shell(self, script, check=False):
        env = {**os.environ, "FAIL_ON_SHRINK": "", "BASE_SHA": "", "BASE_SHA_ARG": ""}
        if hasattr(self, "base"):
            env.update(BASE_SHA=self.base, BASE_SHA_ARG=f"--base-sha {self.base}")
        done = subprocess.run(
            ["bash", "-e", "-c", script], cwd=self.repo, env=env, capture_output=True, text=True, check=check
        )
        return done.returncode

    def _run_pr_job(self):
        """Exit codes of the three gate steps, each on the committed tree."""
        self._audit_repo_commit()
        codes = []
        for name in (self._AUDIT, self._SYNC, self._GROWTH):
            codes.append(self._shell(self.steps[name]))
            self._audit_repo_git("checkout", "-q", "--", ".")
        return codes

    def test_control_unrelated_change_passes_every_step(self):
        self._write("other.py", "x = 1\n")
        self.assertEqual(self._run_pr_job(), [0, 0, 0])

    def test_new_endpoint_fails_the_audit_step(self):
        self._write("new.py", self._ENDPOINT.format("new"))
        self.assertEqual(self._run_pr_job()[0], 1)

    def test_new_endpoint_recorded_in_the_baseline_fails_the_growth_step(self):
        self._write("new.py", self._ENDPOINT.format("new"))
        self._shell("python3 scripts/validation/api_security_audit.py --update-baseline", check=True)
        self.assertEqual(self._run_pr_job(), [0, 0, 1])

    def test_removed_endpoint_left_in_the_baseline_fails_the_sync_step(self):
        self._write("old.py", "x = 1\n")
        self.assertEqual(self._run_pr_job(), [0, 1, 0])

    def test_report_step_writes_the_uploaded_file(self):
        self.assertEqual(self._shell(self.steps["Generate Security Report"]), 0)
        self.assertTrue((self.repo / "api-security-report.json").exists())

    def test_job_settings_the_steps_depend_on(self):
        # Not executable here: order, full history for the base sha, and no swallowed failure.
        order = [name for name in self.steps if name in (self._AUDIT, self._SYNC, self._GROWTH)]
        self.assertEqual(order, [self._AUDIT, self._SYNC, self._GROWTH])
        self.assertIn("fetch-depth: 0", self.job)
        self.assertIn("format('--base-sha {0}', github.event.pull_request.base.sha)", self.job)
        self.assertNotIn("continue-on-error", self.job)


if __name__ == "__main__":
    unittest.main()
