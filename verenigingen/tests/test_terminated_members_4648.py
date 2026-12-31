"""#4648: a terminated member (Quit, Deceased, Banned) is not dunned and not collected. #5046: a termination
keeps the member's open dues invoices, unless staff tick "Cancel Outstanding Invoices".

Maintainer ruling 2026-12-22: reminders and batches skip terminated members. Its other half (cancel open dues
invoices by default) was replaced on 2026-12-29: keep them all unless the box is ticked.

Every terminated member in this module reached its status through the REAL termination flow
(Membership Termination Request -> approve_request -> execute_termination), never a status write:
a guard refuses direct writes, and a fixture that pins ``status`` is how #1544 went wrong.

Two documented shortcuts, both on rows other than the member's status:
  * the batch tests that need the optimizer's query to reach a terminated member re-activate the
    member's dues schedule (``db.set_value`` on the schedule), because termination cancels it and the
    optimizer would otherwise exclude the row for that reason, hiding the status check under test;
  * the partly-paid invoice is a real Payment Entry for part of the amount.

Run:
    bench --site test_site_15 run-tests --app verenigingen --module verenigingen.tests.test_terminated_members_4648
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
from verenigingen.tests.payment.sepa_batch_loader_test_helpers import free_batch_date_for_create
from verenigingen.tests.support.sepa_test_company import (
    ensure_sepa_payment_terms_template,
    get_eur_test_company,
)
from verenigingen.tests.test_mail_body_escaping_2307 import MailBodyEscapingBase
from verenigingen.verenigingen_payments.utils.sepa_input_validation import SEPAInputValidator

TERMINATIONS_4648 = {
    # Member.status reached -> (termination type, needs the disciplinary paperwork)
    "Quit": ("Administrative", False),
    "Deceased": ("Deceased", False),
    "Banned": ("Expulsion", True),
}


class TerminatedMembersBase4648(MailBodyEscapingBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The shared "SEPA Direct Debit" master is built, and COMMITTED, on first use by the dues-schedule
        # factory. Built there it commits inside a test body while ``own_notification_keys`` is armed (setUp),
        # which that helper rightly fails. Build it here, before any test arms it (merge group, shard 12).
        ensure_sepa_payment_terms_template()
        # Likewise the EUR test company, which every invoice the factory writes resolves (a no-op where built)
        get_eur_test_company()

    def setUp(self):
        super().setUp()
        self.sepa_4648 = SEPATestDataFactory(seed=4648, use_faker=False)

    # ------------------------------------------------------------------ fixtures

    def member_with_dues_invoice_4648(self, prefix, amount=25.0, overdue=True):
        """A member with customer, membership, dues schedule, Active SEPA mandate and one submitted
        unpaid dues invoice linked to the schedule (as the invoice generator writes it)."""
        sepa = self.sepa_4648
        email_addr = f"{prefix.lower()}-4648-{self.token}@example.org"
        member = sepa.create_test_member(
            first_name=prefix, last_name=f"T{self.token}", email=email_addr, birth_date="1990-01-01"
        )
        # Tracked, so the harness's teardown rolls this test's rows back. With nothing tracked it does not, and
        # on a site without a default outgoing mail account (CI) the mail fixture's committing cleanup then made
        # every row of the test permanent: 7 Direct Debit Batches and about 100 members per run of the module.
        self.track_doc("Member", member.name)
        customer = member.customer
        if not customer:
            customer = sepa.create_test_customer(customer_name=f"Customer {member.full_name}").name
            member.db_set("customer", customer)
        frappe.db.set_value("Customer", customer, "member", member.name)
        sepa.create_test_membership(member=member.name)
        schedule = sepa.create_test_membership_dues_schedule(
            member=member.name, payment_terms_template="SEPA Direct Debit"
        )
        mandate = sepa.create_test_sepa_mandate(member=member.name)
        frappe.db.set_value(
            "Member", member.name, {"payment_method": "SEPA Direct Debit", "iban": mandate.iban, "bank_account_name": member.full_name},
        )
        invoice = self.dues_invoice_4648(member, customer, schedule, amount, overdue)
        return frappe._dict(
            member=member.name, email=email_addr, customer=customer, schedule=schedule.name,
            mandate=mandate.name, invoice=invoice.name,
        )

    def dues_invoice_4648(self, member, customer, schedule, amount=25.0, overdue=True, submit=True, **extra):
        return self.sepa_4648.create_test_sales_invoice(
            customer=customer,
            member=member.name,
            membership_dues_schedule_display=schedule.name,
            grand_total=amount,
            status="Overdue" if overdue else "Unpaid",
            due_date=add_days(today(), -20) if overdue else add_days(today(), 10),
            posting_date=add_days(today(), -40) if overdue else today(),
            submit=submit,
            **extra,
        )

    def terminate_4648(self, who, reaches, **flags):
        """Terminate ``who.member`` through the real flow; returns the executed request."""
        termination_type, disciplinary = TERMINATIONS_4648[reaches]
        values = {
            "doctype": "Membership Termination Request",
            "member": who.member,
            "termination_type": termination_type,
            "termination_reason": "Test reason 4648",
            "termination_date": today(),
            **flags,
        }
        if disciplinary:
            values.update(
                disciplinary_documentation="<p>Board resolution 4648</p>",
                secondary_approver="Administrator",
            )
        request = frappe.get_doc(values).insert()
        if disciplinary:
            request.submit_for_approval()
            request.reload()
        request.approve_request("approved", notes="4648")
        request.reload()
        # execute() opens its own savepoint and commits; keep the harness transaction (as the
        # existing termination tests do)
        with patch("frappe.db.begin"), patch("frappe.db.commit"):
            request.execute_termination()
        request.reload()
        self.assertEqual(request.status, "Executed", f"termination did not execute: {request.as_dict()}")
        self.assertEqual(
            frappe.db.get_value("Member", who.member, "status"),
            reaches,
            f"member not terminated; audit trail: "
            f"{[(r.get('action'), r.get('details')) for r in request.as_dict().get('audit_trail', [])]} "
            f"keys={[k for k, v in request.as_dict().items() if isinstance(v, list)]}",
        )
        return request

    def insert_batch_4648(self, values):
        """Insert a Direct Debit Batch and hand it to the harness's cleanup."""
        batch = frappe.get_doc(values).insert()
        self.track_doc("Direct Debit Batch", batch.name)
        return batch

    def audit_4648(self, request):
        request.reload()
        return [(r.action, r.details) for r in request.audit_trail]

    def pay_4648(self, invoice, amount=None):
        """A real Payment Entry against ``invoice`` (all of it, or ``amount``)."""
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        pe = get_payment_entry("Sales Invoice", invoice, party_amount=amount)
        pe.reference_no = f"4648-{frappe.generate_hash(length=6)}"
        pe.reference_date = today()
        pe.insert()
        pe.submit()
        return pe.name

    def mails_to_4648(self, email_addr):
        """Mails queued to ``email_addr`` since ``mark`` (the termination itself mails the member)."""
        return frappe.db.count("Email Queue Recipient", {"recipient": email_addr}) - self._baseline.get(
            email_addr, 0
        )

    def invoice_state_4648(self, invoice):
        return frappe.db.get_value("Sales Invoice", invoice, ["docstatus", "status"], as_dict=True)


