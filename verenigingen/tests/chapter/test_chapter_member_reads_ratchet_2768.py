"""#2768 ratchet: a read of ``Chapter Member`` must state BOTH halves of the membership rule.

Rule (maintainer rulings #1531/#1533/#1536): a row is a CURRENT membership when
``enabled = 1 AND status != 'Pending'`` (Active and Inactive count; an Inactive row is a suspended
member and counts until terminated). A read that filters on ``enabled`` only counts Pending
applicants; one that filters on ``status`` only counts the enabled=0 row ``remove_member(permanent=False)``
leaves behind; one that filters on neither counts both.

Deliberate exceptions live in ``ALLOWED`` with a reason: permission / board / finance GATES that
require an Active seat (``enabled = 1 AND status = 'Active'`` is recognised as such without an entry),
display listings that show the row's own status, role bookkeeping, and sites owned by an open PR.

SHAPE check only: it sees literal filter dicts, SQL string literals and query-builder attribute
use inside the enclosing function. A filter dict held in a variable, or a query assembled across
several strings, is invisible; the real-flow tests in test_chapter_member_reads_2768 cover behaviour.
"""

import ast
import os
import re
import unittest

APP_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
READ_METHODS = {"get_all", "get_list", "get_value", "get_values", "exists", "count", "get_doc_list"}


def _qualname_map(tree):
    """node -> dotted name of the enclosing function (module level -> '<module>')."""
    owner = {}

    def walk(node, name):
        for child in ast.iter_child_nodes(node):
            n = name
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                n = child.name if name == "<module>" else f"{name}.{child.name}"
            owner[child] = n
            walk(child, n)

    walk(tree, "<module>")
    return owner


def _read_kind(has_enabled, status_value):
    """status_value: None (no status filter) | 'Active' | other (e.g. '!= Pending')."""
    if has_enabled and status_value == "Active":
        return None  # a deliberate Active gate
    if has_enabled and status_value:
        return None  # enabled + a status condition: the rule (or a stricter one)
    if has_enabled:
        return "enabled-only"
    if status_value:
        return "status-only"
    return "no-filter"


def _sql_findings(text):
    out = []
    for m in re.finditer(r"`tabChapter Member`(?:\s+(?:AS\s+)?(?!ON\b|WHERE\b|JOIN\b|INNER\b|LEFT\b)(\w+))?", text):
        alias = m.group(1)
        pre = rf"\b{alias}\." if alias else r"\b"
        has_enabled = bool(re.search(pre + r"enabled\b", text))
        sm = re.search(pre + r"status\s*(=|!=|<>|IN\b|NOT\s+IN\b)\s*\(?\s*'?(\w*)", text, re.I)
        out.append(_read_kind(has_enabled, (sm.group(2) if sm.group(1) == "=" else "other") if sm else None))
    return [o for o in out if o]


def _dict_keys(node):
    if not isinstance(node, ast.Dict):
        return None
    keys = {}
    for k, v in zip(node.keys, node.values):
        if isinstance(k, ast.Constant) and isinstance(k.value, str):
            keys[k.value] = v
    return keys


def _api_findings(call):
    """frappe.get_all("Chapter Member", filters={...}) style reads."""
    if not (call.args and isinstance(call.args[0], ast.Constant) and call.args[0].value == "Chapter Member"):
        return []
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr in READ_METHODS):
        return []
    filters = call.args[1] if len(call.args) > 1 else None
    for kw in call.keywords:
        if kw.arg == "filters":
            filters = kw.value
    keys = _dict_keys(filters) if filters is not None else {}
    if keys is None:
        return []  # a filter held in a variable: invisible to a shape check
    status = None
    if "status" in keys:
        v = keys["status"]
        status = v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "other"
    return [x for x in [_read_kind("enabled" in keys, status)] if x]


def _qb_findings(func_node, source):
    """frappe.qb / DocType("Chapter Member") bound to a name; judge the enclosing function."""
    out = []
    for node in ast.walk(func_node):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and node.value.args
            and isinstance(node.value.args[0], ast.Constant)
            and node.value.args[0].value == "Chapter Member"
            and getattr(node.value.func, "attr", getattr(node.value.func, "id", "")) == "DocType"
            and isinstance(node.targets[0], ast.Name)
        ):
            var = node.targets[0].id
            text = ast.get_source_segment(source, func_node) or ""
            has_enabled = bool(re.search(rf"\b{var}\.enabled\b", text))
            sm = re.search(rf"\b{var}\.status\s*(==|!=)\s*['\"](\w+)", text)
            status = None
            if re.search(rf"\b{var}\.status\b", text):
                status = sm.group(2) if sm and sm.group(1) == "==" else "other"
            f = _read_kind(has_enabled, status)
            if f:
                out.append(f)
    return out


