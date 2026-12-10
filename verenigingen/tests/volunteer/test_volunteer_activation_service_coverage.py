"""
Real-integration coverage for
``verenigingen/services/volunteer/volunteer_activation_service.py``.

The module's public entry point is ``activate_volunteer_record(member)``. It
wraps its whole body in a bare ``try/except`` that routes failures to
``safe_log_error`` (title "Volunteer activation error") and SWALLOWS — so a
naive "did not raise" smoke test passes even when the product is broken. Two
hardening techniques (mirroring tests/events/test_team_events_coverage.py) are
used here:

1. ``self.assertNoErrorLog()`` around every happy/no-op path. ``log_error``
   commits independently of the test transaction, so a swallowed exception
   flips a silent green pass into a real failure.

2. Real side-effect assertions — the Volunteer row actually flips to "Active",
   the orphaned-by-email volunteer is actually relinked to the member, the
   member's ``volunteer_record`` is actually populated, and re-activation is
   idempotent — not just "the call returned".

The existing TestVolunteerActivationService in
``test_volunteer_service_coverage.py`` only smoke-tests ``_log_upgrade_result``
and wraps ``activate_volunteer_record`` in ``except Exception: pass`` (so it
cannot fail). This file deliberately does NOT duplicate those weak methods; it
asserts the real status/link side effects instead.

The user-account upgrade branch (``if member.user:`` ->
``upgrade_member_to_volunteer_user``) IS exercised end to end here. Despite an
earlier sweep's conclusion, that path is a *pure local-DB* operation (it flips
the linked User's ``user_type`` from "Website User" to "System User" and resets
``block_modules``) with NO external API call. The ``@critical_api`` decorator on
``upgrade_member_to_volunteer_user`` runs unconditionally and converts its
``OperationResult`` into the nested dict the service consumes; under
``frappe.flags.in_test`` the framework treats the call as CLI, so rate-limit /
IP / request-size / CSRF gates are skipped and an Administrator-context test
reaches the real upgrade. We assert the real ``user_type`` flip, the
already-upgraded no-op, and the create-fallback variant.
"""

from unittest.mock import patch

import frappe