class TestReminderSkipsTerminatedMembers4648(TerminatedMembersBase4648):
    """Part 1: no payment-reminder sender mails a member who has quit, died or been banned."""

    def setUp(self):
        super().setUp()
        self.key("payment_reminder_friendly", "Document-Field")
        self.key("payment_reminder_urgent", "Document-Field")

    def terminated_people_4648(self):
        """One Active control and one member per terminated status, all with an open overdue invoice
        that SURVIVES the termination (cancel_outstanding_invoices=0)."""
        people = {"Active": self.member_with_dues_invoice_4648("Ctl")}
        for reaches in TERMINATIONS_4648:
            people[reaches] = self.member_with_dues_invoice_4648(reaches)
            self.terminate_4648(people[reaches], reaches, cancel_outstanding_invoices=0)
            self.assertEqual(
                self.invoice_state_4648(people[reaches].invoice).docstatus,
                1,
                "fixture precondition: the open invoice must survive the termination",
            )
        for who in people.values():
            self.mark(who.email)  # the termination's own mail to the member is not a reminder
        return people

    def test_the_overdue_job_mails_only_the_active_member(self):
        from verenigingen.api.payment_processing import send_overdue_payment_reminders

        people = self.terminated_people_4648()
        for reminder_type in ("Friendly Reminder", "Final Notice"):
            with self.subTest(reminder_type):
                for who in people.values():
                    self.mark(who.email)
                    frappe.cache().delete_keys("email_cooldown:*")
                for who in people.values():
                    send_overdue_payment_reminders(
                        reminder_type=reminder_type,
                        include_payment_link=False,
                        filters={"member": who.member},
                    )
                sent = {k: self.mails_to_4648(w.email) for k, w in people.items()}
                self.assertEqual(sent["Active"], 1, f"control: the Active member must be mailed: {sent}")
                self.assertEqual(
                    {k: v for k, v in sent.items() if k != "Active"},
                    {"Quit": 0, "Deceased": 0, "Banned": 0},
                    f"terminated members must not be dunned: {sent}",
                )

    def test_the_single_sender_skips_each_terminated_status(self):
        from verenigingen.api.payment_processing import ReminderOutcome, send_payment_reminder_email

        people = self.terminated_people_4648()
        info = {"overdue_count": 1, "total_overdue": 25, "days_overdue": 20}
        for reaches in TERMINATIONS_4648:
            with self.subTest(reaches):
                outcome = send_payment_reminder_email(people[reaches].member, payment_info=info)
                self.assertEqual(outcome.status, ReminderOutcome.SKIPPED, repr(outcome))
                self.assertEqual(self.mails_to_4648(people[reaches].email), 0)
        control = send_payment_reminder_email(people["Active"].member, payment_info=info)
        self.assertEqual(control.status, ReminderOutcome.SENT, repr(control))

    def test_the_bulk_action_skips_terminated_members(self):
        from verenigingen.api.payment_processing import execute_bulk_payment_action

        people = self.terminated_people_4648()
        rows = [
            {"member_name": w.member, "overdue_count": 1, "total_overdue": 25, "days_overdue": 20}
            for w in people.values()
        ]
        report = "verenigingen.verenigingen.report.overdue_member_payments.overdue_member_payments.get_data"
        # Mock justified: the report is the action's INPUT list; the senders and the status read are real.
        with patch(report, return_value=rows):
            result = execute_bulk_payment_action("Send Payment Reminders")
        self.assertEqual(result.get("sent"), 1, f"only the Active control is mailed: {result}")
        for reaches in TERMINATIONS_4648:
            self.assertEqual(self.mails_to_4648(people[reaches].email), 0, reaches)
        self.assertEqual(self.mails_to_4648(people["Active"].email), 1)

    def test_the_chapter_board_summary_does_not_list_terminated_members(self):
        from verenigingen.api.payment_processing import send_overdue_payment_reminders

        people = self.terminated_people_4648()
        rows = [
            {"member_name": w.member, "chapter": "Chapter 4648", "overdue_count": 1, "total_overdue": 25,
             "days_overdue": 20}
            for w in people.values()
        ]
        report = "verenigingen.verenigingen.report.overdue_member_payments.overdue_member_payments.get_data"
        chapter_mail = "verenigingen.api.payment_processing.send_chapter_notification"
        # Mock justified: the report is the job's INPUT list and the chapter mail is captured at its
        # boundary to read the list it is handed; the status read and the senders are real.
        with patch(report, return_value=rows), patch(chapter_mail) as captured:
            send_overdue_payment_reminders(send_to_chapters=True, include_payment_link=False)
        self.assertTrue(captured.called, "control: the chapter summary is sent for the Active member")
        listed = {r["member_name"] for r in captured.call_args.kwargs["overdue_members"]}
        self.assertEqual(listed, {people["Active"].member})

    def test_the_payment_plan_overdue_notice_skips_terminated_members(self):
        people = self.terminated_people_4648()
        for who_key in ("Active", *TERMINATIONS_4648):
            who = people[who_key]
            plan = frappe.new_doc("Payment Plan")
            plan.member = who.member
            plan.name = f"PP-4648-{who_key}"
            plan.remaining_balance = 25
            plan.consecutive_missed_payments = 1
            self.mark(who.email)
            plan.send_overdue_notification(1)
            sent = self.mails_to_4648(who.email)
            self.assertEqual(sent, 1 if who_key == "Active" else 0, who_key)

    def test_the_skip_reads_member_status_not_membership_status(self):
        """Termination cancels the member's Membership, so a check keyed on Membership.status would also
        pass the tests above. Shortcut: the Membership row is set Active again (``db.set_value``, a row
        other than the member's status) so only Member.status can explain the skip."""
        from verenigingen.api.payment_processing import ReminderOutcome, send_payment_reminder_email

        who = self.member_with_dues_invoice_4648("MshipActive")
        self.terminate_4648(who, "Quit", cancel_outstanding_invoices=0)
        memberships = frappe.get_all("Membership", filters={"member": who.member}, pluck="name")
        self.assertTrue(memberships)
        for name in memberships:
            frappe.db.set_value("Membership", name, "status", "Active")
        self.mark(who.email)
        info = {"overdue_count": 1, "total_overdue": 25, "days_overdue": 20}
        outcome = send_payment_reminder_email(who.member, payment_info=info)
        self.assertEqual(outcome.status, ReminderOutcome.SKIPPED, repr(outcome))
        self.assertEqual(self.mails_to_4648(who.email), 0)

    def test_a_suspended_member_is_still_reminded(self):
        """Control for the predicate's width: Suspended is not terminated."""
        from verenigingen.api.payment_processing import ReminderOutcome, send_payment_reminder_email

        who = self.member_with_dues_invoice_4648("Susp")
        frappe.get_doc("Member", who.member).suspend_member("4648 control", suspend_user=False, suspend_teams=False)
        self.assertEqual(frappe.db.get_value("Member", who.member, "status"), "Suspended")
        info = {"overdue_count": 1, "total_overdue": 25, "days_overdue": 20}
        self.assertEqual(
            send_payment_reminder_email(who.member, payment_info=info).status, ReminderOutcome.SENT
        )