def _sql_texts(tree):
    """Every string literal, an f-string taken whole (its pieces are separate Constants in the AST)."""
    inside_fstring = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            inside_fstring.update(id(c) for c in ast.walk(node) if c is not node)
    for node in ast.walk(tree):
        if id(node) in inside_fstring:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node, node.value
        elif isinstance(node, ast.JoinedStr):
            text = "".join(p.value if isinstance(p, ast.Constant) else "{}" for p in node.values)
            yield node, text


def scan_source(source):
    """-> sorted list of (function qualname, kind)."""
    tree = ast.parse(source)
    owner = _qualname_map(tree)
    found = []
    for node, text in _sql_texts(tree):
        if "`tabChapter Member`" in text:
            found += [(owner.get(node, "<module>"), k) for k in _sql_findings(text)]
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            found += [(owner.get(node, "<module>"), k) for k in _api_findings(node)]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            q = owner.get(node, "<module>")
            q = node.name if q == "<module>" else q
            found += [(q, k) for k in _qb_findings(node, source)]
    return sorted(set(found))


def scan_tree():
    hits = {}
    for base, dirs, files in os.walk(APP_ROOT):
        dirs[:] = [d for d in dirs if d not in ("tests", "node_modules", "patches", "__pycache__", "public")]
        for fn in files:
            if not fn.endswith(".py") or fn.startswith("test_"):
                continue
            path = os.path.join(base, fn)
            if os.path.islink(path):  # templates/pages/me.py -> member_portal.py: one file, one finding
                continue
            with open(path, encoding="utf-8") as fh:
                src = fh.read()
            if "Chapter Member" not in src:
                continue
            rel = os.path.relpath(path, APP_ROOT)
            for q, k in scan_source(src):
                hits[(rel, q, k)] = True
    return sorted(hits)


def stale_allowlist_keys(hits, allowed):
    """Allowlist keys no scan hit matches any more."""
    seen = {(rel, function) for rel, function, _kind in hits}
    return sorted(key for key in allowed if key not in seen)


class TestChapterMemberReadsRatchet2768(unittest.TestCase):
    def test_scanner_flags_each_wrong_shape(self):
        """Control: the scanner finds a real enabled-only / status-only / no-filter read of each kind."""
        src = (
            "import frappe\n"
            "def a():\n"
            "    return frappe.get_all('Chapter Member', filters={'member': 1, 'enabled': 1})\n"
            "def b():\n"
            "    return frappe.get_all('Chapter Member', filters={'member': 1, 'status': 'Active'})\n"
            "def c():\n"
            "    return frappe.db.sql('SELECT cm.parent FROM `tabChapter Member` cm WHERE cm.member = %s')\n"
            "def d():\n"
            "    return frappe.db.sql('SELECT 1 FROM `tabChapter Member` cm WHERE cm.enabled = 1 AND m.status = \\'Active\\'')\n"
            "def ok1():\n"
            "    return frappe.get_all('Chapter Member', filters={'enabled': 1, 'status': ['!=', 'Pending']})\n"
            "def ok2():\n"
            "    return frappe.db.sql('SELECT 1 FROM `tabChapter Member` cm WHERE cm.enabled = 1 AND cm.status = \\'Active\\'')\n"
        )
        self.assertEqual(
            scan_source(src),
            [("a", "enabled-only"), ("b", "status-only"), ("c", "no-filter"), ("d", "enabled-only")],
        )

    def test_scanner_sees_query_builder_reads(self):
        src = (
            "import frappe\n"
            "def qb_bad():\n"
            "    CM = frappe.qb.DocType('Chapter Member')\n"
            "    return frappe.qb.from_(CM).where(CM.enabled == 1)\n"
            "def qb_ok():\n"
            "    CM = frappe.qb.DocType('Chapter Member')\n"
            "    return frappe.qb.from_(CM).where((CM.enabled == 1) & (CM.status != 'Pending'))\n"
        )
        self.assertEqual(scan_source(src), [("qb_bad", "enabled-only")])

    def test_every_chapter_member_read_states_the_membership_rule(self):
        unexpected = [h for h in scan_tree() if (h[0], h[1]) not in ALLOWED and (h[0], h[1]) not in PENDING_PR]
        self.assertEqual(
            unexpected,
            [],
            "Chapter Member read without 'enabled = 1 AND status != Pending' (or an Active gate). "
            "Fix the read, or add it to ALLOWED with a reason.",
        )


    def test_every_allowlist_entry_still_matches_a_read(self):
        """Control for the allowlist: an entry whose function no longer reads Chapter Member (fixed, moved,
        deleted) is dead weight that would silently exempt a future regression. PENDING_PR entries are exempt."""
        self.assertEqual(stale_allowlist_keys(scan_tree(), ALLOWED), [])

    def test_a_bogus_allowlist_key_is_reported_stale(self):
        bogus = {**ALLOWED, ("verenigingen/no_such_file.py", "no_such_function"): "bogus"}
        self.assertEqual(stale_allowlist_keys(scan_tree(), bogus), [("verenigingen/no_such_file.py", "no_such_function")])


