"""Who can turn a Donation Campaign into a Project, and what a refused caller is told (#4866).

Every caller goes through ``frappe.handler.run_doc_method`` as the desk does (``PostedFormMixin._post``),
so the security tier, the campaign's own write check, the Project role permissions and the Project
permission hook all run for real. The users get their roles from the shipped Role Profiles.

PROBE SHORTCUT: none for the personas. The campaign needs the site's donation company, as the
controller's own tests do.
"""

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin
from verenigingen.tests.fixtures.posted_form_mixin import PostedFormMixin
from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
from verenigingen.utils.constants import Roles
from verenigingen.utils.project_permissions import (
    PROJECT_FULL_ACCESS_ROLES,
    get_campaign_projects_readable_by,
    get_project_permission_query_conditions,
    has_project_permission_via_team,
    invalidate_campaign_projects_memo,
)
from verenigingen.verenigingen.doctype.donation_campaign.donation_campaign import linking_campaign_project

CAMPAIGN = "Donation Campaign"
BLAMES_CONFIGURATION = "properly configured"
NAMES_PERMISSION = "not permitted to create a project for this campaign"


class _CampaignProject4866Base(PostedFormMixin, MemberOwnershipProbeMixin, EnhancedTestCase):
    POSTED_DT = CAMPAIGN

    def _campaign_4866(self):
        campaign = frappe.new_doc(CAMPAIGN)
        campaign.campaign_name = f"C4866 {frappe.generate_hash()[:8]}"
        campaign.campaign_type = "Project Funding"
        campaign.status = "Active"
        campaign.start_date = today()
        campaign.insert()
        self.track_doc(CAMPAIGN, campaign.name)
        return campaign.name

    def _post_create_project_4866(self, user, campaign, project_name=None, unnamed=False):
        """``unnamed``: send no project name, as a caller without a Project create right must."""
        frappe.clear_messages()
        result, exc = self._post(
            user,
            "create_project",
            self._payload(campaign),
            args={} if unnamed else {"project_name": project_name or f"P4866 {frappe.generate_hash()[:8]}"},
        )
        messages = " | ".join(str(m.get("message")) for m in frappe.get_message_log())
        frappe.clear_messages()
        return result, exc, messages

    def _other_project_4866(self, project_name=None):
        project = frappe.get_doc(
            {"doctype": "Project", "project_name": project_name or f"O4866 {frappe.generate_hash()[:8]}"}
        )
        project.insert()
        self.track_doc("Project", project.name)
        return project.name

    def _administrator_profile_user_4866(self):
        """System Manager + Verenigingen Administrator + Projects User, from the shipped profile."""
        user = self._staff_user("Adm4866")
        roles = set(frappe.get_roles(user))
        self.assertTrue(roles & set(PROJECT_FULL_ACCESS_ROLES), roles)
        self.assertIn("Projects User", roles)
        return user

    def _staff_profile_user_4866(self):
        """Verenigingen Staff profile: campaign write (Accounts User) and Projects User, no all-project role."""
        user = self._staff_user("Stf4866", role="Verenigingen Staff")
        roles = set(frappe.get_roles(user))
        self.assertFalse(roles & set(PROJECT_FULL_ACCESS_ROLES), roles)
        self.assertIn("Projects User", roles)
        return user

    def _system_administrator_profile_user_4866(self):
        """Verenigingen System Administrator profile: all-project roles, but no role that may create a Project."""
        user = self._staff_user("Sys4866")
        grant_matching_role_profiles(user, "Verenigingen System Administrator")
        roles = set(frappe.get_roles(user))
        self.assertTrue(roles & set(PROJECT_FULL_ACCESS_ROLES), roles)
        self.assertFalse(roles & {"Projects User", "Projects Manager"}, roles)
        return user

    def _assert_refused_for_permission_4866(self, user):
        campaign = self._campaign_4866()
        projects = frappe.db.count("Project")
        with self.assertNoErrorLog():
            result, exc, messages = self._post_create_project_4866(user, campaign)
        self.assertIsNone(result)
        self.assertIsInstance(exc, frappe.PermissionError, repr(exc))
        self.assertIn(NAMES_PERMISSION, messages)
        self.assertNotIn(BLAMES_CONFIGURATION, messages)
        self.assertEqual(frappe.db.count("Project"), projects)
        self.assertIsNone(frappe.db.get_value(CAMPAIGN, campaign, "project"))