class TestBatchesSkipTerminatedMembers4648(TerminatedMembersBase4648):
    """Part 2: every direct-debit loader leaves out a member who has quit, died or been banned."""

    def terminated_people_4648(self, overdue=True):
        people = {"Active": self.member_with_dues_invoice_4648("Ctl", overdue=overdue)}
        for reaches in TERMINATIONS_4648:
            people[reaches] = self.member_with_dues_invoice_4648(reaches, overdue=overdue)
            self.terminate_4648(
                people[reaches], reaches, cancel_outstanding_invoices=0, cancel_sepa_mandates=0
            )
            # Shortcut (module docstring): termination cancelled the schedule; the optimizer joins on
            # an Active schedule, which would hide the member-status check this test is about.
            frappe.db.set_value("Membership Dues Schedule", people[reaches].schedule, "status", "Active")
        return people

    def assert_only_active_offered_4648(self, people, offered, where):
        self.assertIn(people["Active"].invoice, offered, f"{where}: control, the Active member's invoice")
        for reaches in TERMINATIONS_4648:
            self.assertNotIn(people[reaches].invoice, offered, f"{where}: {reaches} must not be offered")

    def test_optimizer_eligibility_query(self):
        from verenigingen.verenigingen_payments.api import dd_batch_optimizer as opt

        people = self.terminated_people_4648()
        offered = {r["invoice"] for r in opt.get_eligible_invoices_for_batching()}
        self.assert_only_active_offered_4648(people, offered, "get_eligible_invoices_for_batching")

    def test_optimizer_billing_gate(self):
        """The row is otherwise valid (membership, Active membership status, an Active mandate), so only
        the member status can refuse it; the Active control proves the row passes."""
        from verenigingen.verenigingen_payments.api import dd_batch_optimizer as opt

        people = self.terminated_people_4648()

        def row(who, member_status):
            return {
                "member": who.member,
                "member_status": member_status,
                "invoice": who.invoice,
                "membership": frappe.db.get_value("Membership", {"member": who.member}, "name"),
                "membership_status": "Active",
                "payment_method": "SEPA Direct Debit",
            }

        self.assertTrue(opt.validate_member_eligibility_for_billing(row(people["Active"], "Active")))
        for reaches in TERMINATIONS_4648:
            self.assertFalse(
                opt.validate_member_eligibility_for_billing(row(people[reaches], reaches)), reaches
            )
            self.assertTrue(
                opt.validate_member_eligibility_for_billing(row(people[reaches], "Active")),
                f"control: the {reaches} member's row passes every other check",
            )

    def test_optimizer_pending_invoice_report_names_terminated_members(self):
        from verenigingen.verenigingen_payments.api import dd_batch_optimizer as opt

        people = self.terminated_people_4648()
        report = opt.validate_all_pending_invoices()
        flagged = {r["invoice"] for r in report["terminated_members"]}
        for reaches in TERMINATIONS_4648:
            self.assertIn(people[reaches].invoice, flagged, reaches)
        self.assertNotIn(people["Active"].invoice, flagged)

    def test_suspended_stays_out_of_the_optimizer(self):
        """The ruling does not change Suspended: the optimizer keeps excluding it."""
        from verenigingen.verenigingen_payments.api import dd_batch_optimizer as opt

        who = self.member_with_dues_invoice_4648("Susp")
        frappe.get_doc("Member", who.member).suspend_member("4648 control", suspend_user=False, suspend_teams=False)
        self.assertEqual(frappe.db.get_value("Member", who.member, "status"), "Suspended")
        frappe.db.set_value("Membership Dues Schedule", who.schedule, "status", "Active")
        offered = {r["invoice"] for r in opt.get_eligible_invoices_for_batching()}
        self.assertNotIn(who.invoice, offered)

    def test_api_eligible_invoices_loader(self):
        from verenigingen.verenigingen_payments.api.dd_batch_api import get_eligible_invoices

        people = self.terminated_people_4648()
        result = get_eligible_invoices({"due_date": add_days(today(), 1)})
        rows = result["invoices"] if isinstance(result, dict) and "invoices" in result else result
        offered = {r["name"] for r in rows}
        self.assert_only_active_offered_4648(people, offered, "dd_batch_api.get_eligible_invoices")

    def test_monthly_collection_loader(self):
        from verenigingen.verenigingen_payments.utils.sepa_mandate_service import SEPAMandateService

        people = self.terminated_people_4648()
        rows = SEPAMandateService().get_sepa_invoices_with_mandates(add_days(today(), 1), lookback_days=90)
        self.assert_only_active_offered_4648(people, {r["name"] for r in rows}, "get_sepa_invoices_with_mandates")

    def test_batch_form_invoice_picker(self):
        from verenigingen.verenigingen_payments.api.sepa_batch_ui import load_unpaid_invoices

        people = self.terminated_people_4648()
        rows = load_unpaid_invoices(date_range="all", limit=None)
        self.assert_only_active_offered_4648(people, {r["invoice"] for r in rows}, "load_unpaid_invoices")

    def test_both_invoice_pickers_with_a_partly_paid_invoice(self):
        """Since #4741 the rest of a partly paid invoice is collectable, so the exclusion must know it too."""
        from verenigingen.verenigingen_payments.api import sepa_batch_ui, sepa_batch_ui_secure

        people = self.terminated_people_4648(overdue=False)  # an overdue one stays "Overdue" when partly paid
        for who in people.values():
            self.pay_4648(who.invoice, 10)
            self.assertEqual(frappe.db.get_value("Sales Invoice", who.invoice, "status"), "Partly Paid")
        for picker in (sepa_batch_ui.load_unpaid_invoices, sepa_batch_ui_secure.load_unpaid_invoices_secure):
            with self.subTest(picker.__name__):
                answer = picker(date_range="all", limit=None)
                rows = answer if isinstance(answer, list) else answer.get("data") or answer["invoices"]
                rows = rows if isinstance(rows, list) else rows["invoices"]
                self.assert_only_active_offered_4648(people, {r["invoice"] for r in rows}, picker.__name__)

    def test_failed_collection_retry_does_not_collect_from_a_terminated_member(self):
        from verenigingen.verenigingen_payments.utils.payment_retry import execute_payment_retry

        people = self.terminated_people_4648()
        who = people["Banned"]
        invoice_batches = lambda: frappe.db.count("Direct Debit Batch Invoice", {"invoice": who.invoice})  # noqa: E731
        retry = frappe.get_doc(
            {
                "doctype": "SEPA Payment Retry",
                "invoice": who.invoice,
                "member": who.member,
                "membership": frappe.db.get_value("Membership", {"member": who.member}, "name"),
                "original_amount": 25,
                "retry_count": 1,
                "status": "Scheduled",
                "next_retry_date": add_days(today(), -1),
            }
        ).insert()
        before = invoice_batches()
        # Mock justified: the retry commits per record; this module must never commit (it would leave its
        # members, invoices and mandates in the database for every later test), so the harness keeps the
        # transaction and the class-level rollback removes the fixtures.
        with patch("frappe.db.commit"):
            result = execute_payment_retry(retry_record=retry.name)
        self.assertEqual(invoice_batches(), before, "a retry must not put a terminated member in a batch")
        self.assertEqual(frappe.db.get_value("SEPA Payment Retry", retry.name, "status"), "Failed")
        # "Retry Now" shows what this returns: a refusal must not read as a retry (#4659), whatever
        # the other branches of this function return
        self.assertIsInstance(result, dict, "the form is told nothing about what happened")
        self.assertIs(result["success"], False)
        self.assertEqual(result["error"]["code"], "RETRY_MEMBER_TERMINATED")

    def retry_for_member_4648(self, who, **values):
        return frappe.get_doc(
            {
                "doctype": "SEPA Payment Retry",
                "invoice": who.invoice,
                "member": who.member,
                "membership": frappe.db.get_value("Membership", {"member": who.member}, "name"),
                "original_amount": 25,
                "retry_count": 1,
                "status": "Scheduled",
                "next_retry_date": add_days(today(), -1),
                **values,
            }
        ).insert()

    def test_only_a_retry_that_could_still_collect_is_refused_and_rewritten(self):
        """Open (Pending: waiting to be scheduled; Scheduled: the sweep takes it; Error: can be re-armed) become
        Failed. A finished retry (Retried: submitted; Failed; Escalated; Resolved: paid) keeps its status and gets
        no comment. Every status is a non-success and collects nothing. ``status`` and ``last_retry_date`` are
        written directly (shortcut) to put one retry into each state; the member is terminated through the real flow."""
        from verenigingen.verenigingen_payments.utils.payment_retry import execute_payment_retry

        who = self.member_with_dues_invoice_4648("Done")
        self.terminate_4648(who, "Quit", cancel_outstanding_invoices=0, cancel_sepa_mandates=0)
        retry = self.retry_for_member_4648(who)
        comments = lambda: frappe.db.count(  # noqa: E731
            "Comment", {"reference_doctype": "SEPA Payment Retry", "reference_name": retry.name}
        )
        batches = lambda: frappe.db.count("Direct Debit Batch Invoice", {"invoice": who.invoice})  # noqa: E731
        expected = {"Pending": "Failed", "Scheduled": "Failed", "Error": "Failed"}
        for status in ("Pending", "Scheduled", "Error", "Retried", "Failed", "Escalated", "Resolved"):
            with self.subTest(status=status):
                retry.db_set({"status": status, "last_retry_date": None})
                before_comments, before_batches = comments(), batches()
                with patch("frappe.db.commit"):
                    result = execute_payment_retry(retry_record=retry.name)
                self.assertIs(result["success"], False)
                self.assertEqual(result["error"]["code"], "RETRY_MEMBER_TERMINATED")
                self.assertEqual(frappe.db.get_value("SEPA Payment Retry", retry.name, "status"), expected.get(status, status))
                self.assertEqual(comments() - before_comments, 1 if status in expected else 0)
                self.assertEqual(batches(), before_batches)

    def test_a_terminated_members_retry_that_is_not_due_yet_is_refused_too(self):
        """The refusal comes before the not-due return: a future date must not leave it Scheduled."""
        from verenigingen.verenigingen_payments.utils.payment_retry import execute_payment_retry

        who = self.member_with_dues_invoice_4648("Later")
        self.terminate_4648(who, "Quit", cancel_outstanding_invoices=0, cancel_sepa_mandates=0)
        retry = self.retry_for_member_4648(who, next_retry_date=add_days(today(), 3))
        with patch("frappe.db.commit"):
            result = execute_payment_retry(retry_record=retry.name)
        self.assertEqual(result["error"]["code"], "RETRY_MEMBER_TERMINATED")
        self.assertEqual(frappe.db.get_value("SEPA Payment Retry", retry.name, "status"), "Failed")

    def test_control_an_active_members_retry_that_is_not_due_stays_scheduled(self):
        from verenigingen.verenigingen_payments.utils.payment_retry import execute_payment_retry

        who = self.member_with_dues_invoice_4648("Active")
        retry = self.retry_for_member_4648(who, next_retry_date=add_days(today(), 3))
        with patch("frappe.db.commit"):
            execute_payment_retry(retry_record=retry.name)
        self.assertEqual(frappe.db.get_value("SEPA Payment Retry", retry.name, "status"), "Scheduled")
        self.assertEqual(frappe.db.count("Direct Debit Batch Invoice", {"invoice": who.invoice}), 0)

    def test_an_unexpected_failure_of_a_retry_is_reported_as_a_failure(self):
        """Control for the refusal above, and the reason it may return a value: once one path of
        ``execute_payment_retry`` returns a result, the handler that used to fall off the end would answer
        "nothing" for a retry that errored, and Retry Now would show that as no news. An ACTIVE member, so the
        terminated-member refusal is not what answers."""
        from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
            DirectDebitBatch,
        )
        from verenigingen.verenigingen_payments.utils.payment_retry import execute_payment_retry

        self.expectErrorLog("Payment retry failed")
        who = self.member_with_dues_invoice_4648("Retry")
        retry = frappe.get_doc(
            {
                "doctype": "SEPA Payment Retry",
                "invoice": who.invoice,
                "member": who.member,
                "membership": frappe.db.get_value("Membership", {"member": who.member}, "name"),
                "original_amount": 25,
                "retry_count": 1,
                "status": "Scheduled",
                "next_retry_date": add_days(today(), -1),
            }
        ).insert()
        # Fault injected at the batch's own validate, the step a real retry reaches after the mandate and
        # sequence type are resolved; commit patched out for the reason given in the test above.
        with patch("frappe.db.commit"), patch.object(
            DirectDebitBatch, "validate", side_effect=frappe.ValidationError("refused")
        ):
            result = execute_payment_retry(retry_record=retry.name)
        self.assertEqual(frappe.db.get_value("SEPA Payment Retry", retry.name, "status"), "Error")
        self.assertIsInstance(result, dict, "the form is told nothing about what happened")
        self.assertIs(result["success"], False)
        self.assertEqual(result["error"]["code"], "RETRY_ERROR_NO_BATCH")


