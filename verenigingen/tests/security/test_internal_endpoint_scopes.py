"""Global maintenance operations, the Error Log read and the volunteer directory answer only who may use them.

1. Twelve global maintenance / bulk operations are for staff and administrators: System Manager, Verenigingen
   Administrator, or a user holding the Verenigingen Staff role PROFILE (``holds_global_operation_scope``).
   A chapter board seat (including a national board member or the Treasurer, whose profiles carry the Staff
   role), a volunteer and a member are refused; a board member who is ALSO on the staff profile passes.
2. The endpoint that returned recent Error Log text to volunteer-level callers is gone (it had no caller);
   Error Log stays readable only through the doctype permission.
3. ``get_volunteers_with_filters`` returns only the volunteers the Volunteer list would show the caller.

Every call is a real ``frappe.handler.execute_cmd`` dispatch with test mode off, so the tier decorator, the
whitelist and the body all run. Workers that write, send mail or commit are patched at the worker so the
test can assert they were (or were not) reached; the personas are built through the app's own provisioning
(role profiles, a staff Team, ``create_test_board_member``). Probe shortcut: ``Member.user`` is linked with a
direct write (the link an account-creation request would write).
"""

import re
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.services.member.account.user_role_profile_calculator import (
    _profile_config_cache,
    get_user_role_profiles,
    sync_user_role_profile,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

_NO_DEV_MODE_SCOPES = object()
PKG = "verenigingen"
STAFF_PROFILE = "Verenigingen Staff"


def _claim_matches_scopes(claim, or_filters):
    """The chapter part of the query the reminder asks for (or_filters), applied to a fixed claim row."""
    if not or_filters:
        return True
    for field, operator, value in or_filters:
        if operator == "in" and claim.get(field) in value:
            return True
        if operator == "is" and value == "not set" and not claim.get(field):
            return True
    return False


def _external_calls_off_scopes(stack):
    """The dashboard refresh asks the bookkeeping API for data: no request leaves the test."""
    # Mock justified: External Service - no outbound HTTP from the test
    stack.enter_context(patch("requests.get"))
    # Mock justified: External Service - no outbound HTTP from the test
    stack.enter_context(patch("requests.post"))


def _column_exists_scopes(stack):
    """The custom field column exists, so the operation makes no schema change (DDL cannot be rolled back)."""
    # Mock justified: Infrastructure - the lookup answers "exists", which is what a configured site answers
    stack.enter_context(patch("frappe.db.has_column", return_value=True))


def _settings_exist_scopes(stack):
    """Brand Settings already exist, so the operation creates nothing."""
    # Mock justified: Infrastructure - the lookup answers "configured", which is what a configured site answers
    stack.enter_context(patch("frappe.db.get_singles_dict", return_value={"already": "configured"}))


# (label, command, kwargs, [worker patchers: each takes the ExitStack and returns the worker mock])
# The patched worker is the first entry; it must be called for an allowed caller and never for a refused one.
OPERATIONS = [
    (
        "bulk_recalculate_role_profiles",
        f"{PKG}.services.member.account.user_role_profile_calculator.bulk_recalculate_role_profiles",
        {"dry_run": 1},
        [],
    ),
    (
        "refresh_all_expense_approvers",
        f"{PKG}.services.volunteer.native_expense_helpers.refresh_all_expense_approvers",
        {},
        [],
    ),
    (
        "sync_approvers",
        f"{PKG}.utils.department_hierarchy.sync_approvers",
        {},
        [],
    ),
    (
        "comprehensive_dues_health_maintenance",
        f"{PKG}.services.billing.dues_schedule_health_manager.comprehensive_dues_health_maintenance",
        {},
        [],
    ),
    (
        "update_all_goals",
        f"{PKG}.verenigingen.doctype.membership_goal.membership_goal.update_all_goals",
        {},
        [],
    ),
    (
        "add_eboekhouden_id_field",
        f"{PKG}.e_boekhouden.utils.eboekhouden_cost_center_fix.add_eboekhouden_id_field",
        {},
        [_column_exists_scopes],
    ),
    (
        "check_all_active_alerts",
        f"{PKG}.verenigingen.doctype.analytics_alert_rule.analytics_alert_rule.check_all_active_alerts",
        {},
        [],
    ),
    (
        "sync_brand_settings_to_owl_theme",
        f"{PKG}.verenigingen.doctype.brand_settings.brand_settings.sync_brand_settings_to_owl_theme",
        {},
        [],
    ),
    (
        "create_default_brand_settings",
        f"{PKG}.verenigingen.doctype.brand_settings.brand_settings.create_default_brand_settings",
        {},
        [_settings_exist_scopes],
    ),
    (
        "optimize_sepa_batch_processing",
        f"{PKG}.verenigingen_payments.utils.sepa_memory_optimizer.optimize_sepa_batch_processing",
        {},
        [],
    ),
    (
        "validate_all_role_profiles",
        f"{PKG}.services.member.account.base_role_profile_manager.validate_all_role_profiles",
        {},
        [],
    ),
    (
        "e_boekhouden_dashboard.refresh_dashboard_data",
        f"{PKG}.e_boekhouden.doctype.e_boekhouden_dashboard.e_boekhouden_dashboard.refresh_dashboard_data",
        {},
        [_external_calls_off_scopes],
    ),
]


class TestInternalEndpointScopes(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self.suffix_scopes = frappe.generate_hash(length=6)
        self.chapter_scopes = self.create_test_chapter()

    # ------------------------------------------------------------------ personas

    def _profiled_user_scopes(self, label, profile, extra_roles=()):
        email = f"{label}-scopes-{self.suffix_scopes}@example.org"
        # A non-empty role list is required: create_test_user turns an empty one into System Manager.
        user = self.create_test_user(email, roles=["Verenigingen Member", *extra_roles])
        user.append("role_profiles", {"role_profile": profile})
        user.save()
        return email

    def _person_scopes(self, label):
        email = f"{label}-scopes-{self.suffix_scopes}@example.org"
        user = self.create_test_user(email, roles=["Verenigingen Member"])
        member = self.create_test_member(first_name=label, last_name="Scopes", email=email, status="Active")
        member.db_set("user", user.name, update_modified=False)
        volunteer = self.create_test_volunteer(member=member.name)
        frappe.db.set_value("Volunteer", volunteer.name, "status", "Active")
        return frappe._dict(user=user.name, member=member.name, volunteer=volunteer.name)

    def _staffer_scopes(self, label="staffer"):
        """Staff the way the app registers them: a volunteer on a staff Team."""
        from verenigingen.setup import create_default_team_roles

        person = self._person_scopes(label)
        sync_user_role_profile(person.user)
        create_default_team_roles()
        team = frappe.get_doc(
            {
                "doctype": "Team",
                "team_name": f"Scopes Staff {self.suffix_scopes} {label}",
                "status": "Active",
                "team_type": "Project Team",
                "start_date": frappe.utils.today(),
                "default_role_profile": STAFF_PROFILE,
                "is_association_wide": 1,
            }
        )
        team.insert()
        self.track_doc("Team", team.name)
        team.append(
            "team_members",
            {"volunteer": person.volunteer, "team_role": "Team Member", "from_date": frappe.utils.today(), "status": "Active"},
        )
        team.save()
        sync_user_role_profile(person.user)
        self.assertEqual(get_user_role_profiles(person.user), [STAFF_PROFILE], "fixture: staff via the Team")
        return person

    def _board_scopes(self, level):
        return self.create_test_board_member(self.chapter_scopes.name, permissions_level=level).user

    def _national_seat_scopes(self, role_name, expected_profile):
        """A seat on the NATIONAL board chapter, profiled by the app's own sync (Settings name the chapter)."""
        national = self.create_test_chapter()
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", national.name)
        seat = self.create_test_board_member(national.name, permissions_level="Financial", role_name=role_name)
        sync_user_role_profile(seat.user)
        self.assertIn(expected_profile, get_user_role_profiles(seat.user), "fixture: the profile the seat gets")
        self.assertNotIn(STAFF_PROFILE, get_user_role_profiles(seat.user), "fixture: not a staff-team member")
        self.assertIn("Verenigingen Staff", frappe.get_roles(seat.user), "fixture: that profile carries the Staff role")
        return seat.user

    def _national_member_scopes(self):
        return self._national_seat_scopes(f"Scopes National Seat {self.suffix_scopes}", "Verenigingen National Board Member")

    def _treasurer_scopes(self):
        return self._national_seat_scopes("Treasurer", "Verenigingen Treasurer")

    def _staff_board_scopes(self):
        staffer = self._staffer_scopes("staffboard")
        role = f"Scopes Seat {self.suffix_scopes}"
        frappe.get_doc(
            {"doctype": "Chapter Role", "role_name": role, "permissions_level": "Basic", "is_active": 1}
        ).insert()
        self.track_doc("Chapter Role", role)
        chapter = frappe.get_doc("Chapter", self.chapter_scopes.name)
        chapter.append(
            "board_members",
            {"volunteer": staffer.volunteer, "chapter_role": role, "from_date": frappe.utils.today(), "is_active": 1},
        )
        chapter.save()
        sync_user_role_profile(staffer.user)
        self.assertIn(STAFF_PROFILE, get_user_role_profiles(staffer.user))
        return staffer.user

    def _all_personas_scopes(self):
        return frappe._dict(
            staff=self._staffer_scopes().user,
            sysman=self._profiled_user_scopes("sysman", "Verenigingen Administrator", ["System Manager"]),
            admin_seat=self._board_scopes("Admin"),
            basic_seat=self._board_scopes("Basic"),
            volunteer=self._profiled_user_scopes("vol", "Verenigingen Volunteer"),
            member=self._profiled_user_scopes("mem", "Verenigingen Member"),
        )

    # ------------------------------------------------------------------ dispatch

    def _dispatch_scopes(self, user, cmd, args):
        """Real dispatch. Returns (exception type, text, message_log delta, error log delta, http status)."""
        env = EnvironBuilder(path=f"/api/method/{cmd}", data=args, method="POST").get_environ()
        original, in_test = frappe.session.user, frappe.flags.in_test
        dev_mode = frappe.conf.get("developer_mode", _NO_DEV_MODE_SCOPES)
        frappe.conf["developer_mode"] = 0
        frappe.set_user(user)
        frappe.flags.in_test = False  # Mock justified: Infrastructure - lets the real dispatch run outside test mode
        frappe.local.request = Request(env)  # Mock justified: Infrastructure - request context for execute_cmd
        frappe.local.form_dict = frappe._dict(args)  # Mock justified: Infrastructure - request-local form data
        frappe.local.response = frappe._dict()  # Mock justified: Infrastructure - request-local response
        frappe.local.message_log = []  # Mock justified: Infrastructure - so the delta is this call's
        errors_before = frappe.db.count("Error Log")
        try:
            try:
                self._last_return_scopes = frappe.handler.execute_cmd(cmd)
                kind, text = "ok", ""
            except Exception as exc:
                kind, text = type(exc).__name__, str(exc)
            return (
                kind,
                text,
                [re.sub(r"'__frappe_exc_id': '[0-9a-f]+'", "", str(m)) for m in frappe.local.message_log],
                frappe.db.count("Error Log") - errors_before,
                frappe.local.response.get("http_status_code"),
            )
        finally:
            frappe.flags.in_test = in_test  # Mock justified: Infrastructure - restore test-mode flag
            frappe.set_user(original)
            if dev_mode is _NO_DEV_MODE_SCOPES:
                frappe.conf.pop("developer_mode", None)
            else:
                frappe.conf["developer_mode"] = dev_mode

    def _run_operation_scopes(self, user, operation):
        """Dispatch ``operation`` as ``user`` with its side effects patched; returns (result, worker mock)."""
        _label, cmd, args, patches = operation
        with ExitStack() as stack:
            # Mock justified: External Service - no real mail leaves the test
            stack.enter_context(patch("frappe.sendmail"))
            # Mock justified: Infrastructure - some operations commit; the test transaction is rolled back instead
            stack.enter_context(patch("frappe.db.commit"))
            mocks = [entry(stack) for entry in patches]
            result = self._dispatch_scopes(user, cmd, args)
        return result, (mocks[0] if mocks else None)

    def _assert_passed_gate_scopes(self, result, worker, label):
        self.assertNotEqual(result[0], "PermissionError", f"{label}: refused: {result}")
        if worker is None:
            self.assertEqual(result[0], "ok", f"{label}: {result}")
        else:
            self.assertTrue(worker.called, f"{label}: the operation did not run: {result}")

    def _assert_refused_scopes(self, result, worker, label):
        self.assertEqual(result[0], "PermissionError", f"{label}: expected a refusal, got {result}")
        if worker is not None:
            self.assertFalse(worker.called, f"{label}: the operation ran although it was refused")

    # ------------------------------------------------------------------ the twelve operations

    def test_every_operation_is_still_dispatchable(self):
        self.assertEqual(len(OPERATIONS), 12)
        for operation in OPERATIONS:
            with self.subTest(op=operation[0]):
                fn = frappe.get_attr(operation[1])
                self.assertIn(fn, frappe.whitelisted)

    def _check_operation_scopes(self, index):
        operation = OPERATIONS[index]
        label = operation[0]
        p = self._all_personas_scopes()
        staff_board = self._staff_board_scopes()
        for who in ("staff", "sysman"):
            with self.subTest(op=label, persona=who):
                result, worker = self._run_operation_scopes(p[who], operation)
                self._assert_passed_gate_scopes(result, worker, f"{label} ({who})")
        with self.subTest(op=label, persona="staff who also holds a board seat"):
            result, worker = self._run_operation_scopes(staff_board, operation)
            self._assert_passed_gate_scopes(result, worker, f"{label} (staff + seat)")
        with self.subTest(op=label, persona="Administrator"):
            result, worker = self._run_operation_scopes("Administrator", operation)
            self._assert_passed_gate_scopes(result, worker, f"{label} (Administrator)")
        first_refusal = None
        p.national_seat = self._national_member_scopes()
        p.treasurer = self._treasurer_scopes()
        for who in ("admin_seat", "basic_seat", "national_seat", "treasurer", "volunteer", "member"):
            with self.subTest(op=label, persona=who):
                result, worker = self._run_operation_scopes(p[who], operation)
                self._assert_refused_scopes(result, worker, f"{label} ({who})")
                self.assertEqual(result[3], 0, f"{label} ({who}): Error Log rows written by a refusal")
                if who in ("admin_seat", "basic_seat", "national_seat", "treasurer"):
                    first_refusal = first_refusal or result
                    self.assertEqual(first_refusal[1:], result[1:], f"{label}: seats are refused differently")

    def test_op_00_bulk_recalculate_role_profiles(self):
        self._check_operation_scopes(0)

    def test_op_01_refresh_all_expense_approvers(self):
        self._check_operation_scopes(1)

    def test_op_02_sync_approvers(self):
        self._check_operation_scopes(2)

    def test_op_03_comprehensive_dues_health_maintenance(self):
        self._check_operation_scopes(3)

    def test_op_04_update_all_goals(self):
        self._check_operation_scopes(4)

    def test_op_05_add_eboekhouden_id_field(self):
        self._check_operation_scopes(5)

    def test_op_06_check_all_active_alerts(self):
        self._check_operation_scopes(6)

    def test_op_07_sync_brand_settings_to_owl_theme(self):
        self._check_operation_scopes(7)

    def test_op_08_create_default_brand_settings(self):
        self._check_operation_scopes(8)

    def test_op_09_optimize_sepa_batch_processing(self):
        self._check_operation_scopes(9)

    def test_op_10_validate_all_role_profiles(self):
        self._check_operation_scopes(10)

    def test_op_11_e_boekhouden_dashboard_refresh_dashboard_data(self):
        self._check_operation_scopes(11)

    # ------------------------------------------------------------------ a caller of a gated operation

    def test_the_owl_theme_self_test_does_not_report_a_refused_sync_as_success(self):
        """``test_owl_theme_integration`` calls the gated sync inside a try block: a refusal must show up
        as a failure of the self-test, never as a successful sync."""
        cmd = f"{PKG}.verenigingen.doctype.brand_settings.brand_settings.test_owl_theme_integration"
        p = self._all_personas_scopes()
        with ExitStack() as stack:
            # Mock justified: Infrastructure - the self-test may commit; the test transaction is rolled back instead
            stack.enter_context(patch("frappe.db.commit"))
            self._last_return_scopes = None
            seat_result = self._dispatch_scopes(p.admin_seat, cmd, {})
            seat_report = self._last_return_scopes
            self._last_return_scopes = None
            staff_result = self._dispatch_scopes(p.staff, cmd, {})
            staff_report = self._last_return_scopes
        self.assertEqual(seat_result[0], "ok", seat_result)
        self.assertFalse(seat_report["overall_success"], seat_report)
        self.assertIn("not permitted", seat_report.get("error", ""), seat_report)
        self.assertNotIn("sync_functionality", seat_report)
        self.assertEqual(staff_result[0], "ok", staff_result)
        self.assertIn("sync_functionality", staff_report, "control: the sync ran for staff")
        self.assertNotIn("not permitted", str(staff_report.get("error", "")))

    # ------------------------------------------------------------------ the one shared predicate

    def test_the_predicate_answers_per_persona(self):
        from verenigingen.utils.security.staff_operation_gate import holds_global_operation_scope

        p = self._all_personas_scopes()
        # Probe shortcut: the Staff role is given directly (no profile), as a role assignment on the User form would
        bare_staff_role = f"barestaff-scopes-{self.suffix_scopes}@example.org"
        self.create_test_user(bare_staff_role, roles=["Verenigingen Member", "Verenigingen Staff"])
        self.assertIn("Verenigingen Staff", frappe.get_roles(bare_staff_role), "fixture: the bare Staff role")
        self.assertNotIn(STAFF_PROFILE, get_user_role_profiles(bare_staff_role), "fixture: no Staff profile")
        allowed = {"staff": p.staff, "sysman": p.sysman, "Administrator": "Administrator"}
        refused = {
            "admin_seat": p.admin_seat,
            "national_seat": self._national_member_scopes(),
            "treasurer": self._treasurer_scopes(),
            "bare Staff role without the profile": bare_staff_role,
            "volunteer": p.volunteer,
        }
        for label, user in allowed.items():
            with self.subTest(persona=label):
                self.assertTrue(holds_global_operation_scope(user))
        for label, user in refused.items():
            with self.subTest(persona=label):
                self.assertFalse(holds_global_operation_scope(user))

    def test_a_profile_held_only_in_the_role_profile_name_column_counts(self):
        """On v16 the profile can sit in the deprecated column with no User Role Profile row; the security
        tier reads both sources, so the gate must too. Controls: another profile in the column, and no
        profile at all, are refused. Probe shortcut: the column is written directly."""
        from verenigingen.utils.security.staff_operation_gate import holds_global_operation_scope

        def column_only(label, profile):
            email = f"{label}-scopes-{self.suffix_scopes}@example.org"
            self.create_test_user(email, roles=["Verenigingen Member"])
            frappe.db.delete("User Role Profile", {"parent": email, "parenttype": "User"})
            frappe.db.set_value("User", email, "role_profile_name", profile, update_modified=False)
            return email

        staff = column_only("colstaff", STAFF_PROFILE)
        self.assertEqual(get_user_role_profiles(staff), [], "fixture: no table row")
        self.assertTrue(holds_global_operation_scope(staff))
        self.assertFalse(holds_global_operation_scope(column_only("coltreas", "Verenigingen Treasurer")))
        self.assertFalse(holds_global_operation_scope(column_only("colnone", None)))

    def test_admitting_the_treasurer_is_one_set_for_the_operations_and_the_reminder(self):
        """The Treasurer is refused today; adding the profile to the one named set changes both places."""
        from verenigingen.utils.security import staff_operation_gate

        treasurer = self._treasurer_scopes()
        operation = OPERATIONS[1]  # refresh_all_expense_approvers
        result, worker = self._run_operation_scopes(treasurer, operation)
        self._assert_refused_scopes(result, worker, "treasurer before")
        a, b = self.create_test_chapter(), self.create_test_chapter()
        rows = self._reminder_claims_scopes(a.name, b.name)
        _result, mailed = self._run_reminder_scopes(treasurer, rows)
        self.assertEqual(mailed, {"none"}, "before: the Treasurer reminder covers chapter-less claims only")
        widened = staff_operation_gate.GLOBAL_OPERATION_PROFILES | {"Verenigingen Treasurer"}
        # Mock justified: Infrastructure - the one named set is widened for this check only
        with patch.object(staff_operation_gate, "GLOBAL_OPERATION_PROFILES", widened):
            result, worker = self._run_operation_scopes(treasurer, operation)
            self._assert_passed_gate_scopes(result, worker, "treasurer after")
            _result, mailed = self._run_reminder_scopes(treasurer, rows)
            self.assertEqual(mailed, {"a", "b", "none"})

    # ------------------------------------------------------------------ the overdue reminder (#1809 scope)

    def _reminder_claims_scopes(self, chapter_a, chapter_b):
        """One overdue claim per chapter plus one with no chapter, each with its own approver."""
        rows = {}
        for key, chapter in (("a", chapter_a), ("b", chapter_b), ("none", None)):
            rows[key] = frappe._dict(
                name=f"EXP-SCOPES-{key}", posting_date=frappe.utils.today(), total_claimed_amount=1,
                employee_name="x", custom_chapter=chapter,
                expense_approver=f"approver-{key}-{self.suffix_scopes}@example.org",
            )
        return rows

    def _run_reminder_scopes(self, user, rows):
        """Dispatch the reminder as ``user`` over fixed claim rows; the query's chapter filter is applied
        to the rows. Returns (result, set of approvers mailed)."""
        real_get_all = frappe.get_all
        mailed = []

        def get_all(dt, *a, **k):
            if dt != "Expense Claim":
                return real_get_all(dt, *a, **k)
            return [r for r in rows.values() if _claim_matches_scopes(r, k.get("or_filters"))]

        # Mock justified: Infrastructure - fixed claim rows; the chapter filter the function asks for is applied
        with patch("frappe.get_all", side_effect=get_all):
            # Mock justified: External Service - no real mail leaves the test; recipients are recorded
            with patch("frappe.sendmail", side_effect=lambda **kw: mailed.extend(kw["recipients"])):
                result = self._dispatch_scopes(
                    user, f"{PKG}.utils.expense_notifications.send_overdue_reminders", {"days_overdue": 7}
                )
        return result, {m.split("-")[1] for m in mailed}

    def test_reminder_runs_org_wide_for_staff_and_administrators(self):
        a, b = self.create_test_chapter(), self.create_test_chapter()
        rows = self._reminder_claims_scopes(a.name, b.name)
        p = self._all_personas_scopes()
        for who in (p.staff, p.sysman, "Administrator", self._staff_board_scopes()):
            with self.subTest(user=who):
                result, mailed = self._run_reminder_scopes(who, rows)
                self.assertEqual(result[0], "ok", result)
                self.assertEqual(mailed, {"a", "b", "none"})

    def test_reminder_for_a_board_seat_covers_only_its_own_chapter(self):
        a, b = self.create_test_chapter(), self.create_test_chapter()
        rows = self._reminder_claims_scopes(a.name, b.name)
        seat = self.create_test_board_member(a.name).user
        result, mailed = self._run_reminder_scopes(seat, rows)
        self.assertEqual(result[0], "ok", result)
        self.assertEqual(mailed, {"a"})

    def test_reminder_for_the_national_board_seat_also_covers_chapterless_claims(self):
        a, b = self.create_test_chapter(), self.create_test_chapter()
        national = self.create_test_chapter()
        rows = self._reminder_claims_scopes(a.name, b.name)
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", national.name)
        seat = self.create_test_board_member(national.name).user
        result, mailed = self._run_reminder_scopes(seat, rows)
        self.assertEqual(result[0], "ok", result)
        self.assertEqual(mailed, {"none"})

    def test_reminder_refuses_volunteer_and_member(self):
        a, b = self.create_test_chapter(), self.create_test_chapter()
        rows = self._reminder_claims_scopes(a.name, b.name)
        p = self._all_personas_scopes()
        for who in (p.volunteer, p.member):
            with self.subTest(user=who):
                result, mailed = self._run_reminder_scopes(who, rows)
                self.assertNotEqual(result[0], "ok", result)
                self.assertEqual(mailed, set())

    # ------------------------------------------------------------------ the Error Log read

    def test_recent_error_log_endpoint_is_gone_for_every_caller(self):
        cmd = f"{PKG}.api.donor_auto_creation_management.get_recent_error_logs"
        p = self._all_personas_scopes()
        marker = f"scopes-marker-{self.suffix_scopes}"
        frappe.log_error(title="scopes marker", message=marker)
        for who in ("staff", "sysman", "volunteer", "admin_seat"):
            with self.subTest(persona=who):
                kind, text, log, *_ = self._dispatch_scopes(p[who], cmd, {})
                self.assertNotEqual(kind, "ok")
                self.assertNotIn(marker, text + " ".join(log))
        # controls: the module still serves its other endpoints, and Error Log stays a System Manager doctype
        sibling = frappe.get_attr(f"{PKG}.api.donor_auto_creation_management.get_customer_groups")
        self.assertIn(sibling, frappe.whitelisted)
        self.assertFalse(frappe.has_permission("Error Log", "read", user=p.volunteer))
        self.assertTrue(frappe.has_permission("Error Log", "read", user=p.sysman))

    # ------------------------------------------------------------------ the volunteer directory

    def _directory_scopes(self, user):
        """What get_volunteers_with_filters returns for ``user``, and what the Volunteer list shows."""
        cmd = f"{PKG}.verenigingen.doctype.volunteer.volunteer.get_volunteers_with_filters"
        original = frappe.session.user
        frappe.set_user(user)
        try:
            shown = set(frappe.get_list("Volunteer", filters={"status": "Active"}, pluck="name", limit_page_length=0))
        finally:
            frappe.set_user(original)
        env = EnvironBuilder(path=f"/api/method/{cmd}", data={"max_results": 200}, method="POST").get_environ()
        in_test = frappe.flags.in_test
        frappe.set_user(user)
        frappe.flags.in_test = False  # Mock justified: Infrastructure - real dispatch outside test mode
        frappe.local.request = Request(env)  # Mock justified: Infrastructure - request context
        frappe.local.form_dict = frappe._dict({"max_results": 200})  # Mock justified: Infrastructure
        frappe.local.response = frappe._dict()  # Mock justified: Infrastructure
        try:
            rows = frappe.handler.execute_cmd(cmd)
        finally:
            frappe.flags.in_test = in_test  # Mock justified: Infrastructure
            frappe.set_user(original)
        return {r["name"] for r in rows}, shown

    def test_volunteer_directory_matches_the_volunteer_list_per_caller(self):
        other = self._person_scopes("other")
        mate = self._person_scopes("mate")
        self.add_member_to_test_chapter(mate.member, self.chapter_scopes.name)
        volunteer_user = self._person_scopes("vol")
        sync_user_role_profile(volunteer_user.user)
        seat_user = self._board_scopes("Admin")
        seat_volunteer = frappe.db.get_value("Volunteer", {"member": frappe.db.get_value("Member", {"user": seat_user}, "name")}, "name")
        frappe.db.set_value("Volunteer", seat_volunteer, "status", "Active")
        staff = self._staffer_scopes("dirstaff")

        mine, shown = self._directory_scopes(volunteer_user.user)
        self.assertEqual(shown, {volunteer_user.volunteer}, "fixture: the list shows a volunteer only their own row")
        self.assertEqual(mine, shown)
        self.assertNotIn(other.volunteer, mine)
        self.assertNotIn(mate.volunteer, mine)

        seat_dir, seat_shown = self._directory_scopes(seat_user)
        self.assertIn(mate.volunteer, seat_shown, "fixture: a board seat sees its chapter's volunteers")
        self.assertNotIn(other.volunteer, seat_shown, "fixture: ... and not other volunteers")
        self.assertEqual(seat_dir, seat_shown)

        staff_dir, staff_shown = self._directory_scopes(staff.user)
        self.assertTrue({other.volunteer, mate.volunteer, volunteer_user.volunteer} <= staff_shown)
        self.assertTrue(staff_dir <= staff_shown)
        self.assertTrue({other.volunteer, mate.volunteer, volunteer_user.volunteer} <= staff_dir)