class TestCampaignProjectCallers(_CampaignProject4866Base):
    def test_an_administrator_profile_user_creates_and_links_the_project(self):
        user = self._administrator_profile_user_4866()
        campaign = self._campaign_4866()
        with self.assertNoErrorLog():
            result, exc, messages = self._post_create_project_4866(user, campaign)
        self.assertIsNone(exc, f"{exc!r} {messages}")
        self.track_doc("Project", result.name)
        self.assertEqual(frappe.db.get_value(CAMPAIGN, campaign, "project"), result.name)
        self.assertEqual(frappe.db.get_value("Project", result.name, "owner"), user)
        self.assertTrue(frappe.db.get_value("Project", result.name, "project_name").startswith("P4866 "))

    def test_a_staff_user_creates_the_project_of_a_campaign_they_may_write(self):
        user = self._staff_profile_user_4866()
        campaign = self._campaign_4866()
        with self.assertNoErrorLog():
            result, exc, messages = self._post_create_project_4866(user, campaign, unnamed=True)
        self.assertIsNone(exc, f"{exc!r} {messages}")
        self.track_doc("Project", result.name)
        self.assertEqual(frappe.db.get_value(CAMPAIGN, campaign, "project"), result.name)
        stored = frappe.db.get_value(
            "Project", result.name, ["owner", "expected_start_date", "company"], as_dict=True
        )
        self.assertEqual(stored.owner, user)
        self.assertEqual(
            frappe.db.get_value("Project", result.name, "project_name"),
            f"Campaign: {frappe.db.get_value(CAMPAIGN, campaign, 'campaign_name')}",
        )
        self.assertEqual(stored.expected_start_date, frappe.db.get_value(CAMPAIGN, campaign, "start_date"))
        self.assertTrue(stored.company)
        self.assertEqual(frappe.db.get_value(CAMPAIGN, campaign, "modified_by"), user)

    def test_the_campaign_action_gives_staff_no_other_project_right(self):
        user = self._staff_profile_user_4866()
        campaign = self._campaign_4866()
        result, exc, _messages = self._post_create_project_4866(user, campaign, unnamed=True)
        self.assertIsNone(exc, repr(exc))
        self.track_doc("Project", result.name)
        other = self._other_project_4866()
        with self.set_user(user):
            self.assertFalse(frappe.has_permission("Project", "write", result.name))
            self.assertFalse(frappe.has_permission("Project", "delete", result.name))
            self.assertFalse(frappe.has_permission("Project", "create", frappe.new_doc("Project")))
            self.assertFalse(frappe.has_permission("Project", "read", other))

    def test_a_campaign_writer_reads_the_campaigns_project_in_document_and_list(self):
        user = self._staff_profile_user_4866()
        campaign = self._campaign_4866()
        result, exc, _messages = self._post_create_project_4866(user, campaign, unnamed=True)
        self.assertIsNone(exc, repr(exc))
        self.track_doc("Project", result.name)
        other = self._other_project_4866()
        with self.set_user(user):
            self.assertTrue(frappe.has_permission("Project", "read", result.name))
            self.assertTrue(frappe.has_permission("Project", "select", result.name))
            listed = frappe.get_list("Project", pluck="name", limit=0)
            self.assertIn(result.name, listed)
            self.assertNotIn(other, listed)
            self.assertEqual(frappe.get_doc("Project", result.name, check_permission="read").name, result.name)
        board_user, _member = self._board_member_linked_user("Rd4866")
        with self.set_user(board_user):  # Projects User without campaign write: the link gives nothing
            self.assertFalse(frappe.has_permission("Project", "read", result.name))
            self.assertNotIn(result.name, frappe.get_list("Project", pluck="name", limit=0))

    def test_staff_cannot_choose_the_name_of_the_project(self):
        """A name holding a team or chapter name would hand that team or board the project."""
        user = self._staff_profile_user_4866()
        campaign = self._campaign_4866()
        projects = frappe.db.count("Project")
        _result, exc, _messages = self._post_create_project_4866(user, campaign, project_name="Any Team Name 4866")
        self.assertIsInstance(exc, frappe.ValidationError, repr(exc))
        self.assertEqual(frappe.db.count("Project"), projects)
        self.assertIsNone(frappe.db.get_value(CAMPAIGN, campaign, "project"))

    def test_the_derived_project_name_steps_aside_for_an_existing_project(self):
        user = self._staff_profile_user_4866()
        campaign = self._campaign_4866()
        base = f"Campaign: {frappe.db.get_value(CAMPAIGN, campaign, 'campaign_name')}"
        self._other_project_4866(base)
        result, exc, messages = self._post_create_project_4866(user, campaign, unnamed=True)
        self.assertIsNone(exc, f"{exc!r} {messages}")
        self.track_doc("Project", result.name)
        name = frappe.db.get_value("Project", result.name, "project_name")
        self.assertTrue(name.startswith(base) and name != base, name)

    def test_a_campaign_writer_cannot_point_the_campaign_at_another_project(self):
        user = self._staff_profile_user_4866()
        campaign = self._campaign_4866()
        other = self._other_project_4866()
        with self.set_user(user):
            doc = frappe.get_doc(CAMPAIGN, campaign)
            doc.project = other
            with self.assertRaises(frappe.PermissionError):
                doc.save()
        frappe.clear_messages()
        self.assertIsNone(frappe.db.get_value(CAMPAIGN, campaign, "project"))
        with self.set_user(user):
            self.assertFalse(frappe.has_permission("Project", "read", other))

    def _campaign_with_project_4866(self):
        """A campaign whose project came from the create action, run as Administrator."""
        campaign = self._campaign_4866()
        project = frappe.get_doc(CAMPAIGN, campaign).create_project(f"P4866 {frappe.generate_hash()[:8]}")
        self.track_doc("Project", project.name)
        return campaign, project.name

    def test_a_campaign_writer_may_clear_the_link_and_then_reads_the_project_no_more(self):
        user = self._staff_profile_user_4866()
        campaign, project = self._campaign_with_project_4866()
        other = self._other_project_4866()
        with self.set_user(user):
            self.assertTrue(frappe.has_permission("Project", "read", project))
            doc = frappe.get_doc(CAMPAIGN, campaign)
            doc.project = other
            with self.assertRaises(frappe.PermissionError):
                doc.save()
            doc = frappe.get_doc(CAMPAIGN, campaign)
            doc.project = None
            doc.save()
            self.assertFalse(frappe.has_permission("Project", "read", project))
        frappe.clear_messages()
        self.assertIsNone(frappe.db.get_value(CAMPAIGN, campaign, "project"))

    def test_a_writer_limited_to_one_campaign_does_not_read_another_campaigns_project(self):
        user = self._staff_profile_user_4866()
        campaign_a, project_a = self._campaign_with_project_4866()
        campaign_b, project_b = self._campaign_with_project_4866()
        frappe.permissions.add_user_permission(CAMPAIGN, campaign_a, user)
        invalidate_campaign_projects_memo()  # a User Permission written mid-request is not a campaign write
        with self.set_user(user):
            self.assertTrue(frappe.has_permission(CAMPAIGN, "write", campaign_a))
            self.assertFalse(frappe.has_permission(CAMPAIGN, "write", campaign_b))
            self.assertTrue(frappe.has_permission("Project", "read", project_a))
            self.assertFalse(frappe.has_permission("Project", "read", project_b))
            listed = frappe.get_list("Project", pluck="name", limit=0)
            self.assertIn(project_a, listed)
            self.assertNotIn(project_b, listed)

    def test_the_link_marker_is_gone_after_the_create_action(self):
        campaign, _project = self._campaign_with_project_4866()
        self.assertIsNone(frappe.flags.campaign_project_being_linked)
        self.assertIsNotNone(frappe.db.get_value(CAMPAIGN, campaign, "project"))

    def test_the_link_marker_is_gone_after_a_failing_campaign_save(self):
        """PROBE SHORTCUT: the stored goal is made negative by hand, so the campaign's own save
        fails after the project was inserted."""
        campaign = self._campaign_4866()
        frappe.db.set_value(CAMPAIGN, campaign, "monetary_goal", -1)
        frappe.clear_document_cache(CAMPAIGN, campaign)
        self.expectErrorLog("Failed to create project")
        with self.assertRaises(frappe.ValidationError):
            frappe.get_doc(CAMPAIGN, campaign).create_project(f"P4866 {frappe.generate_hash()[:8]}")
        frappe.clear_messages()
        self.assertIsNone(frappe.flags.campaign_project_being_linked)

    def test_a_marker_for_another_campaign_and_project_does_not_open_the_guard(self):
        user = self._staff_profile_user_4866()
        campaign = self._campaign_4866()
        other = self._other_project_4866()
        other_campaign, other_campaign_project = self._campaign_with_project_4866()
        with linking_campaign_project(other_campaign, other_campaign_project):
            with self.set_user(user):
                doc = frappe.get_doc(CAMPAIGN, campaign)
                doc.project = other
                with self.assertRaises(frappe.PermissionError):
                    doc.save()
        frappe.clear_messages()
        self.assertIsNone(frappe.db.get_value(CAMPAIGN, campaign, "project"))

    def test_the_readable_campaign_projects_are_looked_up_once_per_request(self):
        user = self._staff_profile_user_4866()
        campaign = self._campaign_4866()
        invalidate_campaign_projects_memo()
        first = get_campaign_projects_readable_by(user)
        with self.assertQueryCount(0):
            self.assertIs(get_campaign_projects_readable_by(user), first)
        result, exc, _messages = self._post_create_project_4866(user, campaign, unnamed=True)
        self.assertIsNone(exc, repr(exc))
        self.track_doc("Project", result.name)
        self.assertNotIn(result.name, first)
        with self.set_user(user):  # created after the lookup above, in the same request
            self.assertTrue(frappe.has_permission("Project", "read", result.name))

    def test_a_full_access_role_may_set_the_campaigns_project_by_hand(self):
        user = self._administrator_profile_user_4866()
        campaign = self._campaign_4866()
        other = self._other_project_4866()
        with self.set_user(user):
            doc = frappe.get_doc(CAMPAIGN, campaign)
            doc.project = other
            doc.save()
        self.assertEqual(frappe.db.get_value(CAMPAIGN, campaign, "project"), other)

    def _assert_direct_call_refused_4866(self, user, campaign):
        """The method called in the user's name, past the form handler's own document check, so the
        action's own rule is what answers."""
        projects = frappe.db.count("Project")
        with self.set_user(user):
            with self.assertRaises(frappe.PermissionError):
                frappe.get_doc(CAMPAIGN, campaign).create_project(f"P4866 {frappe.generate_hash()[:8]}")
        frappe.clear_messages()
        self.assertEqual(frappe.db.count("Project"), projects)
        self.assertIsNone(frappe.db.get_value(CAMPAIGN, campaign, "project"))

    def _assert_posted_call_refused_4866(self, user, campaign):
        projects = frappe.db.count("Project")
        result, exc, _messages = self._post_create_project_4866(user, campaign)
        self.assertIsNone(result)
        self.assertIsInstance(exc, frappe.PermissionError, repr(exc))
        self.assertEqual(frappe.db.count("Project"), projects)
        self.assertIsNone(frappe.db.get_value(CAMPAIGN, campaign, "project"))

    def test_a_treasurer_without_campaign_write_is_refused(self):
        """Holds the Verenigingen Staff role through the Treasurer profile, but may not write a campaign."""
        user = self._staff_user("Tre4866", role="Verenigingen Treasurer")
        campaign = self._campaign_4866()
        frappe.db.set_value(CAMPAIGN, campaign, "owner", user)  # PROBE SHORTCUT: gives the if_owner READ row
        frappe.clear_document_cache(CAMPAIGN, campaign)
        with self.set_user(user):
            self.assertIn("Verenigingen Staff", frappe.get_roles())
            self.assertTrue(frappe.has_permission(CAMPAIGN, "read", campaign))
            self.assertFalse(frappe.has_permission(CAMPAIGN, "write", campaign))
        self._assert_posted_call_refused_4866(user, campaign)
        with self._bypass_tier_gate():  # Mock justified: isolates the action's own rule from the tier gate
            self._assert_direct_call_refused_4866(user, campaign)

    def test_a_chapter_board_member_is_refused_also_on_a_campaign_they_can_read(self):
        """PROBE SHORTCUT: the campaign's owner is set by hand, which gives the board member the
        if_owner READ row (not write), so "may read the campaign" has a real row to be wrong about."""
        user, _member = self._board_member_linked_user("Brd4866")
        campaign = self._campaign_4866()
        self._assert_posted_call_refused_4866(user, campaign)
        frappe.db.set_value(CAMPAIGN, campaign, "owner", user)
        frappe.clear_document_cache(CAMPAIGN, campaign)
        with self.set_user(user):
            self.assertTrue(frappe.has_permission(CAMPAIGN, "read", campaign))
            self.assertFalse(frappe.has_permission(CAMPAIGN, "write", campaign))
        self._assert_posted_call_refused_4866(user, campaign)
        with self._bypass_tier_gate():  # Mock justified: isolates the action's own rule from the tier gate
            self._assert_direct_call_refused_4866(user, campaign)

    def test_a_volunteer_is_refused(self):
        user, _member = self._user_linked_to_own_member("Vol4866", "Verenigingen Volunteer", "Verenigingen Volunteer")
        campaign = self._campaign_4866()
        self._assert_posted_call_refused_4866(user, campaign)
        with self._bypass_tier_gate():  # Mock justified: isolates the action's own rule from the tier gate
            self._assert_direct_call_refused_4866(user, campaign)

    def test_an_administrator_without_a_project_role_creates_it_as_staff(self):
        """Verenigingen Administrator is one of the staff roles, so the campaign action covers a
        caller whose own roles carry no Project create right."""
        user = self._system_administrator_profile_user_4866()
        campaign = self._campaign_4866()
        result, exc, messages = self._post_create_project_4866(user, campaign, unnamed=True)
        self.assertIsNone(exc, f"{exc!r} {messages}")
        self.track_doc("Project", result.name)
        self.assertEqual(frappe.db.get_value("Project", result.name, "owner"), user)

    def test_a_campaign_writer_who_is_not_staff_is_told_it_is_a_permission(self):
        """The Webhook User profile: Accounts User gives campaign write, no staff role, no Project role."""
        user = f"wh4866.{frappe.generate_hash(length=8)}@example.com"
        frappe.get_doc(
            {"doctype": "User", "email": user, "first_name": "Wh4866", "send_welcome_email": 0}
        ).insert()
        grant_matching_role_profiles(user, "Verenigingen Webhook User")
        roles = set(frappe.get_roles(user))
        self.assertIn("Accounts User", roles)
        self.assertFalse(roles & Roles.ADMIN_ROLES, roles)
        with self._bypass_tier_gate():  # Mock justified: isolates the action's own rule from the tier gate
            self._assert_refused_for_permission_4866(user)

    def test_a_failure_that_is_no_permission_keeps_its_error_log_row(self):
        """Control: only a permission refusal lost its Error Log row. Here the insert fails on a
        project name longer than the column, which the caller's rights have nothing to do with."""
        user = self._administrator_profile_user_4866()
        campaign = self._campaign_4866()
        logs = frappe.db.count("Error Log")
        self.expectErrorLog("Failed to create project")
        _result, exc, messages = self._post_create_project_4866(user, campaign, project_name="P4866 " + "x" * 200)
        self.assertIsInstance(exc, frappe.ValidationError, repr(exc))
        self.assertNotIsInstance(exc, frappe.PermissionError)
        self.assertNotIn(NAMES_PERMISSION, messages)
        self.assertEqual(frappe.db.count("Error Log"), logs + 1)
        self.assertIsNone(frappe.db.get_value(CAMPAIGN, campaign, "project"))