class TestTerminationCancelsOpenDuesInvoices4648(TerminatedMembersBase4648):
    """Part 3: termination keeps the member's OPEN DUES invoices by default (#5046). With the box ticked it
    cancels them, and leaves alone what is paid, partly paid, in a Direct Debit Batch or not dues, saying why."""

    def extra_dues_invoice_4648(self, who, amount=30.0):
        member = frappe.get_doc("Member", who.member)
        schedule = frappe.get_doc("Membership Dues Schedule", who.schedule)
        return self.dues_invoice_4648(member, who.customer, schedule, amount).name

    def test_the_request_defaults_to_keeping_open_invoices(self):
        self.assertEqual(frappe.new_doc("Membership Termination Request").cancel_outstanding_invoices, 0)

    def test_the_shipped_json_carries_the_default(self):
        """A site reads the default from its database copy of the DocType until reload-doctype / migrate, so
        the test above cannot see the JSON; a fresh install (CI) takes it from this file."""
        import json

        path = frappe.get_app_path(
            "verenigingen",
            "verenigingen",
            "doctype",
            "membership_termination_request",
            "membership_termination_request.json",
        )
        with open(path) as handle:
            field = next(f for f in json.load(handle)["fields"] if f["fieldname"] == "cancel_outstanding_invoices")
        self.assertEqual(field.get("default"), "0")

    def test_a_default_termination_keeps_the_open_dues_invoice_for_every_terminated_status(self):
        for reaches in TERMINATIONS_4648:
            with self.subTest(reaches):
                who = self.member_with_dues_invoice_4648(reaches)
                request = self.terminate_4648(who, reaches)  # request defaults, no flag passed
                self.assertEqual(self.invoice_state_4648(who.invoice).docstatus, 1, self.audit_4648(request))
                self.assertEqual(request.outstanding_invoices_cancelled, 0)
                self.assertFalse([d for _a, d in self.audit_4648(request) if "outstanding invoice" in d and "Cancelled" in d])

    def test_a_ticked_box_cancels_the_open_dues_invoice_for_every_terminated_status(self):
        for reaches in TERMINATIONS_4648:
            with self.subTest(reaches):
                who = self.member_with_dues_invoice_4648(reaches)
                request = self.terminate_4648(who, reaches, cancel_outstanding_invoices=1)
                self.assertEqual(self.invoice_state_4648(who.invoice).docstatus, 2, self.audit_4648(request))
                self.assertEqual(request.outstanding_invoices_cancelled, 1)

    def test_a_termination_without_a_request_keeps_open_invoices(self):
        """There is no box to read here, so the default of the box counts."""
        from verenigingen.api.termination_api import execute_safe_termination

        who = self.member_with_dues_invoice_4648("Safe")
        with patch("frappe.db.begin"), patch("frappe.db.commit"):
            result = execute_safe_termination(who.member, "Administrative")
        self.assertEqual(frappe.db.get_value("Member", who.member, "status"), "Quit", result)
        self.assertEqual(self.invoice_state_4648(who.invoice).docstatus, 1, result)

    def test_execute_safe_termination_follows_the_box_of_its_request(self):
        from verenigingen.api.termination_api import execute_safe_termination

        for ticked, docstatus in ((1, 2), (0, 1)):
            with self.subTest(ticked=ticked):
                who = self.member_with_dues_invoice_4648(f"SafeBox{ticked}")
                request = frappe.get_doc(
                    {
                        "doctype": "Membership Termination Request",
                        "member": who.member,
                        "termination_type": "Administrative",
                        "termination_reason": "Test reason 4648",
                        "termination_date": today(),
                        "cancel_outstanding_invoices": ticked,
                    }
                ).insert()
                with patch("frappe.db.begin"), patch("frappe.db.commit"):
                    execute_safe_termination(who.member, "Administrative", request_name=request.name)
                self.assertEqual(frappe.db.get_value("Member", who.member, "status"), "Quit")
                self.assertEqual(self.invoice_state_4648(who.invoice).docstatus, docstatus)

    def test_a_mijnrood_sync_termination_keeps_open_invoices(self):
        """The sync creates, approves and executes the request by itself: nobody can tick the box."""
        from verenigingen.mijnrood_sync.services.event_application import termination_sync_service as sync

        for termination_type, status in (("Voluntary", "Quit"), ("Deceased", "Deceased")):
            with self.subTest(termination_type):
                who = self.member_with_dues_invoice_4648(f"Sync{status}")
                event = frappe._dict(name=f"EVT-{who.member}", linked_member=who.member)
                change = {"field": "current_membership_status_id", "old": 9101, "new": 9102}
                # Mock justified: which MijnRood status means what is site configuration; request and execution are real.
                with (
                    patch.object(sync, "get_active_status_ids", return_value={9101}),
                    patch.object(sync, "get_terminated_status_ids", return_value={9102}),
                    patch.object(sync, "get_termination_type_map", return_value={9102: termination_type}),
                    patch("frappe.db.begin"),
                    patch("frappe.db.commit"),
                ):
                    result = sync.get_termination_sync_service()._check_and_handle_termination(
                        event, old_data={}, new_data={"id": f"MR-{who.member}"}, changed_fields=[change]
                    )
                self.assertTrue(result["success"], result)
                self.assertEqual(frappe.db.get_value("Member", who.member, "status"), status)
                self.assertEqual(self.invoice_state_4648(who.invoice).docstatus, 1, result)

    def execute_only_request_4648(self, who):
        """Execute the one request ``who.member`` has, as staff do from its form."""
        request = frappe.get_doc("Membership Termination Request", {"member": who.member})
        with patch("frappe.db.begin"), patch("frappe.db.commit"):
            request.execute_termination()
        request.reload()
        self.assertEqual(request.status, "Executed", self.audit_4648(request))

    def test_a_request_of_the_csv_import_keeps_open_invoices(self):
        who = self.member_with_dues_invoice_4648("Csv")
        # Shortcut: a new member may not quit in the first year; the import does not lift that rule
        frappe.db.set_value("Membership", {"member": who.member}, "commitment_end_date", add_days(today(), -1))
        frappe.new_doc("Mijnrood CSV Import")._create_termination_record(
            frappe.get_doc("Member", who.member),
            {"membership_type": "opgezegd", "member_since": None, "termination_reason": "Opgezegd"},
        )
        self.execute_only_request_4648(who)
        self.assertEqual(self.invoice_state_4648(who.invoice).docstatus, 1)

    def test_a_disciplinary_request_of_the_dialog_keeps_open_invoices(self):
        from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request import (
            initiate_disciplinary_termination,
        )

        who = self.member_with_dues_invoice_4648("Disc")
        result = initiate_disciplinary_termination(
            who.member, "Test reason 4648", evidence="Board resolution", termination_type="Expulsion",
            secondary_approver="Administrator",
        )
        self.assertTrue(result["success"], result)
        request = frappe.get_doc("Membership Termination Request", result["request_id"])
        request.submit_for_approval()
        request.reload()
        request.approve_request("approved", notes="4648")
        self.execute_only_request_4648(who)
        self.assertEqual(frappe.db.get_value("Member", who.member, "status"), "Banned")
        self.assertEqual(self.invoice_state_4648(who.invoice).docstatus, 1)

    def test_only_open_dues_invoices_are_cancelled_and_the_rest_say_why(self):
        who = self.member_with_dues_invoice_4648("Mixed")
        member = frappe.get_doc("Member", who.member)
        paid = self.extra_dues_invoice_4648(who, 31)
        self.pay_4648(paid)
        partly = self.extra_dues_invoice_4648(who, 32)
        self.pay_4648(partly, amount=10)
        in_batch = self.extra_dues_invoice_4648(who, 33)
        batch = self.insert_batch_4648(
            {
                "doctype": "Direct Debit Batch",
                "batch_date": add_days(today(), 5),
                "batch_description": f"Test Batch 4648 {self.token}",
                "currency": "EUR",
                "status": "Draft",
                "batch_type": "CORE",
                "sequence_type": "FRST",
                "total_amount": 33,
                "entry_count": 1,
                "invoices": [
                    {
                        "invoice": in_batch,
                        "membership": frappe.db.get_value("Membership", {"member": who.member}, "name"),
                        "member": who.member,
                        "member_name": member.full_name,
                        "amount": 33,
                        "currency": "EUR",
                        "iban": frappe.db.get_value("SEPA Mandate", who.mandate, "iban"),
                        "mandate_reference": frappe.db.get_value("SEPA Mandate", who.mandate, "mandate_id"),
                        "status": "Pending",
                        "sequence_type": "FRST",
                    }
                ],
            }
        )
        donation = self.sepa_4648.create_test_sales_invoice(
            customer=who.customer, member=who.member, grand_total=12, status="Unpaid", submit=True
        ).name
        self.assertTrue(frappe.db.get_value("Sales Invoice", donation, "docstatus") == 1)
        self.assertFalse(frappe.db.get_value("Sales Invoice", donation, "membership_dues_schedule_display"))
        # ERPNext labels a past-due partly paid invoice "Overdue", so the status cannot be the fixture check
        self.assertEqual(
            frappe.db.get_value("Sales Invoice", partly, "outstanding_amount"), 22, "fixture: really partly paid"
        )
        self.assertEqual(self.invoice_state_4648(paid).status, "Paid", "fixture: really paid")

        request = self.terminate_4648(who, "Quit", cancel_outstanding_invoices=1)

        self.assertEqual(self.invoice_state_4648(who.invoice).docstatus, 2, "the open dues invoice goes")
        trail = [d for _a, d in self.audit_4648(request)]
        expected = {
            partly: "partly paid",
            in_batch: "it is in an open Direct Debit Batch; remove it from the batch if the batch is still a "
            "draft, then cancel it by hand",
            donation: "not a membership dues invoice",
        }
        for name, why in expected.items():
            self.assertEqual(self.invoice_state_4648(name).docstatus, 1, f"{name} must be left alone")
            self.assertIn(f"Left invoice {name} untouched: {why}", trail)
        self.assertEqual(self.invoice_state_4648(paid).status, "Paid", "a paid invoice is not touched")

    def test_an_invoice_that_cannot_be_cancelled_does_not_fail_the_termination(self):
        who = self.member_with_dues_invoice_4648("Fault")
        second = self.extra_dues_invoice_4648(who, 34)
        real_cancel = frappe.model.document.Document.cancel

        def cancel_or_fail(doc, *args, **kwargs):
            result = real_cancel(doc, *args, **kwargs)
            if doc.doctype == "Sales Invoice" and doc.name == who.invoice:
                # fails AFTER the cancel wrote: only a rollback to the savepoint puts the invoice back
                frappe.throw("4648 injected: the cancel failed after writing")
            return result

        # Mock justified: fault injection at the one boundary the failure comes from (ERPNext's cancel).
        with patch.object(frappe.model.document.Document, "cancel", cancel_or_fail):
            request = self.terminate_4648(who, "Quit", cancel_outstanding_invoices=1)

        self.assertEqual(
            self.invoice_state_4648(who.invoice).docstatus, 1, "the half-cancelled invoice is rolled back"
        )
        self.assertFalse(
            frappe.db.exists("GL Entry", {"voucher_no": who.invoice, "is_cancelled": 1}),
            "no half-reversed ledger rows may survive",
        )
        self.assertEqual(self.invoice_state_4648(second).docstatus, 2, "the next invoice is still cancelled")
        self.assertIn(who.invoice, " ".join(d for _a, d in self.audit_4648(request)))


