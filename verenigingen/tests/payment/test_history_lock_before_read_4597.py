"""#4597: a history write must read the child table AFTER it holds the row lock, and that read
must see COMMITTED data, not the job's older REPEATABLE READ snapshot.

``add_or_update_entry`` took ``SELECT ... FOR UPDATE`` on the owner row and then ``reload()``.
MariaDB runs at REPEATABLE READ, so a plain reload reads the snapshot fixed by the job's FIRST
consistent read (``handle_invoice_submitted`` reads ``Sales Invoice.docstatus`` before it ever
reaches the manager). When another job for the same member committed in between, the lock was
granted but the reload still showed the old rows, and ``update_child_table`` then deleted the other
job's row. ``remove_entry`` / ``update_entry_field`` took no lock and did no reload at all.

Both jobs here are REAL sessions (a thread has its own ``frappe.local`` and DB connection, the
pattern of ``test_mandate_id_one_allocator_4031``) running the REAL manager; nothing is mocked.
Job B fixes its snapshot first, job A then writes and commits, and only then B writes.
"""

import threading

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.member_financial_history_manager import get_payment_history_manager

WAIT = 30


def _entry_4597(invoice):
    return {
        "invoice": invoice,
        "posting_date": frappe.utils.nowdate(),
        "amount": 1.0,
        "outstanding_amount": 0.0,
        "payment_status": "Paid",
        "transaction_type": "Membership Invoice",
    }


def _session_4597(site, body, out, key):
    """Run `body()` on its own connection at REPEATABLE READ (the production default).
    COMMIT is raw SQL on purpose: the sessions must publish rows to each other, and the test's
    `_cleanup_member_4597` deletes them afterwards."""
    try:
        frappe.init(site=site)
        frappe.connect()
        frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 10")
        frappe.db.sql("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        frappe.db.sql("COMMIT")
        out[key] = body()
    except Exception as exc:  # reported to the asserting thread
        out[key + "_error"] = repr(exc)
    finally:
        try:
            frappe.db.sql("ROLLBACK")
        finally:
            frappe.destroy()


class TestHistoryWriteReadsCommittedRows4597(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.site = frappe.local.site
        self.member = self._create_member_4597()
        self.addCleanup(self._cleanup_member_4597, self.member)

    def _create_member_4597(self):
        member = frappe.get_doc(
            {
                "doctype": "Member",
                "first_name": "Lock4597",
                "last_name": f"M{frappe.generate_hash(length=6)}",
                "email": f"lock4597-{frappe.generate_hash(length=8)}@example.invalid",
                "birth_date": "1990-01-01",
            }
        ).insert()
        frappe.db.commit()
        return member.name

    def _cleanup_member_4597(self, name):
        if frappe.db.exists("Member", name):
            frappe.delete_doc("Member", name, force=True)
        frappe.db.commit()

    def _fresh_rows(self):
        """Committed rows, read from a third connection so this thread's own snapshot cannot lie."""
        out = {}

        def body():
            return {
                r[0]
                for r in frappe.db.sql(
                    "SELECT invoice FROM `tabMember Payment History` WHERE parent=%s", (self.member,)
                )
            }

        t = threading.Thread(target=_session_4597, args=(self.site, body, out, "rows"))
        t.start()
        t.join(WAIT)
        self.assertNotIn("rows_error", out, out)
        return out["rows"]

    def _write(self, invoice):
        member = frappe.get_doc("Member", self.member)
        return get_payment_history_manager(member).add_or_update_entry(
            invoice, lambda: _entry_4597(invoice), "invoice"
        )

    def _seed(self, invoice):
        """Committed history row, written by its own session."""
        out = {}

        def body():
            ok = self._write(invoice)
            frappe.db.sql("COMMIT")
            return ok

        t = threading.Thread(target=_session_4597, args=(self.site, body, out, "seed"))
        t.start()
        t.join(WAIT)
        self.assertTrue(out.get("seed"), out)

    def _race(self, job_b, b_reads_first=True):
        """Job A adds INV-A and commits; job B (`job_b`, run on the real manager) has fixed its
        snapshot BEFORE that commit when `b_reads_first`, after it otherwise."""
        out = {}
        b_snapshot, a_done = threading.Event(), threading.Event()

        def snapshot():
            # The first consistent read of a real job (handle_invoice_submitted reads the invoice).
            frappe.db.get_value("Member", self.member, "docstatus")

        def run_a():
            if b_reads_first:
                self.assertTrue(b_snapshot.wait(WAIT))
            ok = self._write("INV-A-4597")
            frappe.db.sql("COMMIT")
            a_done.set()
            return ok

        def run_b():
            if b_reads_first:
                snapshot()
                b_snapshot.set()
            self.assertTrue(a_done.wait(WAIT))
            if not b_reads_first:
                snapshot()
            result = job_b()
            frappe.db.sql("COMMIT")
            return result

        ta = threading.Thread(target=_session_4597, args=(self.site, run_a, out, "a"))
        tb = threading.Thread(target=_session_4597, args=(self.site, run_b, out, "b"))
        ta.start()
        tb.start()
        ta.join(WAIT * 2)
        tb.join(WAIT * 2)
        self.assertEqual({k: v for k, v in out.items() if k.endswith("_error")}, {}, out)
        self.assertTrue(out["a"] and out["b"], out)
        return out

    # -- add_or_update_entry ------------------------------------------------------------

    def test_add_after_a_concurrent_commit_keeps_the_other_jobs_row(self):
        self._race(lambda: self._write("INV-B-4597"))
        self.assertEqual(self._fresh_rows(), {"INV-A-4597", "INV-B-4597"})

    def test_control_sequential_adds_keep_both_rows(self):
        """B's first read comes AFTER A's commit: both rows survive with or without the fix."""
        self._race(lambda: self._write("INV-B-4597"), b_reads_first=False)
        self.assertEqual(self._fresh_rows(), {"INV-A-4597", "INV-B-4597"})

    # -- remove_entry / update_entry_field ---------------------------------------------

    def test_remove_after_a_concurrent_commit_keeps_the_other_jobs_row(self):
        self._seed("INV-OLD-4597")

        def remove_old():
            member = frappe.get_doc("Member", self.member)
            return get_payment_history_manager(member).remove_entry("INV-OLD-4597", "invoice")

        self._race(remove_old)
        self.assertEqual(self._fresh_rows(), {"INV-A-4597"})

    def test_control_remove_sequentially_keeps_the_other_jobs_row(self):
        self._seed("INV-OLD-4597")

        def remove_old():
            member = frappe.get_doc("Member", self.member)
            return get_payment_history_manager(member).remove_entry("INV-OLD-4597", "invoice")

        self._race(remove_old, b_reads_first=False)
        self.assertEqual(self._fresh_rows(), {"INV-A-4597"})

    def test_field_update_after_a_concurrent_commit_keeps_the_other_jobs_row(self):
        self._seed("INV-OLD-4597")

        def pay_old():
            member = frappe.get_doc("Member", self.member)
            return get_payment_history_manager(member).update_entry_field(
                "INV-OLD-4597", {"payment_status": "Unpaid"}, "invoice"
            )

        self._race(pay_old)
        self.assertEqual(self._fresh_rows(), {"INV-OLD-4597", "INV-A-4597"})
        status = frappe.db.get_value(
            "Member Payment History", {"parent": self.member, "invoice": "INV-OLD-4597"}, "payment_status"
        )
        self.assertEqual(status, "Unpaid")
