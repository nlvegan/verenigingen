"""Equal lines in an MT940 file: same day, amount, payer and text (#5011).

Two equal lines in one file are two payments, unless the bank gave both the same reference. The same file
again, or one that overlaps it, creates nothing double. What the file cannot tell is named in the result.
"""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier, Event
from unittest.mock import patch

import frappe
from frappe.utils.background_jobs import execute_job
from rq.timeouts import JobTimeoutException

from verenigingen.e_boekhouden.services import relation_migration_service as service_module
from verenigingen.e_boekhouden.utils import bank_transaction_parser as parser_module
from verenigingen.tests.fixtures import mt940_sample_statements as S
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_mt940_import_integration import MT940BankAccountFixtureMixin
from verenigingen.tests.utils.force_delete import force_delete
from verenigingen.utils.db_advisory_lock import database_lock_name
from verenigingen.verenigingen.doctype.mt940_import import mt940_import as form_module
from verenigingen.verenigingen_payments.utils import mt940_import as M

COMPANY = "_Test Company 2"
PAYER_IBAN = "NL44RABO0123456789"
HEAD = "ABNANL2A\n:20:STATEMENT5011\n:25:NL02ABNA0123456789\n:28C:00011/001\n:60F:C231211EUR1000,00\n"
TAIL = ":62F:C231211EUR1000,00\n-\n"
NO_REFERENCE = "cannot tell"


def line(amount="25,00", bank_reference="", eref="NOTPROVIDED", mark="C"):
    return (
        f":61:2312111211{mark}{amount}NTRFNONREF{bank_reference}\n"
        f":86:/CNTP/{PAYER_IBAN}/RABONL2U/Vaste Gever/Amsterdam/NL//REMI/USTD//Gift/EREF/{eref}/\n"
    )


def statement(*lines, closing="1000,00"):
    return HEAD + "".join(lines) + TAIL.replace("1000,00", closing)


def reads_mandates(query, *_args):
    return "`tabSEPA Mandate`" in str(query)


def import_in_a_session(**kwargs):
    """The import, with the behaviour of MariaDB 10.6 (as in CI): 11.8 has snapshot isolation, and refuses to
    lock any row that another session changed since this one began (#4737)."""
    if frappe.db.sql("SHOW VARIABLES LIKE 'innodb_snapshot_isolation'"):
        frappe.db.sql("SET SESSION innodb_snapshot_isolation = OFF")
        frappe.db.rollback()
    return M.process_mt940_document(**kwargs)