ALLOWED = {}
# Entries that go stale when an open PR (or an unmerged batch) lands: exempt from the stale-entry check, and
# the whole dict is meant to empty out as they merge.
PENDING_PR = {}


def _register(registry, reason, rel, functions):
    for function in functions:
        key = (rel, function)
        assert key not in ALLOWED and key not in PENDING_PR, f"duplicate allowlist key {key}"
        registry[key] = reason


def _allow(reason, rel, *functions):
    _register(ALLOWED, reason, rel, functions)


def _allow_until_pr_merges_2768(reason, rel, *functions):
    _register(PENDING_PR, reason, rel, functions)

_allow_until_pr_merges_2768("open PR #3563", 'api/chapter_join.py', 'get_chapter_join_context')
_allow_until_pr_merges_2768("open PR #3676 #3680", 'api/member_management.py', 'get_members_without_chapter')
_allow_until_pr_merges_2768("open PR #3445 #3646 #3668", 'api/membership_application_review.py', '_activate_pending_chapter_memberships', '_create_pending_row_for_reviewer_chapter', '_finish_reviewer_chapter_row')
_allow_until_pr_merges_2768("fixed in batch 1 (branch da21-fix-2768-chapter-member-active-reads, not yet on develop)", 'email/email_group_sync.py', 'sync_email_groups_manually', 'sync_member_on_change')
_allow_until_pr_merges_2768("open PR #3317 #3583 #3707", 'permissions.py', 'can_terminate_member', 'can_view_financial_info', 'check_member_payment_access', 'get_chapter_member_permission_query', 'get_donation_permission_query', 'get_termination_permission_query')
_allow_until_pr_merges_2768("open PR #3317", 'services/approval/termination_approval_service.py', 'TerminationApprovalService._add_to_expulsion_report')
_allow_until_pr_merges_2768("open PR #3556", 'services/chapter/chapter_assignment_service.py', 'ChapterAssignmentService._cleanup_chapter_memberships', 'ChapterAssignmentService._is_enabled_in_chapter', 'ChapterAssignmentService.assign_with_cleanup')
_allow_until_pr_merges_2768("open PR #3668", 'services/member/approval/application_helpers.py', 'create_active_chapter_membership', 'create_pending_chapter_membership')
_allow_until_pr_merges_2768("open PR #3250 #3626", 'services/member/lifecycle/member_cleanup_service.py', 'MemberCleanupService.handle_member_deletion')
_allow_until_pr_merges_2768("open PR #3250 #3570", 'services/termination/termination_integration.py', 'disable_chapter_memberships_safe')
_allow_until_pr_merges_2768("open PR #3625", 'services/volunteer/expense_submission_service.py', 'VolunteerExpenseSubmissionService._validate_chapter_access')
_allow_until_pr_merges_2768("open PR #3563", 'templates/pages/chapter_join.py', 'get_context')
_allow_until_pr_merges_2768("fixed in batch 1 (branch da21-fix-2768-chapter-member-active-reads, not yet on develop)", 'templates/pages/member_portal.py', 'get_member_activity')
_allow_until_pr_merges_2768("open PR #3563", 'templates/pages/verenigingen/join_chapter.py', 'get_context')
_allow_until_pr_merges_2768("fixed in batch 1 (branch da21-fix-2768-chapter-member-active-reads, not yet on develop)", 'templates/pages/volunteer/skills.py', 'get_chapter_member_ids')
_allow_until_pr_merges_2768("open PR #3672", 'utils/member_performance_optimizer.py', 'MemberPerformanceOptimizer.bulk_load_members_optimized', 'MemberPerformanceOptimizer.get_member_dashboard_cached')
_allow_until_pr_merges_2768("open PR #3677", 'verenigingen/doctype/chapter/chapter.py', 'get_list_context', 'get_user_accessible_chapters_optimized')
_allow_until_pr_merges_2768("open PR #3512", 'verenigingen/doctype/chapter/managers/member_manager.py', 'MemberManager.get_member_statistics', 'MemberManager.request_to_join')
_allow_until_pr_merges_2768("open PR #3563 #3721", 'verenigingen/doctype/chapter_join_request/chapter_join_request.py', 'ChapterJoinRequest.validate_not_already_member')
_allow_until_pr_merges_2768("open PR #3672", 'verenigingen/doctype/expulsion_report_entry/expulsion_report_entry.py', 'ExpulsionReportEntry.set_chapter_from_member')
_allow_until_pr_merges_2768("fixed in batch 1 (branch da21-fix-2768-chapter-member-active-reads, not yet on develop)", 'verenigingen/doctype/membership_goal/membership_goal.py', 'MembershipGoal.calculate_chapter_expansion')
_allow_until_pr_merges_2768("open PR #3600", 'verenigingen/doctype/region/region.py', 'Region.get_region_statistics')
_allow_until_pr_merges_2768("open PR #3680", 'verenigingen/report/overdue_member_payments/overdue_member_payments.py', 'batch_get_member_chapters')
_allow_until_pr_merges_2768("open PR #3620", 'verenigingen_payments/page/sepa_mandate_diagnostics/sepa_mandate_diagnostics.py', '_mandate_diagnostics_member_scope_sql')
_allow("deliberately reads the member's Pending rows", 'api/chapter_dashboard_api.py', 'quick_approve_join_request')
_allow('index benchmark query, not a membership read', 'commands/performance_optimization.py', '_test_chapter_member_performance')
_allow('reads one row by its key, to ask whether it is enabled', 'events/subscribers/chapter_subscribers.py', '_member_row_is_enabled')
_allow('existence of one row by its key (job-time re-check)', 'events/subscribers/chapter_subscribers.py', '_membership_event_still_holds')
_allow('role bookkeeping: keeps the Chapter Member role while ANY enabled row exists', 'events/subscribers/chapter_subscribers.py', '_revoke_chapter_member_permissions')
_allow('the suspend/reinstate WRITER: must touch every row', 'events/subscribers/member_subscribers.py', '_update_chapter_membership_status')
_allow('admin notification text listing every chapter the member still has a row in', 'mijnrood_sync/services/event_application/related_records_orchestrator.py', 'MijnRoodRelatedRecordsOrchestrator._send_chapter_move_failed_alert')
_allow("listing that returns each row's own status/enabled", 'services/chapter/chapter_membership_manager.py', 'ChapterMembershipManager.get_member_chapter_status')
_allow("ruling 2026-12-03 (#2768): a chapter's board MAY see a Pending applicant of that chapter; enabled=1 keeps Pending, a disabled row does not count", 'services/chapter/chapter_permission_service.py', 'ChapterPermissionService._has_shared_chapter_access')
_allow('lists what is still open for somebody who left, so a Pending request belongs in it too', 'services/csv_import/open_member_records.py', 'left_in_chapter_or_employed')
_allow("listing that returns each row's own status", 'services/member/chapter/chapter_management_service.py', 'ChapterManagementService.get_member_chapters')
_allow("listing that returns each row's own status", 'services/member/chapter/chapter_management_service.py', 'ChapterManagementService.get_member_chapters_optimized')
_allow('counts every row by status in Python', 'templates/pages/chapter_dashboard.py', 'get_chapter_key_metrics')
_allow("ruling 2026-12-03 (#2768): INCLUDES Pending applicants along with current members; a disabled row is left out", 'templates/pages/chapter_dashboard.py', 'get_dues_payment_status')
_allow("board member list showing each row's status column", 'templates/pages/chapter_dashboard.py', 'get_member_overview')
_allow('deliberately reads the Pending rows', 'templates/pages/chapter_dashboard.py', 'get_pending_join_requests')
_allow("activity feed that shows each row's status", 'templates/pages/chapter_dashboard.py', 'get_recent_activity')
_allow('feeds the can_view_member_payments permission gate; changing it widens a finance gate', 'verenigingen/doctype/member/mixins/payment_mixin.py', 'PaymentMixin.get_member_chapters')
_allow('the reference rule: status != Pending, enabled=0 kept for goal growth history', 'verenigingen/doctype/membership_goal/membership_goal.py', 'MembershipGoal._chapter_member_names')
_allow("report listing that shows each row's enabled/status columns", 'verenigingen/report/chapter_members/chapter_members.py', 'execute')
_allow('states the rule through CHAPTER_ROW_SQL, a constant, invisible to the scan; it adds the last chapter of who left', 'verenigingen/page/membership_analytics/membership_analytics.py', 'build_filter_conditions', 'get_chapter_growth_over_time', 'get_chapter_segmentation')
_allow('Active gate; the conditions are appended as Python strings, invisible to the scan', 'verenigingen/report/members_without_active_memberships/members_without_active_memberships.py', 'get_data')