from verenigingen.services.volunteer.volunteer_activation_service import (
    _log_upgrade_result,
    activate_volunteer_record,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.account_creation_request.account_creation_request import (
    ACCOUNT_JOB,
    APPROVED_ACCOUNT_JOB,
)


def _hold_account_creation_jobs(test):
    """Drop the RQ push of the account-creation jobs for the duration of one test (#3404).

    Creating a volunteer queues an Account Creation Request, and `frappe.enqueue` pushes its job
    to Redis even under test. CI runs no worker, so the job never executes; a bench worker does
    run here, picks it up at an arbitrary moment (inside a later `assertNoErrorLog` window) and
    logs "Approved Account Creation Refused". These tests check activation, not the job, so only
    the push is stubbed; the ACR row is still written and every other job is forwarded.
    """
    real_enqueue = frappe.enqueue

    # Mock justified: Infrastructure - the RQ push; a worker only exists on local benches (CI has none).
    def enqueue_unless_account_job(method=None, *args, **kwargs):
        if method in (ACCOUNT_JOB, APPROVED_ACCOUNT_JOB):
            return None
        return real_enqueue(method, *args, **kwargs)

    patcher = patch("frappe.enqueue", side_effect=enqueue_unless_account_job)
    patcher.start()
    test.addCleanup(patcher.stop)


class TestVolunteerActivationServiceCoverage(EnhancedTestCase):
    """Real integration coverage for activate_volunteer_record + helpers."""

    def setUp(self):
        super().setUp()
        _hold_account_creation_jobs(self)

    # ------------------------------------------------------------------ helpers
    def _make_member(self, prefix="act"):
        """Member with a real, unique email and no linked user (avoids the
        heavy System-User upgrade branch)."""
        member = self.create_test_member(
            first_name="Activate", last_name=prefix.title(), birth_date="1990-01-01"
        )
        email = f"{prefix}.{frappe.generate_hash(length=8)}@example.invalid"
        member.db_set("email", email, update_modified=False)
        member.reload()
        return member, email

    def _make_volunteer(self, member, status="New"):
        return self.create_test_volunteer(member_name=member.name, status=status)

    def _make_website_user_for_member(self, member, prefix="vu"):
        """Create a real ``Website User`` and link it to ``member.user``.

        ``create_test_user`` switches to Administrator internally (a factory
        helper, not a test-body privileged write), so this stays enforcer
        compliant. The user is created as a *Website User* so the activation
        upgrade branch has something real to flip to *System User*.
        """
        email = f"{prefix}.{frappe.generate_hash(length=8)}@example.invalid"
        # No roles -> avoids the System-Manager default; we want a plain
        # Website User as the genuine pre-upgrade state.
        user = self.create_test_user(email, roles=[])
        # Force the pre-upgrade state directly (db_set bypasses the User save
        # hooks and avoids ignore_permissions in the test body).
        user.db_set("user_type", "Website User", update_modified=False)
        user.reload()
        member.db_set("user", user.name, update_modified=False)
        member.reload()
        return user

    # ============================================================ _log_upgrade_result
    # The convenience logger has four distinct branches; the existing file covers
    # success + meta-None + plain failure. These add the two uncovered shapes.
    def test_log_upgrade_result_failure_non_dict_error(self):
        """error that is not a dict -> errors defaults to [] (no crash)."""
        # a failed upgrade is recorded in the Error Log since #2860 (asserted in test_member_role_no_desk_access_2860)
        with self.assertNoErrorLog(ignore=["Volunteer user upgrade refused"]):
            _log_upgrade_result({"success": False, "error": "a bare string"}, "ctx")

    def test_log_upgrade_result_failure_with_error_list(self):
        """error dict with an 'errors' list -> joined into the warning."""
        with self.assertNoErrorLog(ignore=["Volunteer user upgrade refused"]):
            _log_upgrade_result(
                {"success": False, "error": {"errors": ["role missing", "user gone"]}},
                "ctx",
            )

    def test_log_upgrade_result_success_with_message(self):
        with self.assertNoErrorLog():
            _log_upgrade_result({"success": True, "meta": {"message": "done"}}, "ctx")

    # ============================================================ existing-volunteer path
    def test_activate_flips_existing_volunteer_to_active(self):
        """An existing volunteer linked by ``member`` is set to Active and the
        member's ``volunteer_record`` is populated."""
        member, _ = self._make_member("flip")
        volunteer = self._make_volunteer(member, status="New")
        self.assertEqual(volunteer.status, "New")

        with self.assertNoErrorLog():
            activate_volunteer_record(member)

        volunteer.reload()
        self.assertEqual(volunteer.status, "Active", "existing volunteer must be flipped to Active")
        # member.volunteer_record should now point at the volunteer.
        self.assertEqual(
            frappe.db.get_value("Member", member.name, "volunteer_record"),
            volunteer.name,
            "member.volunteer_record must be linked to the activated volunteer",
        )

    def test_activate_is_idempotent_on_already_active(self):
        """Re-activating an already-Active volunteer is a clean no-op (still
        Active, still linked, no error)."""
        member, _ = self._make_member("idem")
        volunteer = self._make_volunteer(member, status="Active")

        with self.assertNoErrorLog():
            activate_volunteer_record(member)
            # Second call - must remain stable and not error.
            activate_volunteer_record(member)

        volunteer.reload()
        self.assertEqual(volunteer.status, "Active")
        self.assertEqual(
            frappe.db.get_value("Member", member.name, "volunteer_record"),
            volunteer.name,
        )

    # ===================================================== user-account upgrade branch
    def test_activate_upgrades_linked_website_user_to_system_user(self):
        """Existing volunteer + member.user is a Website User -> the user is
        really upgraded to System User (lines 80-87, the previously-"ceiling"
        branch).

        This is a pure-DB upgrade: no external API, no banned mock. We assert
        the real side effect (user_type flips) plus the usual activation effects.
        """
        member, _ = self._make_member("upg")
        volunteer = self._make_volunteer(member, status="New")
        user = self._make_website_user_for_member(member)
        # user_type is derived from the roles on save. Since #2860 the member role carries no desk
        # access, so the user needs a desk role (the volunteer one) for the upgrade to stick; a
        # member-only user is covered by test_member_role_no_desk_access_2860.
        user.add_roles("Verenigingen Volunteer")
        user.db_set("user_type", "Website User", update_modified=False)
        self.assertEqual(
            frappe.db.get_value("User", user.name, "user_type"),
            "Website User",
            "precondition: linked user starts as a Website User",
        )

        with self.assertNoErrorLog():
            activate_volunteer_record(member)

        volunteer.reload()
        self.assertEqual(volunteer.status, "Active")
        # The real upgrade side effect: Website User -> System User.
        self.assertEqual(
            frappe.db.get_value("User", user.name, "user_type"),
            "System User",
            "the linked Website User must be upgraded to System User on activation",
        )

    def test_activate_upgrade_is_noop_when_user_already_system_user(self):
        """member.user is already a System User -> upgrade returns the
        already-upgraded success branch; activation stays clean (still exercises
        lines 80-87 + the success arm of _log_upgrade_result)."""
        member, _ = self._make_member("alreadysys")
        volunteer = self._make_volunteer(member, status="New")
        user = self._make_website_user_for_member(member)
        # Promote up front so the upgrade is a no-op.
        user.db_set("user_type", "System User", update_modified=False)
        user.reload()

        with self.assertNoErrorLog():
            activate_volunteer_record(member)

        volunteer.reload()
        self.assertEqual(volunteer.status, "Active")
        self.assertEqual(
            frappe.db.get_value("User", user.name, "user_type"),
            "System User",
            "an already-System User stays a System User (no-op upgrade)",
        )

    # ============================================================ orphaned-by-email path
    def test_activate_relinks_orphaned_volunteer_found_by_email(self):
        """A volunteer whose ``member`` link is broken but whose ``email``
        matches the member is relinked, renamed, and activated.

        Build two members sharing the activation target's email path: create a
        volunteer linked to a *throwaway* member, then null its ``member`` link
        so ``get_volunteer_for_member`` cannot find it and the by-email lookup
        is exercised.
        """
        member, email = self._make_member("orphan")

        # Orphan volunteer: linked to a different member, but carrying the
        # target member's email; then sever its member link.
        other, _ = self._make_member("orphan-other")
        volunteer = self._make_volunteer(other, status="New")
        volunteer.db_set("email", email, update_modified=False)
        volunteer.db_set("member", None, update_modified=False)
        volunteer.reload()
        self.assertIsNone(frappe.db.get_value("Volunteer", volunteer.name, "member"))

        with self.assertNoErrorLog():
            activate_volunteer_record(member)

        volunteer.reload()
        # Relinked to the target member ...
        self.assertEqual(volunteer.member, member.name, "orphaned volunteer must be relinked by email")
        # ... renamed to the member's full name ...
        self.assertEqual(volunteer.volunteer_name, member.full_name)
        # ... and activated.
        self.assertEqual(volunteer.status, "Active")
        self.assertEqual(
            frappe.db.get_value("Member", member.name, "volunteer_record"),
            volunteer.name,
        )

    # ============================================================ create-fallback path
    def test_activate_creates_volunteer_when_none_exists(self):
        """No volunteer exists and member is interested_in_volunteering ->
        a new volunteer is created and activated."""
        member, _ = self._make_member("create")
        member.db_set("interested_in_volunteering", 1, update_modified=False)
        member.reload()
        self.assertFalse(frappe.db.exists("Volunteer", {"member": member.name}))

        with self.assertNoErrorLog():
            activate_volunteer_record(member)

        vol_name = frappe.db.get_value("Volunteer", {"member": member.name}, "name")
        self.assertTrue(vol_name, "a volunteer should have been created for the interested member")
        self.assertEqual(
            frappe.db.get_value("Volunteer", vol_name, "status"),
            "Active",
            "the newly-created volunteer must be activated",
        )
        if vol_name:
            self._track_test_document("Volunteer", vol_name, priority=1)

    def test_activate_creates_volunteer_and_upgrades_linked_user(self):
        """No volunteer exists, member is interested AND has a linked Website
        User -> a volunteer is created/activated and the user is upgraded
        (the create-fallback upgrade branch, lines 111-118)."""
        member, _ = self._make_member("createupg")
        member.db_set("interested_in_volunteering", 1, update_modified=False)
        member.reload()
        user = self._make_website_user_for_member(member)
        self.assertFalse(frappe.db.exists("Volunteer", {"member": member.name}))

        with self.assertNoErrorLog():
            activate_volunteer_record(member)

        vol_name = frappe.db.get_value("Volunteer", {"member": member.name}, "name")
        self.assertTrue(vol_name, "a volunteer should have been created for the interested member")
        self.assertEqual(
            frappe.db.get_value("Volunteer", vol_name, "status"),
            "Active",
            "the newly-created volunteer must be activated",
        )
        self.assertEqual(
            frappe.db.get_value("User", user.name, "user_type"),
            "System User",
            "the linked Website User must be upgraded during create-fallback activation",
        )
        if vol_name:
            self._track_test_document("Volunteer", vol_name, priority=1)

    def test_activate_no_volunteer_and_not_interested_is_clean_noop(self):
        """No existing volunteer + member not interested -> create_volunteer_record
        returns None; activation is a clean no-op (no error, no volunteer)."""
        member, _ = self._make_member("nointerest")
        member.db_set("interested_in_volunteering", 0, update_modified=False)
        member.reload()

        with self.assertNoErrorLog():
            activate_volunteer_record(member)

        self.assertFalse(
            frappe.db.exists("Volunteer", {"member": member.name}),
            "uninterested member without a volunteer must not get one created",
        )

    # ===================================================== outer swallow-and-log contract
    def test_activate_logs_and_reraises_on_save_failure(self):
        """The whole body is wrapped in a try/except that routes failures to
        ``safe_log_error`` and RE-RAISES them (#3051): the approval caller turns the
        error into a warning on its response, so the failure is no longer invisible.
        (This test used to assert the swallow, which was the defect.)

        Trigger a *real* save failure with no mock: point the volunteer's
        ``member`` link at a deleted Member, then activate. The activation's
        ``volunteer.save()`` re-validates the dangling link and raises
        ``LinkValidationError``, which the outer handler must catch + log
        rather than propagate.
        """
        member, email = self._make_member("swallow")

        # An orphaned-by-email volunteer (member link severed) so the by-email
        # relink path runs. That path sets
        #   volunteer.volunteer_name = member.full_name or "{first} {last}".strip()
        # then saves. Blank the member's name fields (a real possibility for a
        # partially-imported/corrupt member) so volunteer_name resolves to ""
        # and the save trips Volunteer's mandatory volunteer_name -> the outer
        # handler must catch + log it, not propagate.
        other, _ = self._make_member("swallow-other")
        volunteer = self._make_volunteer(other, status="New")
        volunteer.db_set("email", email, update_modified=False)
        volunteer.db_set("member", None, update_modified=False)
        volunteer.reload()

        member.db_set("full_name", "", update_modified=False)
        member.db_set("first_name", "", update_modified=False)
        member.db_set("last_name", "", update_modified=False)
        member.reload()

        # The outer handler logs via safe_log_error (title "Volunteer activation
        # error"); register it so the automatic tearDown check tolerates it.
        self.expectErrorLog("Volunteer activation error")

        # Logged AND raised (#3051): the mandatory-field failure reaches the caller.
        with self.assertErrorLog("Volunteer activation error"):
            with self.assertRaises(frappe.ValidationError):
                activate_volunteer_record(member)

        # The volunteer was NOT activated (the relink save failed before the
        # status flip), proving the failure path really fired.
        self.assertEqual(
            frappe.db.get_value("Volunteer", volunteer.name, "status"),
            "New",
            "a failed relink must leave the volunteer un-activated",
        )

    # ============================================================ permission gate
    def test_activate_throws_without_volunteer_write_permission(self):
        """The function refuses to run for a user lacking Volunteer write.

        A freshly created member-portal User (no Volunteer write) must trip the
        ``frappe.has_permission("Volunteer", "write")`` guard and raise.
        """
        member, _ = self._make_member("perm")
        volunteer = self._make_volunteer(member, status="New")

        user = self._make_unprivileged_user()
        with self.as_user(user):
            self.assertFalse(frappe.has_permission("Volunteer", "write"))
            # The guard uses frappe.throw -> ValidationError (not PermissionError).
            with self.assertRaises(frappe.ValidationError):
                activate_volunteer_record(member)

        # Status untouched by the rejected attempt.
        volunteer.reload()
        self.assertEqual(volunteer.status, "New")

    # ------------------------------------------------------------------ helper
    def _make_unprivileged_user(self, prefix="noperm"):
        """A real enabled User with no roles (so no Volunteer write)."""
        email = f"{prefix}.{frappe.generate_hash(length=8)}@example.invalid"
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "NoPerm",
                "last_name": "User",
                "send_welcome_email": 0,
                "enabled": 1,
            }
        )
        user.insert(ignore_permissions=True)
        self._track_test_document("User", user.name, priority=2)
        return email