class TestProjectHookFollowsTheListFilter(_CampaignProject4866Base):
    """The document check lets through exactly the roles the list filter gives every project."""

    def _project_4866(self):
        project = frappe.get_doc({"doctype": "Project", "project_name": f"H4866 {frappe.generate_hash()[:8]}"})
        project.insert()
        self.track_doc("Project", project.name)
        return project

    def test_a_user_the_list_shows_every_project_may_also_open_one(self):
        user = self._administrator_profile_user_4866()
        project = self._project_4866()
        self.assertEqual(get_project_permission_query_conditions(user), "")
        self.assertTrue(has_project_permission_via_team(project, "read", user))
        with self.set_user(user):
            self.assertTrue(frappe.has_permission("Project", "read", project.name))
            self.assertTrue(frappe.has_permission("Project", "write", project.name))

    def test_projects_manager_alone_opens_and_writes_a_project(self):
        user = self._staff_user("Pm4866", role="Verenigingen Treasurer")
        project = self._project_4866()
        with self.set_user(user):
            self.assertEqual(set(frappe.get_roles()) & set(PROJECT_FULL_ACCESS_ROLES), {"Projects Manager"})
            self.assertTrue(frappe.has_permission("Project", "read", project.name))
            self.assertTrue(frappe.has_permission("Project", "write", project.name))

    def test_a_user_the_list_shows_no_project_is_still_refused_the_document(self):
        user = self._staff_profile_user_4866()
        project = self._project_4866()
        self.assertFalse(has_project_permission_via_team(project, "read", user))
        with self.set_user(user):
            self.assertNotIn(project.name, frappe.get_list("Project", pluck="name", limit=0))
            self.assertFalse(frappe.has_permission("Project", "read", project.name))
            self.assertFalse(frappe.has_permission("Project", "create", frappe.new_doc("Project")))

    def test_the_hook_lets_an_all_project_role_through_but_grants_nothing(self):
        user = self._system_administrator_profile_user_4866()
        project = self._project_4866()
        self.assertTrue(has_project_permission_via_team(project, "create", user))
        with self.set_user(user):
            self.assertFalse(frappe.has_permission("Project", "create", frappe.new_doc("Project")))
