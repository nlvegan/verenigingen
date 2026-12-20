"""The shared driver-level fault injector (#4445): each mode fires, or does not fire, as specified.

Every fault here is raised by the real MySQLdb cursor path against real statements on `tabDefaultValue`
(a table no test of this module's subject cares about); the controls run the SAME statement where the
selector must not match and assert it passes through.
"""

import frappe
import MySQLdb

from verenigingen.tests.fixtures.driver_lock_fault import (
    db_fault_below,
    driver_fault,
    is_select_statement,
    is_write_statement,
    persistent_select_fault,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

_NOOP_WRITE = "UPDATE `tabDefaultValue` SET defvalue = defvalue WHERE name = %s"
_READ = "SELECT name FROM `tabDefaultValue` WHERE name = %s"


def _write_in_target_frame_4445(tag="x"):
    return frappe.db.sql(_NOOP_WRITE, tag)


def _write_in_other_frame_4445(tag="x"):
    return frappe.db.sql(_NOOP_WRITE, tag)


def _read_in_target_frame_4445(tag="x"):
    return frappe.db.sql(_READ, tag)


def _insert_marker_4445(name):
    frappe.db.sql(
        "INSERT INTO `tabDefaultValue` (name, parent, parenttype, parentfield, defkey, defvalue) "
        "VALUES (%s, '__Test4445', '__Test4445', 'defaults', 'k4445', 'v')",
        name,
    )


def _marker_exists_4445(name):
    return bool(frappe.db.sql("SELECT name FROM `tabDefaultValue` WHERE name = %s", name))


class TestDriverLockFault4445(EnhancedTestCase):
    # -- (a) frame keyed, once -------------------------------------------------------------------

    def test_frame_mode_fires_a_real_lock_error_only_under_the_named_frame(self):
        with driver_fault(1213, frames={"_write_in_target_frame_4445"}) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                _write_in_target_frame_4445()
        self.assertEqual(len(fired), 1)
        self.assertIn("tabDefaultValue", fired[0])

    def test_frame_mode_control_a_non_matching_frame_passes_through(self):
        with driver_fault(1213, frames={"_write_in_target_frame_4445"}) as fired:
            _write_in_other_frame_4445()
        self.assertEqual(list(fired), [])
        self.assertEqual(fired.matched, [])

    def test_lock_wait_timeout_maps_to_the_timeout_error(self):
        with driver_fault(1205, frames={"_write_in_target_frame_4445"}) as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                _write_in_target_frame_4445()
        self.assertTrue(fired)

    def test_once_mode_lets_the_second_matching_statement_through(self):
        with driver_fault(1213, frames={"_write_in_target_frame_4445"}) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                _write_in_target_frame_4445()
            _write_in_target_frame_4445()  # the fault is spent
        self.assertEqual(len(fired), 1)

    def test_skip_lets_the_first_n_through_and_fires_on_the_next(self):
        with driver_fault(1213, frames={"_write_in_target_frame_4445"}, skip=2) as fired:
            _write_in_target_frame_4445()
            _write_in_target_frame_4445()
            self.assertEqual(list(fired), [], "fired before the skipped statements were used up")
            with self.assertRaises(frappe.QueryDeadlockError):
                _write_in_target_frame_4445()
        self.assertEqual(len(fired), 1)
        self.assertEqual(len(fired.matched), 3)

    def test_write_only_never_fires_on_a_read_and_a_read_fires_without_it(self):
        with driver_fault(1213, frames={"_read_in_target_frame_4445"}, write_only=True) as fired:
            _read_in_target_frame_4445()
        self.assertEqual(list(fired), [])
        with driver_fault(1213, frames={"_read_in_target_frame_4445"}) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                _read_in_target_frame_4445()
        self.assertTrue(fired)

    # -- (b) predicate keyed, persistent ---------------------------------------------------------

    def test_predicate_mode_persistent_fires_on_every_match_and_only_on_matches(self):
        with driver_fault(
            1213, predicate=lambda text, args: "tabDefaultValue" in text and "tag-hit" in str(args), persistent=True
        ) as fired:
            for _ in range(3):
                with self.assertRaises(frappe.QueryDeadlockError):
                    _write_in_other_frame_4445("tag-hit")
            _write_in_other_frame_4445("tag-miss")  # control: same statement, other argument
        self.assertEqual(len(fired), 3)
        self.assertEqual(len(fired.after), 2)

    def test_predicate_mode_without_persistent_fires_once(self):
        with driver_fault(1213, predicate=lambda text, args: is_write_statement(text)) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                _write_in_other_frame_4445()
            _write_in_other_frame_4445()
        self.assertEqual(len(fired), 1)

    def test_match_searches_the_arguments_as_well_as_the_sql(self):
        with driver_fault(1213, match="needle-4445", persistent=True) as fired:
            _write_in_other_frame_4445("haystack")
            with self.assertRaises(frappe.QueryDeadlockError):
                _write_in_other_frame_4445("needle-4445")
        self.assertEqual(len(fired), 1)

    def test_frames_and_predicate_must_both_hold(self):
        with driver_fault(
            1213, frames={"_write_in_target_frame_4445"}, predicate=lambda text, args: "never-4445" in str(args)
        ) as fired:
            _write_in_target_frame_4445("x")
        self.assertEqual(list(fired), [])

    # -- error shape -----------------------------------------------------------------------------

    def test_an_ordinary_code_reaches_the_caller_as_the_driver_error(self):
        with driver_fault(1264, frames={"_write_in_target_frame_4445"}) as fired:
            with self.assertRaises(MySQLdb.OperationalError) as ctx:
                _write_in_target_frame_4445()
        self.assertEqual(ctx.exception.args[0], 1264)
        self.assertTrue(fired)

    def test_error_class_and_message_are_honoured(self):
        with driver_fault(
            1064,
            frames={"_write_in_target_frame_4445"},
            error_class=MySQLdb.ProgrammingError,
            message="injected syntax error 4445",
        ):
            with self.assertRaises(MySQLdb.ProgrammingError) as ctx:
                _write_in_target_frame_4445()
        self.assertEqual(ctx.exception.args, (1064, "injected syntax error 4445"))

    # -- rollback before raise -------------------------------------------------------------------

    def test_a_1213_with_rollback_sql_rolls_the_earlier_write_back(self):
        name = f"k4445-{frappe.generate_hash(length=8)}"
        frappe.db.sql("SAVEPOINT sp_4445_deadlock")
        _insert_marker_4445(name)
        self.assertTrue(_marker_exists_4445(name))
        with driver_fault(
            1213, frames={"_write_in_target_frame_4445"}, rollback_sql="ROLLBACK TO SAVEPOINT sp_4445_deadlock"
        ) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                _write_in_target_frame_4445()
        self.assertTrue(fired)
        self.assertFalse(_marker_exists_4445(name), "a 1213 with rollback_sql must undo the earlier write")

    def test_a_1205_never_rolls_back_even_with_rollback_sql(self):
        name = f"k4445-{frappe.generate_hash(length=8)}"
        frappe.db.sql("SAVEPOINT sp_4445_timeout")
        _insert_marker_4445(name)
        with driver_fault(
            1205, frames={"_write_in_target_frame_4445"}, rollback_sql="ROLLBACK TO SAVEPOINT sp_4445_timeout"
        ) as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                _write_in_target_frame_4445()
        self.assertTrue(fired)
        self.assertTrue(_marker_exists_4445(name), "a 1205 undoes only the failing statement")

    def test_no_rollback_by_default_on_a_1213(self):
        name = f"k4445-{frappe.generate_hash(length=8)}"
        _insert_marker_4445(name)
        with driver_fault(1213, frames={"_write_in_target_frame_4445"}):
            with self.assertRaises(frappe.QueryDeadlockError):
                _write_in_target_frame_4445()
        self.assertTrue(_marker_exists_4445(name))

    # -- information_schema, the record, lifetime ----------------------------------------------------

    def test_information_schema_never_fires_unless_asked(self):
        probe = "SELECT 1 FROM information_schema.TABLES WHERE TABLE_NAME = 'tabDefaultValue' LIMIT 1"
        with driver_fault(1213, predicate=lambda text, args: True, persistent=True) as fired:
            frappe.db.sql(probe)
        self.assertEqual(list(fired), [])
        with driver_fault(
            1213, predicate=lambda text, args: True, persistent=True, include_information_schema=True
        ) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                frappe.db.sql(probe)
        self.assertTrue(fired)

    def test_record_seen_lists_every_statement_including_non_matching_ones(self):
        with driver_fault(1213, frames={"_write_in_target_frame_4445"}, record_seen=True) as fired:
            _write_in_other_frame_4445("seen-4445")
            with self.assertRaises(frappe.QueryDeadlockError):
                _write_in_target_frame_4445("fired-4445")
        self.assertTrue(any("seen-4445" in s for s in fired.seen))
        self.assertTrue(any("fired-4445" in s for s in fired.seen))
        self.assertEqual(len(fired), 1)

    def test_the_driver_is_restored_on_exit_even_after_a_raise(self):
        with driver_fault(1213, predicate=lambda text, args: True, persistent=True):
            with self.assertRaises(frappe.QueryDeadlockError):
                _write_in_other_frame_4445()
        _write_in_other_frame_4445()
        self.assertEqual(_read_in_target_frame_4445("nothing-4445"), ())

    # -- the presets the callers use ---------------------------------------------------------------

    def test_db_fault_below_defaults_to_the_first_write_only(self):
        with db_fault_below({"_read_in_target_frame_4445", "_write_in_target_frame_4445"}) as fired:
            _read_in_target_frame_4445()
            self.assertEqual(list(fired), [])
            with self.assertRaises(frappe.QueryDeadlockError):
                _write_in_target_frame_4445()
            _write_in_target_frame_4445()
        self.assertEqual(len(fired), 1)

    def test_db_fault_below_skip_and_match(self):
        with db_fault_below({"_write_in_target_frame_4445"}, skip=1, match="tabDefaultValue") as fired:
            _write_in_target_frame_4445()
            with self.assertRaises(frappe.QueryDeadlockError):
                _write_in_target_frame_4445()
        self.assertEqual(len(fired), 1)
        with db_fault_below({"_write_in_target_frame_4445"}, match="tabNoSuchTable4445") as fired:
            _write_in_target_frame_4445()
        self.assertEqual(list(fired), [])

    def test_persistent_select_fault_fires_on_every_select_of_the_table_and_not_on_writes(self):
        with persistent_select_fault({"_read_in_target_frame_4445", "_write_in_target_frame_4445"}, "DefaultValue") as fired:
            _write_in_target_frame_4445()  # control: a write under the frame
            for _ in range(2):
                with self.assertRaises(frappe.QueryDeadlockError):
                    _read_in_target_frame_4445()
        self.assertEqual(len(fired), 2)
        self.assertEqual(len(fired.after), 1)

    def test_persistent_select_fault_with_an_ordinary_code_raises_a_programming_error(self):
        with persistent_select_fault({"_read_in_target_frame_4445"}, "DefaultValue", code=1064) as fired:
            with self.assertRaises(MySQLdb.ProgrammingError):
                _read_in_target_frame_4445()
        self.assertTrue(fired)
        # and a different table is left alone
        with persistent_select_fault({"_read_in_target_frame_4445"}, "NoSuchTable4445") as fired:
            _read_in_target_frame_4445()
        self.assertEqual(list(fired), [])

    def test_statement_kind_helpers(self):
        self.assertTrue(is_write_statement("  INSERT INTO x"))
        self.assertFalse(is_write_statement("SELECT 1"))
        self.assertTrue(is_select_statement("select 1"))
        self.assertFalse(is_select_statement("UPDATE x"))
