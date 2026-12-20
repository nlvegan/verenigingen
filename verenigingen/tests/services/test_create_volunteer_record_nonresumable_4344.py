"""#4344: ``create_volunteer_record`` must let a 1213/1205 escape as itself.

Its outer ``except Exception`` turned any lock error into ``None`` (and its two inner
non-fatal handlers swallowed one raised by the interest-area / availability writes), so the
approval carried on over a transaction the server had already discarded. Rule (#3002,
maintainer): re-raise ``NON_RESUMABLE_DB_ERRORS`` ahead of the broad handler; ordinary errors
keep today's handling.

The fault is injected at the DRIVER (``frappe.db._cursor.execute`` raises
``OperationalError(code)`` for the first statement naming a fragment). Frappe's own dispatch
wraps 1213/1205 into ``QueryDeadlockError`` / ``QueryTimeoutError`` as in production, so every
swallowing layer is live, including ``create_volunteer_from_member``'s own handler (still
swallowing on develop, #3758). Each statement injected is issued by ``create_volunteer_record``
itself, never by the inner function. Members and Volunteers are real rows; the only in-memory
shortcut is ``interested_in_volunteering`` / ``volunteer_interests``, set on the Member doc
object the way the application flow hands them over (the real flow reads them off the doc).
"""

from contextlib import contextmanager
from unittest import mock

import frappe

from verenigingen.services.member.approval.application_helpers import create_volunteer_record
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

DEADLOCK = 1213
LOCK_TIMEOUT = 1205
ORDINARY = 1064  # syntax error: resumable, keeps today's handled path


@contextmanager
def _driver_error_4344(fragment, code, after=None):
    """Raise ``OperationalError(code)`` at the cursor for the first statement naming ``fragment``
    (and, when ``after`` is given, only once a statement naming ``after`` has already run).
    ``state["hits"]`` proves the injected statement really ran."""
    cursor = frappe.db._cursor
    real_execute = cursor.execute
    state = {"hits": 0, "armed": after is None}

    def execute(query, *args, **kwargs):
        text = " ".join((str(query) + " " + str(args)).lower().split())
        if after is not None and after in text:
            state["armed"] = True
        if state["armed"] and fragment in text:
            state["hits"] += 1
            raise frappe.db.OperationalError(code, f"injected {code}")
        return real_execute(query, *args, **kwargs)

    with mock.patch.object(cursor, "execute", execute):
        yield state


class TestCreateVolunteerRecordNonResumable4344(EnhancedTestCase):
    def _member_doc_4344(self, **extra):
        member = frappe.get_doc("Member", self.create_test_member().name)
        member.interested_in_volunteering = 1
        for key, value in extra.items():
            setattr(member, key, value)
        return member

    def _orphan_volunteer_4344(self, member):
        """A real Volunteer carrying the member's email but no member link (the application-form order)."""
        volunteer = frappe.get_doc(
            {
                "doctype": "Volunteer",
                "volunteer_name": member.full_name or member.first_name,
                "email": member.email,
                "start_date": frappe.utils.today(),
                "status": "New",
            }
        )
        volunteer.insert()
        self.track_doc("Volunteer", volunteer.name)
        return volunteer

    def _create_with_fault_4344(self, member, fragment, code, after=None):
        with _driver_error_4344(fragment, code, after) as state:
            try:
                return create_volunteer_record(member)
            finally:
                self.assertGreaterEqual(state["hits"], 1, "the injected statement never ran")

    # -- the outer handler: lookup issued by create_volunteer_record itself --

    def test_deadlock_on_the_lookup_escapes_as_itself(self):
        with self.assertRaises(frappe.QueryDeadlockError):
            self._create_with_fault_4344(self._member_doc_4344(), "from `tabvolunteer`", DEADLOCK)

    def test_lock_timeout_on_the_lookup_escapes_as_itself(self):
        with self.assertRaises(frappe.QueryTimeoutError):
            self._create_with_fault_4344(self._member_doc_4344(), "from `tabvolunteer`", LOCK_TIMEOUT)

    def test_ordinary_error_on_the_lookup_is_still_logged_and_returns_none(self):
        """Control: a 1064 keeps today's handled path (Error Log row, None)."""
        before = frappe.db.count("Error Log", {"method": ["like", "Error creating volunteer record%"]})
        result = self._create_with_fault_4344(self._member_doc_4344(), "from `tabvolunteer`", ORDINARY)
        self.assertIsNone(result)
        after = frappe.db.count("Error Log", {"method": ["like", "Error creating volunteer record%"]})
        self.assertGreater(after, before)

    # -- the relink branch: the Volunteer UPDATE is issued by create_volunteer_record's own save --

    def test_deadlock_on_the_relink_save_escapes_as_itself(self):
        member = self._member_doc_4344()
        self._orphan_volunteer_4344(member)
        with self.assertRaises(frappe.QueryDeadlockError):
            self._create_with_fault_4344(member, "update `tabvolunteer`", DEADLOCK)

    def test_ordinary_error_on_the_relink_save_is_still_swallowed(self):
        """Control with a real orphan row to relink: a 1064 returns None, as today."""
        member = self._member_doc_4344()
        self._orphan_volunteer_4344(member)
        self.assertIsNone(self._create_with_fault_4344(member, "update `tabvolunteer`", ORDINARY))

    # -- the inner non-fatal handlers (the Volunteer is already created and linked) --

    def test_deadlock_in_the_interest_area_write_escapes_as_itself(self):
        member = self._member_doc_4344(volunteer_interests=["events"])
        with self.assertRaises(frappe.QueryDeadlockError):
            self._create_with_fault_4344(member, "insert into `tabvolunteer interest area`", DEADLOCK)

    def test_ordinary_error_in_the_interest_area_write_stays_non_fatal(self):
        """Control: a 1064 there is logged and the created Volunteer is still returned."""
        member = self._member_doc_4344(volunteer_interests=["events"])
        volunteer = self._create_with_fault_4344(
            member, "insert into `tabvolunteer interest area`", ORDINARY
        )
        self.assertIsNotNone(volunteer)
        self.assertTrue(frappe.db.exists("Volunteer", volunteer.name))

    def test_deadlock_in_the_availability_write_escapes_as_itself(self):
        member = self._member_doc_4344(volunteer_experience_level="Beginner")
        # armed only after the Member link write, i.e. for the availability/experience save that follows it
        with self.assertRaises(frappe.QueryDeadlockError):
            self._create_with_fault_4344(
                member, "update `tabvolunteer`", DEADLOCK, after="update `tabmember`"
            )

    def test_ordinary_error_in_the_availability_write_stays_non_fatal(self):
        """Control: a 1064 there is logged and the created Volunteer is still returned."""
        member = self._member_doc_4344(volunteer_experience_level="Beginner")
        volunteer = self._create_with_fault_4344(
            member, "update `tabvolunteer`", ORDINARY, after="update `tabmember`"
        )
        self.assertIsNotNone(volunteer)
        self.assertTrue(frappe.db.exists("Volunteer", volunteer.name))
