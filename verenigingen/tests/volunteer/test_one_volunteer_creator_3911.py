"""One Volunteer creator behind every caller (#3911, slice s2_services-16).

``create_volunteer_for_member`` carries the build + age rule + Member.volunteer_record
link; the desk/API function, the bulk importer and the VIP importer wrap it with their
own options. Each caller must keep its CURRENT effective behaviour, so every test here
drives the REAL caller. Probe shortcuts (stated, not hidden): member status, birth_date
and full_name are set with ``db.set_value`` to reach a state the Member form would not
produce directly; the age oracle is an independent ``relativedelta`` computation, i.e. the
rule the bulk importer used to hand-roll.
"""

import calendar

import frappe
import frappe.recorder
from dateutil.relativedelta import relativedelta
from frappe.utils import add_days, getdate

from verenigingen.services.volunteer.bulk_volunteer_creation_service import (
    BulkVolunteerCreationService,
    VolunteerCreationOutcome,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.validation_utilities import AgeValidator
from verenigingen.verenigingen.doctype.volunteer.volunteer import create_volunteer_from_member


class TestOneVolunteerCreator3911(EnhancedTestCase):
    def _member_3911(self, status="Active", birth_date=None, **kwargs):
        member = self.create_test_member(**kwargs)
        updates = {"status": status}
        if birth_date is not None:
            updates["birth_date"] = birth_date
        for field, value in updates.items():
            frappe.db.set_value("Member", member.name, field, value)
        return member

    def _bulk_3911(self, member_name):
        return BulkVolunteerCreationService().create_volunteers_for_members([member_name]).results[0]

    def _vip_create_3911(self, member_name, **row):
        from verenigingen.verenigingen.doctype.vip_import.vip_import import _create_volunteer

        return _create_volunteer(row, frappe.get_doc("Member", member_name))

    @staticmethod
    def _queries_run_by_3911(run):
        """SQL text of every statement `run()` issued, via Frappe's own query recorder."""
        recorder = frappe.recorder.record(force=True)
        try:
            run()
            return [call["query"] for call in recorder.calls]
        finally:
            recorder.cleanup()

    def _minimum_age_3911(self):
        return AgeValidator._get_configurable_min_age("volunteer")

    # -- status gate: bulk keeps it, the desk path still does not have one --

    def test_bulk_refuses_a_pending_member(self):
        member = self._member_3911("Pending")
        result = self._bulk_3911(member.name)
        self.assertEqual(result.outcome, VolunteerCreationOutcome.MEMBER_INACTIVE)
        self.assertEqual(result.details, {"status": "Pending"})
        self.assertFalse(frappe.db.exists("Volunteer", {"member": member.name}))

    def test_canonical_path_still_creates_for_a_pending_member(self):
        """Pins today's behaviour: the desk/API creator has NO member-status gate."""
        member = self._member_3911("Pending")
        result = create_volunteer_from_member(member.name, create_user_account=False)
        self.assertTrue(result["success"], result)
        self.assertTrue(frappe.db.exists("Volunteer", {"member": member.name}))

    # -- display name --

    def test_member_without_full_name_gets_the_same_volunteer_name_on_every_path(self):
        names = {}
        for path in ("canonical", "bulk", "vip"):
            member = self._member_3911(first_name="Jan", last_name="Vries")
            frappe.db.set_value("Member", member.name, {"tussenvoegsel": "de", "full_name": ""})
            if path == "canonical":
                result = create_volunteer_from_member(member.name, create_user_account=False)
                self.assertTrue(result["success"], result)
            elif path == "bulk":
                result = self._bulk_3911(member.name)
                self.assertEqual(result.outcome, VolunteerCreationOutcome.CREATED, result)
            else:
                self._vip_create_3911(member.name)
            names[path] = (
                frappe.db.get_value("Volunteer", {"member": member.name}, "volunteer_name"),
                member.last_name,
            )
        # The factory suffixes last_name, so compare against the literal rule, per member.
        for path, (volunteer_name, last_name) in names.items():
            # VIP never put the tussenvoegsel in; it now shares the canonical name.
            self.assertEqual(volunteer_name, f"Jan de {last_name}", path)

    # -- age rule: the old bulk relativedelta check and Volunteer.validate agree --

    def _birth_dates_around_the_minimum(self):
        today = getdate()
        minimum = self._minimum_age_3911()
        exact = today - relativedelta(years=minimum)
        return {
            "turns_minimum_today": exact,
            "one_day_short": add_days(exact, 1),
            "a_year_older": exact - relativedelta(years=1),
            "a_year_short": exact + relativedelta(years=1),
            # 29 Feb birthday: relativedelta and calculate_member_age must agree on it too
            "leap_day": self._latest_leap_day_born_at_least(minimum),
        }

    @staticmethod
    def _latest_leap_day_born_at_least(minimum):
        year = getdate().year - minimum
        while not calendar.isleap(year):
            year -= 1
        return getdate(f"{year}-02-29")

    def test_age_refusal_is_identical_on_bulk_and_canonical_paths(self):
        minimum = self._minimum_age_3911()
        for label, birth_date in self._birth_dates_around_the_minimum().items():
            with self.subTest(label):
                old_rule_accepts = relativedelta(getdate(), birth_date).years >= minimum

                bulk_member = self._member_3911(birth_date=birth_date)
                bulk = self._bulk_3911(bulk_member.name)
                canonical_member = self._member_3911(birth_date=birth_date)
                canonical = create_volunteer_from_member(canonical_member.name, create_user_account=False)

                self.assertEqual(bulk.outcome == VolunteerCreationOutcome.CREATED, old_rule_accepts, bulk)
                self.assertEqual(canonical["success"], old_rule_accepts, canonical)
                if not old_rule_accepts:
                    self.assertEqual(bulk.outcome, VolunteerCreationOutcome.MEMBER_TOO_YOUNG)
                    self.assertEqual(bulk.details["minimum_age"], minimum)
                    self.assertIn(f"at least {minimum} years", canonical["error"])
                    self.assertFalse(frappe.db.exists("Volunteer", {"member": bulk_member.name}))
                    self.assertFalse(frappe.db.exists("Volunteer", {"member": canonical_member.name}))

    # -- VIP keeps its lock, taken BEFORE the exists-check --

    def test_vip_still_locks_the_member_row_before_the_volunteer_exists_check(self):
        member = self._member_3911()
        statements = self._queries_run_by_3911(lambda: self._vip_create_3911(member.name))

        lock = [i for i, q in enumerate(statements) if "FOR UPDATE" in q and "tabMember" in q]
        volunteer_lookup = [i for i, q in enumerate(statements) if "tabVolunteer" in q]
        self.assertTrue(lock, "no SELECT ... FOR UPDATE on tabMember")
        self.assertLess(lock[0], volunteer_lookup[0])

    def test_canonical_and_bulk_paths_take_no_member_lock(self):
        """Control for the lock probe: only VIP asks for it."""
        for path in ("canonical", "bulk"):
            member = self._member_3911()
            if path == "canonical":
                run = lambda: create_volunteer_from_member(member.name, create_user_account=False)  # noqa: E731
            else:
                run = lambda: self._bulk_3911(member.name)  # noqa: E731
            statements = self._queries_run_by_3911(run)
            self.assertFalse([q for q in statements if "FOR UPDATE" in q and "tabMember" in q], path)

    def test_vip_returns_the_existing_volunteer_and_backfills_its_vip_user_id(self):
        member = self._member_3911()
        first = self._vip_create_3911(member.name)
        again = self._vip_create_3911(member.name, vip_user_id="VIP-3911")
        self.assertEqual(again.name, first.name)
        self.assertEqual(frappe.db.get_value("Volunteer", first.name, "vip_user_id"), "VIP-3911")

    # -- bulk leaves no queued messages behind (#659/#673 class) --

    def test_too_young_bulk_row_leaves_no_message_log_behind(self):
        today = getdate()
        young = today - relativedelta(years=self._minimum_age_3911() - 1)
        member = self._member_3911(birth_date=young)
        frappe.clear_messages()
        result = self._bulk_3911(member.name)
        self.assertEqual(result.outcome, VolunteerCreationOutcome.MEMBER_TOO_YOUNG)
        self.assertEqual(list(frappe.local.message_log), [])

    # -- per-caller options are pinned --

    def test_the_creator_does_not_bypass_permissions_by_default(self):
        from verenigingen.verenigingen.doctype.volunteer.volunteer import create_volunteer_for_member

        member = frappe.get_doc("Member", self._member_3911().name)
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": f"noperm3911-{frappe.generate_hash(length=8)}@test.example",
                "first_name": "NoPerm3911",
                "send_welcome_email": 0,
            }
        ).insert()
        original_user = frappe.session.user
        frappe.set_user(user.name)
        try:
            with self.assertRaises(frappe.PermissionError):
                create_volunteer_for_member(member)
        finally:
            frappe.set_user(original_user)
        self.assertFalse(frappe.db.exists("Volunteer", {"member": member.name}))

    @staticmethod
    def _flags_seen_at_validate_3911(run):
        """`Volunteer.flags` as Volunteer.validate saw them (a spy; the original still runs)."""
        from verenigingen.verenigingen.doctype.volunteer.volunteer import Volunteer

        seen = []
        original = Volunteer.validate

        def spy(self):
            seen.append(dict(self.flags))
            return original(self)

        Volunteer.validate = spy
        try:
            run()
        finally:
            Volunteer.validate = original
        return seen[-1]

    def test_bulk_sets_ignore_workflow_and_the_canonical_path_does_not(self):
        bulk_member = self._member_3911()
        canonical_member = self._member_3911()
        bulk_flags = self._flags_seen_at_validate_3911(lambda: self._bulk_3911(bulk_member.name))
        canonical_flags = self._flags_seen_at_validate_3911(
            lambda: create_volunteer_from_member(canonical_member.name, create_user_account=False)
        )
        self.assertTrue(bulk_flags.get("ignore_workflow"))
        self.assertFalse(canonical_flags.get("ignore_workflow"))

    def test_vip_skips_account_creation_and_flags_a_bulk_operation(self):
        vip_member = self._member_3911()
        canonical_member = self._member_3911()
        vip_flags = self._flags_seen_at_validate_3911(lambda: self._vip_create_3911(vip_member.name))
        canonical_flags = self._flags_seen_at_validate_3911(
            lambda: create_volunteer_from_member(canonical_member.name, create_user_account=False)
        )
        self.assertTrue(vip_flags.get("skip_volunteer_account_creation"))
        self.assertTrue(vip_flags.get("bulk_member_operations"))
        self.assertFalse(canonical_flags.get("skip_volunteer_account_creation"))

    # -- every path links Member.volunteer_record --
    # (Pinned here once. NOT discriminating for the explicit set_value in the creator:
    # member_back_link_service (#868) also writes the link on every Volunteer insert.)

    def test_member_volunteer_record_is_set_on_every_path(self):
        for path in ("canonical", "bulk", "vip", "application"):
            with self.subTest(path):
                member = self._member_3911()
                if path == "canonical":
                    name = create_volunteer_from_member(member.name, create_user_account=False)[
                        "volunteer_name"
                    ]
                elif path == "bulk":
                    name = self._bulk_3911(member.name).volunteer_name
                elif path == "vip":
                    name = self._vip_create_3911(member.name).name
                else:
                    from verenigingen.services.member.approval.application_helpers import (
                        create_volunteer_record,
                    )

                    doc = frappe.get_doc("Member", member.name)
                    doc.interested_in_volunteering = 1
                    name = create_volunteer_record(doc).name
                self.assertTrue(name)
                self.assertEqual(frappe.db.get_value("Member", member.name, "volunteer_record"), name)

    # -- per-caller options that must NOT leak across callers --

    def test_member_user_and_email_land_on_the_volunteer_the_same_way_on_canonical_and_vip(self):
        canonical_member = self._member_3911()
        vip_member = self._member_3911()
        users = {}
        for member in (canonical_member, vip_member):
            user = frappe.get_doc(
                {
                    "doctype": "User",
                    "email": f"vol3911-{frappe.generate_hash(length=8)}@test.example",
                    "first_name": "Vol3911",
                    "send_welcome_email": 0,
                }
            ).insert()
            users[member.name] = user.name
            frappe.db.set_value("Member", member.name, "user", user.name)
        canonical_name = create_volunteer_from_member(canonical_member.name, create_user_account=False)[
            "volunteer_name"
        ]
        vip_volunteer = self._vip_create_3911(vip_member.name)
        self.assertEqual(frappe.db.get_value("Volunteer", canonical_name, "user"), users[canonical_member.name])
        # Volunteer.user / personal_email are fetch_from member fields, so VIP (which never
        # copied them by hand) ends in the same state as the desk path.
        self.assertEqual(frappe.db.get_value("Volunteer", vip_volunteer.name, "user"), users[vip_member.name])
        for member, volunteer in ((canonical_member, canonical_name), (vip_member, vip_volunteer.name)):
            self.assertEqual(
                frappe.db.get_value("Volunteer", volunteer, "personal_email"), member.email, volunteer
            )

    # -- the name helper that replaced bulk's own joiner (ported from the bulk service's tests) --

    def test_default_volunteer_name_uses_full_name_then_parts_then_email_then_member_name(self):
        from verenigingen.verenigingen.doctype.volunteer.volunteer import _default_volunteer_name

        parts = dict(first_name="Jan", tussenvoegsel="de", last_name="Vries", email="jan@test.example")
        member = frappe._dict(full_name="Jan de Vries", name="M-001", **parts)
        self.assertEqual(_default_volunteer_name(member), "Jan de Vries")
        self.assertEqual(_default_volunteer_name(frappe._dict(member, full_name="")), "Jan de Vries")
        no_parts = frappe._dict(
            full_name="", first_name="", tussenvoegsel="", last_name="", email="jan@test.example", name="M-001"
        )
        self.assertEqual(_default_volunteer_name(no_parts), "jan@test.example")
        self.assertEqual(_default_volunteer_name(frappe._dict(no_parts, email="")), "Volunteer-M-001")
