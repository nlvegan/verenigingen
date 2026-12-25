"""A dues-schedule or termination context opened for one document does not cover another.

Each test enters the context for document A and runs the production check on document B; the
control enters it for B, so the refusal is the subject's doing and not a broken fixture.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.status_transition_guard import (
    DUES_SCHEDULE_IGNORE_PERMISSIONS,
    DUES_SCHEDULE_SKIP_MEMBERSHIP_VALIDATION,
    DUES_SCHEDULE_SKIP_MINIMUM_VALIDATION,
    MEMBER_TERMINATION_FINAL_STATUS,
    server_context,
)


class _TwoSchedulesFixture(EnhancedTestCase):
    def _two_members_with_a_schedule(self):
        membership_type = self.create_test_membership_type("Scope Type", minimum_amount=24)
        found = []
        for label in ("ScopeA", "ScopeB"):
            member = self.create_test_member(first_name=label)
            self.link_member_to_customer(member)
            self.create_test_membership(member_name=member.name, membership_type=membership_type.name)
            found.append((member, frappe.get_doc("Membership Dues Schedule", self.get_active_schedule_for_member(member.name).name)))
        return membership_type, found


class TestDuesScheduleContextsCoverOnlyTheirSchedule(_TwoSchedulesFixture):
    def test_the_permission_skip_for_one_schedule_does_not_skip_the_check_of_another(self):
        _type, ((_a, sched_a), (_b, sched_b)) = self._two_members_with_a_schedule()
        user = "scope-random@example.com"
        with server_context(DUES_SCHEDULE_IGNORE_PERMISSIONS, subject=sched_a.name):
            other = self.service().validate_permissions(sched_b, user=user)
        self.assertNotEqual(other.reason, "Permissions explicitly ignored")
        with server_context(DUES_SCHEDULE_IGNORE_PERMISSIONS, subject=sched_b.name):
            named = self.service().validate_permissions(sched_b, user=user)
        self.assertEqual(named.reason, "Permissions explicitly ignored", "control: its own subject skips")

    def test_the_membership_check_skip_for_one_schedule_does_not_skip_the_check_of_another(self):
        _type, ((_a, sched_a), (member_b, sched_b)) = self._two_members_with_a_schedule()
        frappe.db.set_value("Membership", {"member": member_b.name}, "status", "Cancelled")  # stand-in lapse
        with server_context(DUES_SCHEDULE_SKIP_MEMBERSHIP_VALIDATION, subject=sched_a.name):
            with self.assertRaises(frappe.ValidationError):
                sched_b.validate_member_membership()
        with server_context(DUES_SCHEDULE_SKIP_MEMBERSHIP_VALIDATION, subject=sched_b.name):
            sched_b.validate_member_membership()  # control: its own subject skips

    def test_the_minimum_skip_for_one_schedule_does_not_skip_the_template_check_of_another(self):
        membership_type, ((_a, sched_a), (_b, sched_b)) = self._two_members_with_a_schedule()
        template = frappe.db.get_value("Membership Type", membership_type.name, "dues_schedule_template")
        # stand-in: a template misconfigured below the type's minimum, written directly
        frappe.db.set_value(
            "Membership Dues Schedule", template, {"minimum_amount": 5, "dues_rate": 10, "suggested_amount": 10}
        )
        sched_b.notes = "scope touched"
        with server_context(DUES_SCHEDULE_SKIP_MINIMUM_VALIDATION, subject=sched_a.name):
            with self.assertRaises(frappe.ValidationError):
                sched_b.save()
        sched_b.reload()
        sched_b.notes = "scope touched"
        with server_context(DUES_SCHEDULE_SKIP_MINIMUM_VALIDATION, subject=sched_b.name):
            sched_b.save()  # control: its own subject skips

    @staticmethod
    def service():
        from verenigingen.services.billing.dues_schedule_permission_service import (
            get_dues_schedule_permission_service,
        )

        return get_dues_schedule_permission_service()


class TestTerminationContextCoversOnlyItsMember(EnhancedTestCase):
    def test_the_final_status_pinned_for_one_member_does_not_rewrite_another(self):
        from verenigingen.verenigingen.doctype.member.member_utils import update_termination_status_display

        member_a = self.create_test_member(first_name="TermScopeA")
        member_b = self.create_test_member(first_name="TermScopeB")
        doc_b = frappe.get_doc("Member", member_b.name)
        before = doc_b.status
        with server_context(MEMBER_TERMINATION_FINAL_STATUS, subject=member_a.name, value="Deceased"):
            update_termination_status_display(doc_b)
        self.assertEqual(doc_b.status, before)

    def test_control_the_pin_for_the_member_itself_is_applied(self):
        from verenigingen.verenigingen.doctype.member.member_utils import update_termination_status_display

        member_b = self.create_test_member(first_name="TermScopeC")
        doc_b = frappe.get_doc("Member", member_b.name)
        with server_context(MEMBER_TERMINATION_FINAL_STATUS, subject=member_b.name, value="Deceased"):
            try:
                update_termination_status_display(doc_b)
            except frappe.PermissionError:
                pass  # the transition guard judged the rewritten value: the pin was applied
        self.assertEqual(doc_b.status, "Deceased")


class TestSecondSaveOfOneInMemoryScheduleRunsTheTemplateCheckAgain(_TwoSchedulesFixture):
    """A schedule object saved twice is validated twice, in full: a template that has become invalid
    between the saves refuses the second save, and a rate below the type minimum is refused."""

    def _fresh_schedule(self):
        membership_type, ((_member, schedule), _other) = self._two_members_with_a_schedule()
        return membership_type, schedule

    def test_a_valid_rate_saves_twice(self):
        _type, schedule = self._fresh_schedule()
        schedule.notes = "first"
        schedule.save()
        schedule.dues_rate = schedule.dues_rate + 1
        schedule.save()
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule.name, "dues_rate"), schedule.dues_rate)

    def test_a_rate_below_the_minimum_on_the_second_save_is_refused_and_not_stored(self):
        membership_type, schedule = self._fresh_schedule()
        stored = frappe.db.get_value("Membership Dues Schedule", schedule.name, "dues_rate")
        schedule.notes = "first"
        schedule.save()
        schedule.dues_rate = 1
        with self.assertRaises(frappe.ValidationError):
            schedule.save()
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule.name, "dues_rate"), stored)

    def test_a_template_that_became_invalid_between_the_saves_refuses_the_second_save(self):
        membership_type, schedule = self._fresh_schedule()
        schedule.notes = "first"
        schedule.save()
        template = frappe.db.get_value("Membership Type", membership_type.name, "dues_schedule_template")
        frappe.db.set_value(
            "Membership Dues Schedule", template, {"minimum_amount": 5, "dues_rate": 10, "suggested_amount": 10}
        )
        schedule.notes = "second"
        with self.assertRaises(frappe.ValidationError):
            schedule.save()
