"""#4481: a Member INSERT emits no status event and queues no status mail.

Real flow: ``frappe.get_doc({...}).insert()`` and ``.save()``. What is stubbed, and only that:

* ``MemberEventEmissionService.should_skip_event_emission`` -> False (it is True under
  ``frappe.flags.in_test``, which would hide the very path under test);
* ``frappe.enqueue`` and the two ``emit_member_*`` functions are replaced by recorders, so
  nothing runs and every call is visible.
"""

from unittest.mock import patch

import frappe
from frappe.utils import random_string

from verenigingen.tests.utils.base import VereningingenTestCase

from verenigingen.services.customer_handling_service import CustomerHandlingService  # noqa: E402

SERVICE = "verenigingen.services.member.lifecycle.member_event_emission_service"


class TestMemberInsertNoStatusEvent4481(VereningingenTestCase):
    def _record(self):
        self.events = []
        self.jobs = []
        stack = [
            patch(f"{SERVICE}.MemberEventEmissionService.should_skip_event_emission", return_value=False),
            patch(
                "verenigingen.events.member_events.emit_member_status_changed",
                side_effect=lambda *a, **k: self.events.append(("application_status", a, k)),
            ),
            patch(
                "verenigingen.events.member_events.emit_member_lifecycle_changed",
                side_effect=lambda *a, **k: self.events.append(("membership_status", a, k)),
            ),
            patch(
                "frappe.enqueue",
                side_effect=lambda *a, **k: self.jobs.append((a, k)),
            ),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    def _customer(self):
        customer = frappe.get_doc(
            {
                "doctype": "Customer",
                "customer_name": f"Test4481 {random_string(8)}",
                "customer_type": "Individual",
                "customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
                "territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
            }
        ).insert()
        return customer.name

    def _member_dict(self, **extra):
        tag = random_string(8).lower()
        data = {
            "doctype": "Member",
            "first_name": "Insert",
            "last_name": f"Guard{tag}",
            "email": f"insert.guard.{tag}@example.com",
            "birth_date": "1990-01-01",
            "status": "Active",
        }
        data.update(extra)
        return data

    def test_insert_with_preset_customer_emits_nothing(self):
        customer = self._customer()
        self._record()
        member = frappe.get_doc(self._member_dict(customer=customer)).insert()
        self.assertEqual(member.customer, customer)
        self.assertEqual(self.events, [])
        self.assertEqual(self.jobs, [])

    def test_insert_pending_application_without_customer_emits_nothing(self):
        """The failure path the issue infers: customer creation fails after insert."""
        self._record()
        data = self._member_dict(status="Pending", application_status="Pending")
        # Fault injected at the Customer service (the issue's inferred path): Member.after_insert
        # catches it, msgprints and returns, leaving the Member without a Customer.
        with patch.object(
            CustomerHandlingService,
            "create_customer_for_member",
            side_effect=frappe.ValidationError("Could not find Customer Group: X"),
        ):
            member = frappe.get_doc(data).insert()
        self.assertFalse(member.customer)
        self.assertTrue(member.name)
        self.assertEqual(self.events, [])
        self.assertEqual(self.jobs, [])

    def test_real_status_change_on_existing_member_still_emits(self):
        """Control: the guard must not swallow genuine updates."""
        customer = self._customer()
        member = frappe.get_doc(self._member_dict(customer=customer)).insert()
        self._record()
        member = frappe.get_doc("Member", member.name)
        member.status = "Suspended"
        member.save()
        kinds = [e[0] for e in self.events]
        self.assertIn("membership_status", kinds)
        self.assertEqual(len(self.jobs), 1)
        _, kwargs = self.jobs[0]
        self.assertEqual(kwargs["old_status"], "Active")
        self.assertEqual(kwargs["new_status"], "Suspended")