class TestVolunteerActivationOrphanLookup2784(EnhancedTestCase):
    """#2784 point 1: the by-email relink must adopt ORPHANS only.

    The attacker is a real, least-privileged board member (`create_test_board_member`),
    and the call goes through `_activate_volunteer_if_requested`, the approval flow's
    own caller of `activate_volunteer_record`. Fixture shortcut (stated, per the brief):
    the victim's volunteer carries member2's email through `db_set`, since the email
    collision is the precondition under test, not a flow being exercised.
    """

    def setUp(self):
        super().setUp()
        _hold_account_creation_jobs(self)

    def _member_with_email(self, prefix):
        member = self.create_test_member(first_name="Orph", last_name=prefix.title(), birth_date="1990-01-01")
        email = f"{prefix}.{frappe.generate_hash(length=8)}@example.invalid"
        member.db_set("email", email, update_modified=False)
        member.db_set("interested_in_volunteering", 1, update_modified=False)
        member.reload()
        return member, email

    def _volunteer_with_email(self, owner, email, status="New"):
        volunteer = self.create_test_volunteer(member_name=owner.name, status=status)
        volunteer.db_set("email", email, update_modified=False)
        return volunteer

    def _activate_as_board(self, member):
        from verenigingen.api.membership_application_review import _activate_volunteer_if_requested

        board = self.create_test_board_member(self.create_test_chapter().name)
        with self.as_user(board.user):
            _activate_volunteer_if_requested(member, True)

    def test_staff_activation_leaves_a_volunteer_linked_elsewhere_alone(self):
        """Staff may repoint, so the guard does not save the victim: only the lookup does."""
        victim_owner, _ = self._member_with_email("victim1")
        member2, email2 = self._member_with_email("mine2")
        victim = self._volunteer_with_email(victim_owner, email2)

        activate_volunteer_record(member2)

        self.assertEqual(frappe.db.get_value("Volunteer", victim.name, "member"), victim_owner.name)
        self.assertEqual(frappe.db.get_value("Volunteer", victim.name, "status"), "New")
        own = frappe.db.get_value("Volunteer", {"member": member2.name}, ["name", "status"], as_dict=True)
        self.assertTrue(own, "member2 must get a Volunteer of its own (create fallback)")
        self.assertNotEqual(own.name, victim.name)
        self.assertEqual(own.status, "Active")

    def test_board_approver_does_not_lose_activation_to_a_swallowed_refusal(self):
        """Through the approval flow's own caller, as a real board member.

        On develop the by-email match is repointed, #2752's guard refuses it, the caller
        swallows the refusal and member2 ends with NO volunteer. After the fix member2
        gets its own. It stays status New: a chapter-scoped board user cannot save the
        status flip on a chapterless Volunteer (PermissionError, swallowed; a separate,
        pre-existing defect that also hits a member with no email collision).
        """
        victim_owner, _ = self._member_with_email("victim3")
        member2, email2 = self._member_with_email("mine3")
        victim = self._volunteer_with_email(victim_owner, email2)

        self.expectErrorLog("Volunteer activation error")
        self._activate_as_board(member2)

        self.assertEqual(frappe.db.get_value("Volunteer", victim.name, "member"), victim_owner.name)
        own = frappe.db.get_value("Volunteer", {"member": member2.name}, "name")
        self.assertTrue(own, "member2 must end with a Volunteer of its own, not none")
        self.assertNotEqual(own, victim.name)

    def test_the_lookup_helper_skips_a_linked_volunteer_and_finds_an_orphan(self):
        from verenigingen.utils.member_utils import get_orphan_volunteer_for_email

        owner, _ = self._member_with_email("linked")
        member2, email2 = self._member_with_email("probe")
        linked = self._volunteer_with_email(owner, email2)
        self.assertIsNone(get_orphan_volunteer_for_email(email2))

        linked.db_set("member", None, update_modified=False)
        self.assertEqual(get_orphan_volunteer_for_email(email2), linked.name)
        # An empty-string member is an orphan too (frappe's ["in", (None, "")] covers both)
        linked.db_set("member", "", update_modified=False)
        self.assertEqual(get_orphan_volunteer_for_email(email2), linked.name)
        self.assertIsNone(get_orphan_volunteer_for_email(""))

    def test_a_real_orphan_with_the_matching_email_is_still_adopted(self):
        old_owner, _ = self._member_with_email("oldowner")
        member2, email2 = self._member_with_email("adopt")
        orphan = self._volunteer_with_email(old_owner, email2)
        orphan.db_set("member", None, update_modified=False)

        activate_volunteer_record(member2)

        self.assertEqual(frappe.db.get_value("Volunteer", orphan.name, "member"), member2.name)
        self.assertEqual(frappe.db.get_value("Volunteer", orphan.name, "status"), "Active")

    def test_an_already_linked_volunteer_of_this_member_is_still_activated(self):
        member2, email2 = self._member_with_email("own")
        own = self._volunteer_with_email(member2, email2)

        activate_volunteer_record(member2)

        self.assertEqual(frappe.db.get_value("Volunteer", own.name, "member"), member2.name)
        self.assertEqual(frappe.db.get_value("Volunteer", own.name, "status"), "Active")