class TestPaymentFailureNoticesSkipTerminatedMembers4648(TerminatedMembersBase4648):
    """The two mails a failed collection sends the debtor ("retry scheduled / failed", and the final
    "payment failed" notice) are dunning too: a collection submitted before the termination can bounce
    after it."""

    def setUp(self):
        super().setUp()
        self.key("payment_failure_final", "Document-Field")

    def retry_record_4648(self, who, status):
        return frappe.get_doc(
            {
                "doctype": "SEPA Payment Retry",
                "invoice": who.invoice,
                "member": who.member,
                "original_amount": 25,
                "retry_count": 3,
                "status": status,
                "next_retry_date": add_days(today(), 3),
            }
        ).insert()

    def people_4648(self):
        people = {"Active": self.member_with_dues_invoice_4648("Ctl")}
        for reaches in TERMINATIONS_4648:
            people[reaches] = self.member_with_dues_invoice_4648(reaches)
            self.terminate_4648(
                people[reaches], reaches, cancel_outstanding_invoices=0, cancel_sepa_mandates=0
            )
        for who in people.values():
            self.mark(who.email)
        return people

    def test_the_final_failure_notice_skips_terminated_members(self):
        from verenigingen.verenigingen_payments.utils.payment_retry import PaymentRetryManager

        people = self.people_4648()
        for key, who in people.items():
            PaymentRetryManager().send_member_exhaustion_notification(self.retry_record_4648(who, "Failed"))
            self.assertEqual(self.mails_to_4648(who.email), 1 if key == "Active" else 0, key)

    def test_the_retry_scheduled_and_failed_notices_skip_terminated_members(self):
        from verenigingen.verenigingen_payments.utils.sepa_notifications import (
            SEPAMandateNotificationManager,
        )

        people = self.people_4648()
        for status in ("Scheduled", "Failed"):
            for key, who in people.items():
                record = self.retry_record_4648(who, status)
                self.mark(who.email)
                SEPAMandateNotificationManager().send_payment_retry_notification(record)
                self.assertEqual(self.mails_to_4648(who.email), 1 if key == "Active" else 0, f"{status} {key}")


