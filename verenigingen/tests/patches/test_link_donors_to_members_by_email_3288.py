"""#3288: the one-off patch linking Donor.member where the e-mail match is unambiguous.

Real rows (Member, Donor, User); no stubs. Probe shortcut, stated: the Member's ``user`` is set with
``db_set`` (production sets it at account creation), and Donors are unlinked by default (the factory
never links them).

Run with:
    PYTHONPATH=<wt> scripts/testing/run_without_credentials.sh test_site_8 \\
        verenigingen.tests.patches.test_link_donors_to_members_by_email_3288
"""

import frappe
from frappe.utils import now_datetime

from verenigingen.patches.v2_2 import link_donors_to_members_by_email_3288 as patch_3288
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class LinkDonorsToMembers3288(EnhancedTestCase):
    def _member_for_link3288(self, email, with_user=True):
        member = self.create_test_member(
            first_name="Link", last_name="Member", email=email, birth_date="1990-01-01"
        )
        if with_user:
            if not frappe.db.exists("User", member.email):
                frappe.get_doc(
                    {"doctype": "User", "email": member.email, "first_name": "Link", "send_welcome_email": 0}
                ).insert()
            member.db_set("user", member.email)
        return member

    def _planned_links3288(self):
        return dict(patch_3288.plan_links())

    def test_unambiguous_match_is_linked_case_insensitively_and_trimmed(self):
        member = self._member_for_link3288(f"link3288-{now_datetime().strftime('%H%M%S%f')}@example.com")
        donor = self.create_test_donor(donor_email=f"  {member.email.upper()} ")
        self.assertEqual(self._planned_links3288().get(donor.name), member.name)
        patch_3288.execute()
        self.assertEqual(frappe.db.get_value("Donor", donor.name, "member"), member.name)

    def test_dry_run_writes_nothing_and_returns_the_plan(self):
        member = self._member_for_link3288(f"dry3288-{now_datetime().strftime('%H%M%S%f')}@example.com")
        donor = self.create_test_donor(donor_email=member.email)
        links = patch_3288.execute(dry_run=True)
        self.assertIn((donor.name, member.name), links)
        self.assertFalse(frappe.db.get_value("Donor", donor.name, "member"))

    def test_two_donors_on_the_email_are_not_linked(self):
        member = self._member_for_link3288(f"twod3288-{now_datetime().strftime('%H%M%S%f')}@example.com")
        donors = [self.create_test_donor(donor_email=member.email) for _ in range(2)]
        planned = self._planned_links3288()
        for donor in donors:
            self.assertNotIn(donor.name, planned)

    def test_two_members_on_the_email_are_not_linked(self):
        email = f"twom3288-{now_datetime().strftime('%H%M%S%f')}@example.com"
        first = self._member_for_link3288(email)
        donor = self.create_test_donor(donor_email=first.email)
        # A second Member sharing the e-mail: the Member doctype forbids it on insert, so write it.
        second = self._member_for_link3288(f"other-{first.email}")
        second.db_set("email", first.email)
        self.assertNotIn(donor.name, self._planned_links3288())

    def test_donor_that_already_has_a_member_is_left_alone(self):
        member = self._member_for_link3288(f"has3288-{now_datetime().strftime('%H%M%S%f')}@example.com")
        other = self._member_for_link3288(f"already-{member.email}")
        donor = self.create_test_donor(donor_email=member.email)
        donor.db_set("member", other.name)
        self.assertNotIn(donor.name, self._planned_links3288())
        patch_3288.execute()
        self.assertEqual(frappe.db.get_value("Donor", donor.name, "member"), other.name)

    def test_member_without_a_user_is_not_linked(self):
        member = self._member_for_link3288(f"nouser3288-{now_datetime().strftime('%H%M%S%f')}@example.com", with_user=False)
        donor = self.create_test_donor(donor_email=member.email)
        self.assertNotIn(donor.name, self._planned_links3288())

    def test_member_that_already_has_a_linked_donor_is_not_linked_a_second(self):
        member = self._member_for_link3288(f"two3288-{now_datetime().strftime('%H%M%S%f')}@example.com")
        linked = self.create_test_donor(donor_email=f"elsewhere-{member.email}")
        linked.db_set("member", member.name)
        stray = self.create_test_donor(donor_email=member.email)
        self.assertNotIn(stray.name, self._planned_links3288())
        patch_3288.execute()
        self.assertFalse(frappe.db.get_value("Donor", stray.name, "member"))

    def test_second_run_plans_nothing(self):
        member = self._member_for_link3288(f"idem3288-{now_datetime().strftime('%H%M%S%f')}@example.com")
        donor = self.create_test_donor(donor_email=member.email)
        self.assertIn(donor.name, self._planned_links3288())
        patch_3288.execute()
        self.assertEqual(patch_3288.plan_links(), [])