class TestMT940EqualLines(MT940BankAccountFixtureMixin, EnhancedTestCase):
    OWN_ACCOUNT_NAME = "MT940 Equal Lines Test Account"

    def setUp(self):
        super().setUp()
        self.company = COMPANY
        self.bank_account = self._ensure_bank_account()
        # The import path commits mid-transaction (see the mixin), so rows can survive the rollback.
        self._cleanup_bank_transactions()

    def tearDown(self):
        self._cleanup_bank_transactions()
        super().tearDown()

    def _import(self, content, created, skipped, errors=0):
        result = M.process_mt940_document(content, self.bank_account, self.company)
        self.assertTrue(result["success"], result)
        self.assertEqual(
            (result["transactions_created"], result["transactions_skipped"], len(result["errors"])),
            (created, skipped, errors),
            result,
        )
        return result

    def _stored(self, amount=25.0):
        return frappe.get_all(
            "Bank Transaction",
            {"bank_account": self.bank_account, "deposit": amount, "docstatus": ["<", 2]},
            pluck="name",
        )

    def test_two_equal_lines_are_two_payments_and_a_second_upload_adds_nothing(self):
        content = statement(line(), line(), line("40,00"))

        first = self._import(content, created=3, skipped=0)
        self.assertEqual(first["lines_to_check"], [])
        self.assertEqual(len(self._stored()), 2)

        self._import(content, created=0, skipped=3)
        self.assertEqual(len(self._stored()), 2)

    def test_a_file_with_more_equal_lines_than_are_stored_adds_only_the_difference(self):
        """An overlapping file; also the way back for a payment that the import dropped before #5011."""
        self._import(statement(line()), created=1, skipped=0)

        self._import(statement(line(), line(), line()), created=2, skipped=1)

        self.assertEqual(len(self._stored()), 3)

    def test_rows_stored_before_this_change_are_still_recognised(self):
        """The key is in the database of every site, so it may not change."""
        parsed = S.parse_first(statement(line()))
        key = M.get_enhanced_duplicate_hash(parsed, M.extract_sepa_data_enhanced(parsed))[:32]
        self.assertEqual(key, "75b2934952d53dd8d34f072ad04775ff")

    def test_a_line_that_may_be_a_second_payment_is_named(self):
        """A day split over two files, or the same line twice: the file cannot tell."""
        self._import(statement(line()), created=1, skipped=0)

        result = self._import(statement(line(), line("40,00")), created=1, skipped=1)

        self.assertEqual(len(result["lines_to_check"]), 1, result)
        for part in ("2023-12-11", "25.00", "Vaste Gever", NO_REFERENCE):
            self.assertIn(part, result["lines_to_check"][0])
        self.assertIn(result["lines_to_check"][0], result["message"])
        self.assertNotIn(PAYER_IBAN, result["message"])

    def test_a_repeated_line_with_a_reference_of_the_bank_is_not_named(self):
        content = statement(line(bank_reference="//B1"), line(bank_reference="//B2"))
        self._import(content, created=2, skipped=0)

        result = self._import(content, created=0, skipped=2)

        self.assertEqual(result["lines_to_check"], [])
        self.assertEqual(len(result["repeated_lines"]), 2)
        self.assertIn("2 lines were skipped: stored already with the same bank reference", result["message"])

    def test_equal_lines_with_one_reference_of_the_bank_are_one_payment_and_named(self):
        result = self._import(S.DUPLICATE_ENTRIES, created=1, skipped=1)

        self.assertEqual(len(result["lines_to_check"]), 1, result)
        self.assertIn("same bank reference", result["lines_to_check"][0])

    def test_a_cancelled_transaction_is_not_created_again_but_named(self):
        content = statement(line(bank_reference="//B1"), line(), line())
        self._import(content, created=3, skipped=0)
        cancelled = frappe.get_doc("Bank Transaction", self._stored()[0])
        cancelled.cancel()

        result = self._import(content, created=0, skipped=3)

        self.assertEqual(len(self._stored()), 2)
        self.assertTrue([row for row in result["lines_to_check"] if "cancelled" in row], result)

    def test_a_deleted_transaction_is_created_again(self):
        content = statement(line(), line())
        self._import(content, created=2, skipped=0)
        deleted = frappe.get_doc("Bank Transaction", self._stored()[0])
        deleted.cancel()
        deleted.delete()

        self._import(content, created=1, skipped=1)

        self.assertEqual(len(self._stored()), 2)

    def test_an_import_that_failed_halfway_is_completed_by_the_next_one(self):
        content = statement(line(), line(), line("40,00"))
        real, calls = M.insert_and_submit_atomically, []

        def second_fails(doc):
            calls.append(doc)
            if len(calls) == 2:
                raise frappe.ValidationError("second line fails")
            return real(doc)

        # Mock justified: fault injection for one line; the real insert runs for the others
        with patch.object(M, "insert_and_submit_atomically", second_fails):
            self._import(content, created=2, skipped=0, errors=1)
        self.assertEqual(len(self._stored()), 1)

        self._import(content, created=1, skipped=2)
        self.assertEqual(len(self._stored()), 2)

    def test_a_statement_that_is_in_the_file_twice_is_read_once(self):
        """Two downloads joined in one file. Equal down to the opening and closing balance: not new payments."""
        content = statement(line(), line())

        result = self._import(content + content, created=2, skipped=0)

        self.assertEqual(len(self._stored()), 2)
        self.assertIn("STATEMENT5011", result["message"])

    def test_the_unique_reference_key_does_not_stop_the_second_payment(self):
        """#1267: that key is for references a system gave out, not for what a payer typed."""
        self._import(statement(line(eref="EB-2024"), line(eref="EB-2024")), created=2, skipped=0)
        self.assertEqual(len(self._stored()), 2)

    def _directions(self):
        rows = frappe.get_all(
            "Bank Transaction",
            {"bank_account": self.bank_account, "docstatus": 1},
            ["deposit", "withdrawal"],
        )
        return sorted(row.deposit - row.withdrawal for row in rows)

    def test_the_direction_of_every_mark(self):
        """RC takes back a credit, so the money goes out. RD takes back a debit, so it comes in."""
        for mark, expected in (("C", 25.0), ("D", -25.0), ("RC", -25.0), ("RD", 25.0)):
            with self.subTest(mark):
                self._import(statement(line(mark=mark)), created=1, skipped=0)
                self.assertEqual(self._directions(), [expected])
                self._import(statement(line(mark=mark)), created=0, skipped=1)
                self._cleanup_bank_transactions()

    def test_a_payment_and_its_reversal(self):
        self._import(statement(line(), line(mark="RC")), created=2, skipped=0)
        self.assertEqual(self._directions(), [-25.0, 25.0])

    def test_a_reversal_that_was_stored_as_a_deposit_before(self):
        """The old deposit is wrong, but it looks the same as a real one: staff decide."""
        reversal = statement(line(mark="RC", bank_reference="//B1"))
        # What the import stored before: the amount without a look at the mark.
        self._import(statement(line(bank_reference="//B1")), created=1, skipped=0)

        result = self._import(reversal, created=1, skipped=0)

        self.assertEqual(self._directions(), [-25.0, 25.0])
        self.assertEqual(len(result["lines_to_check"]), 1, result)
        self.assertIn("as a deposit", result["lines_to_check"][0])
        self.assertEqual(self._import(reversal, created=0, skipped=1)["lines_to_check"], [])

    def test_overlapping_statements_in_one_file_count_as_two_files_do(self):
        shared = line()
        first = statement(shared, line("40,00"))
        second = statement(shared, line("60,00"), closing="1060,00")

        result = self._import(first + second, created=3, skipped=1)

        self.assertEqual(len(self._stored()), 1)
        self.assertEqual(len([row for row in result["lines_to_check"] if NO_REFERENCE in row]), 1, result)

    def test_the_statement_with_the_most_equal_lines_counts(self):
        first = statement(line())
        second = statement(line(), line(), line(), closing="1050,00")
        self._import(first + second, created=3, skipped=1)
        self.assertEqual(len(self._stored()), 3)

    def test_equal_lines_on_two_pages_of_one_statement_are_two_payments(self):
        first = statement(line()).replace(":62F:", ":62M:")
        second = statement(line(), closing="1025,00").replace(":60F:", ":60M:").replace("/001", "/002")
        self._import(first + second, created=2, skipped=0)

    def test_a_statement_of_another_account_in_the_file_is_refused(self):
        other = statement(line("60,00")).replace("NL02ABNA0123456789", PAYER_IBAN)
        frappe.db.set_value("Bank Account", self.bank_account, "bank_account_no", "NL02ABNA0123456789")
        result = M.process_mt940_document(other + statement(line()), self.bank_account, self.company)
        self.assertFalse(result["success"], result)
        self.assertEqual(self._directions(), [])

    def test_the_unusual_lines_are_not_hidden_by_ordinary_repeats(self):
        repeats = [line(f"{amount},00") for amount in range(100, 125)]
        self._import(statement(*repeats, line(bank_reference="//B1")), created=26, skipped=0)
        cancelled = frappe.get_doc("Bank Transaction", self._stored()[0])
        cancelled.cancel()

        message = self._import(statement(*repeats, line(bank_reference="//B1")), created=0, skipped=26)["message"]

        self.assertIn("cancelled", message)
        self.assertLess(message.index("cancelled"), message.index(NO_REFERENCE))
        self.assertEqual(message.count(NO_REFERENCE), M.MAX_LINES_SHOWN)
        self.assertIn("and 5 more", message)

    def test_a_line_that_the_reader_drops_is_named(self):
        """The mt940 library reads two lines without a transaction type as one."""
        result = self._import(
            statement(line("40,00"), line()).replace("NTRFNONREF", "-1"), created=1, skipped=0
        )
        self.assertIn("2 lines, but 1 could be read", result["message"])

    def _other_connection(self):
        other = frappe.database.get_db(
            socket=frappe.db.socket,
            host=frappe.db.host,
            user=frappe.db.user,
            password=frappe.db.password,
            port=frappe.db.port,
            cur_db_name=frappe.db.cur_db_name,
        )
        other.connect()
        self.addCleanup(other.close)
        return other

    def test_a_second_import_at_the_same_moment_is_refused(self):
        other = self._other_connection()
        name = database_lock_name(M.import_lock_name(self.bank_account))
        self.assertEqual(other.sql("SELECT GET_LOCK(%s, 0)", name)[0][0], 1)

        result = M.process_mt940_document(statement(line()), self.bank_account, self.company)

        self.assertFalse(result["success"], result)
        self.assertIn("Another import", result["message"])
        self.assertEqual(self._directions(), [])

        other.sql("SELECT RELEASE_LOCK(%s)", name)
        self._import(statement(line()), created=1, skipped=0)
        # Held until the rows are visible to the next import.
        self.assertEqual(other.sql("SELECT GET_LOCK(%s, 0)", name)[0][0], 0)
        frappe.db.after_commit.run()
        self.assertEqual(other.sql("SELECT GET_LOCK(%s, 0)", name)[0][0], 1)

    # --- two real sessions ----------------------------------------------------------------
    def _start_import(self, content, bank_account=None):
        """An import in a session of its own, committed as a background job is. Returns a function that waits
        for it and gives the result."""
        pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(pool.shutdown)
        job = pool.submit(
            execute_job,
            site=frappe.local.site,
            method=import_in_a_session,
            event=None,
            job_name="import 5011",
            kwargs={
                "mt940_content": content,
                "bank_account": bank_account or self.bank_account,
                "company": self.company,
            },
            user="Administrator",
        )
        return lambda: job.result(timeout=60)

    def _stored_by_another_session(self, content):
        self.assertEqual(self._start_import(content)()["transactions_created"], 1)
        frappe.db.rollback()  # a new transaction, which sees the row
        (name,) = self._stored(40.0)
        return name

    def _pause_before_the_first_insert(self):
        """(reached, go_on): the first import that comes to an insert waits there, after its read."""
        reached, go_on, real = Event(), Event(), M.insert_and_submit_atomically

        def held(doc):
            if not reached.is_set():
                reached.set()
                go_on.wait(30)
            return real(doc)

        # Mock justified: fixes the order of two sessions; the real insert runs.
        patcher = patch.object(M, "insert_and_submit_atomically", held)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(go_on.set)
        return reached, go_on

    def _do_not_wait_for_locks(self):
        before = frappe.db.sql("SELECT @@innodb_lock_wait_timeout")[0][0]
        frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 1")
        self.addCleanup(frappe.db.sql, f"SET SESSION innodb_lock_wait_timeout = {int(before)}")

    def test_the_same_file_in_two_sessions_is_stored_once(self):
        content = statement(line(), line())
        reached, go_on = self._pause_before_the_first_insert()
        other = self._start_import(content)
        self.assertTrue(reached.wait(30))
        self.assertEqual(self._stored(), [], "premise: this transaction has begun")

        refused = M.process_mt940_document(content, self.bank_account, self.company)
        self.assertIn("Another import", refused["message"])

        go_on.set()
        self.assertEqual(other()["transactions_created"], 2)
        self.assertEqual(self._stored(), [], "premise: an ordinary read does not see the rows")
        self._import(content, created=0, skipped=2)

    def test_two_accounts_at_the_same_moment(self):
        """Each has read what is stored before the other writes."""
        first = self.bank_account
        self.OWN_ACCOUNT_NAME = "MT940 Equal Lines Test Account Two"
        second = self.bank_account = self._ensure_bank_account()
        self._cleanup_bank_transactions()
        self.addCleanup(self._cleanup_bank_transactions)
        self.addCleanup(setattr, self, "bank_account", second)
        self.addCleanup(self._cleanup_bank_transactions)
        self.addCleanup(setattr, self, "bank_account", first)
        both_have_read, real = Barrier(2, timeout=30), M._stored_lines

        def read_together(*args):
            stored = real(*args)
            both_have_read.wait()
            return stored

        # Mock justified: fixes the order of two sessions; the real read runs.
        with patch.object(M, "_stored_lines", read_together):
            running = [self._start_import(statement(line(), line()), account) for account in (first, second)]
            results = [result() for result in running]

        for result in results:
            self.assertEqual((result.get("transactions_created"), result.get("errors")), (2, []), result)

    def test_an_old_transaction_can_be_saved_during_an_import(self):
        old = self._stored_by_another_session(statement(line("40,00")))
        reached, go_on = self._pause_before_the_first_insert()
        running = self._start_import(statement(line()))
        self.assertTrue(reached.wait(30))
        self._do_not_wait_for_locks()

        frappe.db.set_value("Bank Transaction", old, "description", "saved during the import")

        frappe.db.rollback()
        go_on.set()
        self.assertEqual(running()["transactions_created"], 1)

    def test_an_import_does_not_wait_for_an_open_transaction_of_someone_else(self):
        old = self._stored_by_another_session(statement(line("40,00")))
        other = self._other_connection()
        other.sql("UPDATE `tabBank Transaction` SET description = 'open' WHERE name = %s", old)
        self.addCleanup(other.rollback)
        self._do_not_wait_for_locks()

        self._import(statement(line()), created=1, skipped=0)

        other.rollback()

    def test_a_clean_import_does_not_ask_to_check_lines(self):
        self.assertNotIn("check", self._import(statement(line()), created=1, skipped=0)["message"])

    def _import_document(self, content):
        file = frappe.get_doc(
            {"doctype": "File", "file_name": f"{frappe.generate_hash(length=8)}.sta", "content": content, "is_private": 1}
        ).insert()
        document = frappe.get_doc(
            {
                "doctype": "MT940 Import",
                "bank_account": self.bank_account,
                "company": self.company,
                "mt940_file": file.file_url,
            }
        ).insert()
        # The import commits, so these rows survive the rollback.
        self.addCleanup(force_delete, "File", file.name)
        self.addCleanup(force_delete, "MT940 Import", document.name)
        # Runs first: a submitted document cannot be deleted.
        self.addCleanup(frappe.db.set_value, "MT940 Import", document.name, "docstatus", 2)
        document.submit()
        return document

    def test_the_form_says_which_line_failed(self):
        real = M.insert_and_submit_atomically

        def one_fails(doc):
            if doc.deposit == 40:
                raise frappe.ValidationError("this line fails")
            return real(doc)

        # Mock justified: fault injection for one line; the real insert runs for the others
        with patch.object(M, "insert_and_submit_atomically", one_fails):
            document = self._import_document(statement(line(), line("40,00")))

        self.assertEqual(document.import_status, "Completed With Errors")
        self.assertIn("40.00, Vaste Gever: not stored", document.import_summary)
        self.assertIn("this line fails", document.error_log)

    def test_a_deadlock_is_not_one_failed_line(self):
        """It undoes the rows before it, so the import cannot say that they were created."""
        # Mock justified: fault injection of the driver's error
        with patch.object(M, "insert_and_submit_atomically", side_effect=frappe.QueryDeadlockError("1213")):
            result = M.process_mt940_document(statement(line()), self.bank_account, self.company)
        self.assertFalse(result["success"], result)

    def _time_limit(self, owner, name, when=lambda *_args: True):
        """The queue raises its limit once: whoever swallows it, goes on without a limit."""
        real, raised = getattr(owner, name), []

        def limit(*args, **kwargs):
            if not raised and when(*args):
                raised.append(True)
                raise JobTimeoutException("time limit 5011")
            return real(*args, **kwargs)

        # Mock justified: fault injection of the queue's signal
        return patch.object(owner, name, limit)

    def test_a_time_limit_stops_the_import_as_itself(self):
        """Taken for a failed line, the job goes on without a limit; taken for a result, it is reported as done."""
        for where, fault in (
            ("one line", self._time_limit(M, "insert_and_submit_atomically")),
            ("mandates of all lines", self._time_limit(frappe.db, "sql", reads_mandates)),
            ("after the lines", self._time_limit(M, "release_savepoint_if_present")),
            ("the result", self._time_limit(M, "_import_message")),
            ("new payer", self._time_limit(service_module, "validate_and_insert")),
            ("territory of a new payer", self._time_limit(frappe.db, "get_default", lambda key: key == "country")),
            ("account of a new payer", self._time_limit(parser_module, "get_or_create_unknown_bank")),
            ("name on the form", self._time_limit(form_module, "formatdate")),
            ("dates on the form", self._time_limit(form_module, "getdate")),
        ):
            with self.subTest(where), fault, self.assertRaisesRegex(JobTimeoutException, "time limit 5011"):
                payer = line().replace("Vaste Gever", f"Payer {frappe.generate_hash(length=8)}")
                self._import_document(statement(payer.replace(PAYER_IBAN, self.factory.create_test_iban())))
            frappe.db.rollback()
            self._cleanup_bank_transactions()

    def test_a_time_limit_at_a_lookup_or_a_button(self):
        form = frappe.new_doc("MT940 Import")
        file_import = partial(M.import_mt940_file, self.bank_account, "NTAxMQ==")
        mandate = partial(M.find_party_by_iban_or_name, PAYER_IBAN, "", is_incoming=True)
        for where, fault, call in (
            ("mandate", self._time_limit(frappe.db, "sql", reads_mandates), mandate),
            ("dates", self._time_limit(frappe.db, "sql"), form.get_transaction_date_range),
            ("file", self._time_limit(M.base64, "b64decode"), file_import),
            ("company", self._time_limit(frappe.db, "get_value", lambda table, *_: table == "Bank Account"), file_import),
            ("submit", self._time_limit(frappe, "get_doc"), lambda: form_module.submit_import("5011")),
        ):
            with self.subTest(where), fault, self.assertRaises(JobTimeoutException):
                call()

    def test_the_form_lists_the_lines_that_the_summary_only_counts(self):
        content = statement(line(bank_reference="//B1"))
        self.assertEqual(self._import_document(content).import_status, "Completed")
        document = self._import_document(content)
        self.assertEqual(document.import_status, "Completed")
        comments = frappe.get_all(
            "Comment",
            {"reference_doctype": "MT940 Import", "reference_name": document.name, "comment_type": "Comment"},
            pluck="content",
        )
        self.assertEqual(len(comments), 1)
        self.assertIn("2023-12-11, 25.00, Vaste Gever", comments[0])