class TestRound2SharedCustomerAndOutcomes4648(TerminatedMembersBase4648):
    """Review R7 of 8538b022d: who OWNS the dues decides what a termination may cancel."""

    def shared_customer_pair_4648(self):
        """M (to be terminated) and O (stays Active) with ONE shared Customer, each with a real dues schedule.
        ``Member.customer`` is not unique, so this is a state the app allows."""
        m = self.member_with_dues_invoice_4648("OwnerM")
        o = self.member_with_dues_invoice_4648("OwnerO")
        return m, o

    def invoice_on_customer_4648(self, owner, customer, **extra):
        member = frappe.get_doc("Member", owner.member)
        schedule = frappe.get_doc("Membership Dues Schedule", owner.schedule)
        return self.dues_invoice_4648(member, customer, schedule, 26, **extra).name

    def test_another_members_dues_on_a_shared_customer_survive(self):
        m, o = self.shared_customer_pair_4648()
        foreign = self.invoice_on_customer_4648(o, m.customer)
        foreign_paid_by_m = self.invoice_on_customer_4648(o, m.customer, custom_paying_for_member=m.member)
        mine_paid_by_o = self.invoice_on_customer_4648(m, m.customer, custom_paying_for_member=o.member)

        request = self.terminate_4648(m, "Quit", cancel_outstanding_invoices=1)

        trail = [d for _a, d in self.audit_4648(request)]
        self.assertEqual(self.invoice_state_4648(m.invoice).docstatus, 2, "control: M's own dues are cancelled")
        self.assertEqual(self.invoice_state_4648(mine_paid_by_o).docstatus, 2, "M's dues paid by O are M's")
        for name in (foreign, foreign_paid_by_m):
            self.assertEqual(self.invoice_state_4648(name).docstatus, 1, f"{name} is O's dues")
            self.assertIn(
                f"Left invoice {name} untouched: dues of {o.member}, not of {m.member}", " | ".join(trail)
            )
        self.assertEqual(self.invoice_state_4648(o.invoice).docstatus, 1, "O's own invoice is on O's customer")

    def test_an_invoice_with_no_schedule_falls_back_to_its_member_and_otherwise_stays(self):
        """Probe shortcut: the owner fields are written with ``db.set_value`` to build each shape."""
        m, o = self.shared_customer_pair_4648()
        cover = {"custom_coverage_start_date": today()}
        shapes = {}
        for key, member_value in (("mine", m.member), ("theirs", o.member), ("nobody", None)):
            name = self.sepa_4648.create_test_sales_invoice(
                customer=m.customer, grand_total=11, status="Unpaid", submit=True
            ).name
            frappe.db.set_value("Sales Invoice", name, {**cover, "member": member_value}, update_modified=False)
            shapes[key] = name
        request = self.terminate_4648(m, "Quit", cancel_outstanding_invoices=1)
        trail = " | ".join(d for _a, d in self.audit_4648(request))
        self.assertEqual(self.invoice_state_4648(shapes["mine"]).docstatus, 2, "invoice.member is M")
        self.assertEqual(self.invoice_state_4648(shapes["theirs"]).docstatus, 1)
        self.assertEqual(self.invoice_state_4648(shapes["nobody"]).docstatus, 1)
        self.assertIn(f"Left invoice {shapes['theirs']} untouched: dues of {o.member}", trail)
        self.assertIn(f"Left invoice {shapes['nobody']} untouched: nothing says whose dues", trail)

    def test_a_draft_payment_entry_keeps_the_invoice(self):
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        who = self.member_with_dues_invoice_4648("DraftPE")
        pe = get_payment_entry("Sales Invoice", who.invoice)
        pe.reference_no = f"4648-{frappe.generate_hash(length=6)}"
        pe.reference_date = today()
        pe.insert()  # draft
        self.assertEqual(frappe.db.get_value("Payment Entry", pe.name, "docstatus"), 0)
        request = self.terminate_4648(who, "Quit", cancel_outstanding_invoices=1)
        self.assertEqual(self.invoice_state_4648(who.invoice).docstatus, 1)
        self.assertIn(
            f"Left invoice {who.invoice} untouched: a Payment Entry references it",
            [d for _a, d in self.audit_4648(request)],
        )

    def test_a_draft_dues_invoice_is_recorded_not_deleted(self):
        who = self.member_with_dues_invoice_4648("DraftInv")
        member = frappe.get_doc("Member", who.member)
        schedule = frappe.get_doc("Membership Dues Schedule", who.schedule)
        draft = self.dues_invoice_4648(member, who.customer, schedule, 27, submit=False).name
        self.assertEqual(frappe.db.get_value("Sales Invoice", draft, "docstatus"), 0)
        request = self.terminate_4648(who, "Quit", cancel_outstanding_invoices=1)
        self.assertEqual(frappe.db.get_value("Sales Invoice", draft, "docstatus"), 0, "not deleted here")
        self.assertIn(
            f"Left invoice {draft} untouched: a draft invoice, submit or delete it by hand",
            [d for _a, d in self.audit_4648(request)],
        )

    def test_a_refused_cancel_is_stored_as_plain_text(self):
        who = self.member_with_dues_invoice_4648("Html")
        real_cancel = frappe.model.document.Document.cancel

        def refuse(doc, *args, **kwargs):
            if doc.doctype == "Sales Invoice" and doc.name == who.invoice:
                frappe.throw('Cannot cancel: linked to <a href="/app/payment-entry/X">PE-X</a> ' + "y" * 400)
            return real_cancel(doc, *args, **kwargs)

        # Mock justified: fault injection at ERPNext's cancel, which is where the HTML message comes from.
        with patch.object(frappe.model.document.Document, "cancel", refuse):
            request = self.terminate_4648(who, "Quit", cancel_outstanding_invoices=1)
        line = next(d for _a, d in self.audit_4648(request) if who.invoice in d and "untouched" in d)
        self.assertNotIn("<", line)
        self.assertIn("PE-X", line)
        self.assertLess(len(line), 400)

    def test_a_batched_invoice_says_what_staff_must_do_next(self):
        who = self.member_with_dues_invoice_4648("InBatch")
        self.draft_batch_4648(who, who.invoice)
        request = self.terminate_4648(who, "Quit", cancel_outstanding_invoices=1)
        self.assertIn(
            f"Left invoice {who.invoice} untouched: it is in an open Direct Debit Batch; "
            "remove it from the batch if the batch is still a draft, then cancel it by hand",
            [d for _a, d in self.audit_4648(request)],
        )

    def test_the_staff_dialog_count_is_the_count_the_cancel_would_use(self):
        from verenigingen.services.termination.termination_utils import validate_termination_readiness

        m, o = self.shared_customer_pair_4648()
        self.invoice_on_customer_4648(o, m.customer)  # O's dues on M's customer
        donation = self.sepa_4648.create_test_sales_invoice(
            customer=m.customer, grand_total=9, status="Unpaid", submit=True
        )
        self.assertTrue(donation.name)
        impact = validate_termination_readiness(m.member)["impact"]
        self.assertEqual(impact["cancellable_invoices"], 1, impact)
        self.assertGreater(impact["outstanding_invoices"], impact["cancellable_invoices"])

    def test_a_default_termination_from_a_fresh_new_doc_keeps_the_invoice(self):
        """The default is proven on the document (``new_doc``), not only in the JSON file."""
        who = self.member_with_dues_invoice_4648("NewDoc")
        request = frappe.new_doc("Membership Termination Request")
        request.update(
            {
                "member": who.member,
                "termination_type": "Administrative",
                "termination_reason": "Test reason 4648",
                "termination_date": today(),
            }
        )
        self.assertEqual(request.cancel_outstanding_invoices, 0)
        request.insert()
        request.approve_request("approved", notes="4648")
        request.reload()
        with patch("frappe.db.begin"), patch("frappe.db.commit"):
            request.execute_termination()
        self.assertEqual(self.invoice_state_4648(who.invoice).docstatus, 1)

    # ---- the future-coverage operation (R7-F2) -------------------------------------------------

    def future_invoice_4648(self, who, **extra):
        member = frappe.get_doc("Member", who.member)
        schedule = frappe.get_doc("Membership Dues Schedule", who.schedule)
        return self.dues_invoice_4648(
            member,
            who.customer,
            schedule,
            28,
            overdue=False,
            custom_coverage_start_date=add_days(today(), 60),
            custom_coverage_end_date=add_days(today(), 424),
            **extra,
        ).name

    def test_future_coverage_cancel_leaves_a_paid_and_a_batched_invoice_alone(self):
        who = self.member_with_dues_invoice_4648("Future")
        paid = self.future_invoice_4648(who)
        self.pay_4648(paid)
        batched = self.future_invoice_4648(who)
        self.draft_batch_4648(who, batched)
        plain = self.future_invoice_4648(who)

        request = self.terminate_4648(who, "Quit", cancel_outstanding_invoices=0)

        trail = [d for _a, d in self.audit_4648(request)]
        self.assertEqual(self.invoice_state_4648(paid).docstatus, 1, "a paid invoice is not cancelled")
        self.assertEqual(self.invoice_state_4648(batched).docstatus, 1, "a batched invoice is not cancelled")
        self.assertEqual(self.invoice_state_4648(plain).docstatus, 2, "control: a plain future invoice goes")
        self.assertTrue(any(paid in d and "untouched: already paid" in d for d in trail), trail)
        self.assertTrue(any(batched in d and "open Direct Debit Batch" in d for d in trail), trail)

    def test_the_dialog_knows_the_invoices_that_go_without_a_tick(self):
        """The dialog compares these start dates with the date that staff choose: the preview has no date."""
        from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request import (
            get_termination_impact_preview,
        )

        who = self.member_with_dues_invoice_4648("Preview")
        paid = self.future_invoice_4648(who)
        self.pay_4648(paid)
        future = self.future_invoice_4648(who)

        starts = get_termination_impact_preview(who.member)["cancellable_invoice_starts"]
        self.assertEqual([start for start in starts if start > today()], [add_days(today(), 60)])

        self.terminate_4648(who, "Quit")  # box untouched
        self.assertEqual(self.invoice_state_4648(future).docstatus, 2)
        self.assertEqual(self.invoice_state_4648(paid).docstatus, 1)

    def test_future_coverage_cancel_leaves_another_members_invoice_alone(self):
        m, o = self.shared_customer_pair_4648()
        foreign = self.future_invoice_4648(frappe._dict(member=o.member, schedule=o.schedule, customer=m.customer))
        self.terminate_4648(m, "Quit", cancel_outstanding_invoices=0)
        self.assertEqual(self.invoice_state_4648(foreign).docstatus, 1)

    def draft_batch_4648(self, who, invoice):
        member = frappe.get_doc("Member", who.member)
        return self.insert_batch_4648(self.batch_values_4648(who, invoice, member.full_name))

    def batch_values_4648(self, who, invoice, member_name, row_member=None):
        return {
            "doctype": "Direct Debit Batch",
            # Inserted as a document, which does not look at other batches on the date: any date will do. A
            # "free" date was taken here for each of six batches, out of the about 20 the create endpoint accepts.
            "batch_date": add_days(today(), 5),
            "batch_description": f"Test Batch 4648 {frappe.generate_hash(length=6)}",
            "currency": "EUR",
            "status": "Draft",
            "batch_type": "CORE",
            "sequence_type": "FRST",
            "total_amount": 25,
            "entry_count": 1,
            "invoices": [
                {
                    "invoice": invoice,
                    "membership": frappe.db.get_value("Membership", {"member": who.member}, "name"),
                    "member": row_member or who.member,
                    "member_name": member_name,
                    "amount": 25,
                    "currency": "EUR",
                    "iban": frappe.db.get_value("SEPA Mandate", who.mandate, "iban"),
                    "mandate_reference": frappe.db.get_value("SEPA Mandate", who.mandate, "mandate_id"),
                    "status": "Pending",
                    "sequence_type": "FRST",
                }
            ],
        }


class TestBatchDocumentRefusesTerminatedMembers4648(TerminatedMembersBase4648):
    """R7-F4: the loaders are not the only way into a batch; the batch document itself refuses."""

    def terminated_with_mandate_4648(self, prefix="Gone"):
        who = self.member_with_dues_invoice_4648(prefix)
        self.terminate_4648(who, "Quit", cancel_outstanding_invoices=0, cancel_sepa_mandates=0)
        return who

    def values_4648(self, who, row_member=None, invoice=None):
        return TestRound2SharedCustomerAndOutcomes4648.batch_values_4648(
            self, who, invoice or who.invoice, frappe.db.get_value("Member", who.member, "full_name"), row_member
        )

    def assert_refused_4648(self, call, who):
        with self.assertRaises(frappe.ValidationError) as caught:
            call()
        message = str(caught.exception)
        self.assertIn(who.member, message)
        self.assertIn("terminated", message.lower())

    def test_a_hand_typed_row_for_a_terminated_member_is_refused(self):
        who = self.terminated_with_mandate_4648()
        self.assert_refused_4648(lambda: frappe.get_doc(self.values_4648(who)).insert(), who)

    def test_a_row_naming_an_active_member_but_a_terminated_members_invoice_is_refused(self):
        """The member is also resolved from the invoice's own dues schedule."""
        who = self.terminated_with_mandate_4648()
        active = self.member_with_dues_invoice_4648("RowOwner")
        values = self.values_4648(who, row_member=active.member)
        row = values["invoices"][0]
        row["iban"] = frappe.db.get_value("SEPA Mandate", active.mandate, "iban")
        row["mandate_reference"] = frappe.db.get_value("SEPA Mandate", active.mandate, "mandate_id")
        self.assert_refused_4648(lambda: frappe.get_doc(values).insert(), who)

    def test_a_draft_saved_before_the_termination_cannot_be_submitted(self):
        who = self.member_with_dues_invoice_4648("Late")
        batch = self.draft_batch_4648_local(who)
        self.terminate_4648(who, "Quit", cancel_outstanding_invoices=0, cancel_sepa_mandates=0)
        batch.reload()
        self.assert_refused_4648(batch.submit, who)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "docstatus"), 0)

    def draft_batch_4648_local(self, who):
        return self.insert_batch_4648(self.values_4648(who))

    def test_create_sepa_batch_validated_refuses_a_terminated_member(self):
        from verenigingen.verenigingen_payments.api.sepa_batch_ui import create_sepa_batch_validated

        who = self.terminated_with_mandate_4648()
        mandate = frappe.get_doc("SEPA Mandate", who.mandate)
        # The endpoint accepts today+1..today+30 only, and refuses a date that already holds a batch BEFORE it
        # looks at the invoices. On a site whose every weekday in that window holds a batch this test got
        # "Collection date too late" in place of the refusal it is about. So: the first free weekday PAST
        # the window (a forward scan with no end), and the window's far edge moved for this one call.
        batch_date = free_batch_date_for_create(offset_days=SEPAInputValidator.MAX_COLLECTION_DATE_OFFSET + 1)
        params = {
            "batch_date": str(batch_date),
            "batch_type": "CORE",
            "invoice_list": [
                {
                    "invoice": who.invoice,
                    "amount": 25.0,
                    "iban": mandate.iban.replace(" ", ""),
                    "member_name": frappe.db.get_value("Member", who.member, "full_name"),
                    "mandate_reference": mandate.mandate_id,
                    "currency": "EUR",
                }
            ],
        }
        before = frappe.db.count("Direct Debit Batch")
        days_ahead = (batch_date - getdate(today())).days
        try:
            with patch.object(SEPAInputValidator, "MAX_COLLECTION_DATE_OFFSET", days_ahead):
                result = create_sepa_batch_validated(**params)
        except frappe.ValidationError as refusal:
            result = {"success": False, "errors": [str(refusal)]}
        self.assertFalse(result.get("success"), result)
        self.assertIn("terminated", " ".join(map(str, result.get("errors", []))).lower())
        self.assertEqual(frappe.db.count("Direct Debit Batch"), before)

    def test_an_active_members_row_still_saves(self):
        who = self.member_with_dues_invoice_4648("Fine")
        batch = self.insert_batch_4648(self.values_4648(who))
        self.assertTrue(batch.name)

    def test_a_suspended_members_row_still_saves(self):
        """Decided from what the loaders do: only the optimizer leaves Suspended out; the picker, the monthly
        run and dd_batch_api still offer a Suspended member. The batch refuses what the ruling names."""
        who = self.member_with_dues_invoice_4648("Susp")
        frappe.get_doc("Member", who.member).suspend_member("4648 control", suspend_user=False, suspend_teams=False)
        self.assertEqual(frappe.db.get_value("Member", who.member, "status"), "Suspended")
        self.assertTrue(self.insert_batch_4648(self.values_4648(who)).name)

    def test_a_submitted_batch_of_a_member_who_later_quit_can_still_be_updated(self):
        """The check guards the way IN (new, draft saves, the submit); a batch already with the bank must keep
        saving, or its processing and reconciliation would break the day a member quits. (Frappe runs no
        ``validate`` on an update after submit, so this pins that nobody moves the check into the
        update-after-submit hook.)"""
        who = self.member_with_dues_invoice_4648("Sent")
        batch = self.insert_batch_4648(self.values_4648(who))
        frappe.db.set_value("Direct Debit Batch", batch.name, "docstatus", 1)  # shortcut: as if submitted earlier
        self.terminate_4648(who, "Quit", cancel_outstanding_invoices=0, cancel_sepa_mandates=0)
        batch = frappe.get_doc("Direct Debit Batch", batch.name)
        batch.batch_description = "edited after the member quit"
        batch.flags.ignore_validate_update_after_submit = True
        batch.save()
