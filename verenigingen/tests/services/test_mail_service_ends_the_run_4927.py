"""The mail service passes on what ends the work of its caller (#4927).

After a deadlock, a lock that takes too long or a lost connection, what the caller did before is gone or
half gone. A job timeout is raised only once. A failed result would let the caller go on after them.
"""

from unittest.mock import patch

import frappe
from rq.timeouts import JobTimeoutException

from verenigingen.services.communication import email_service as module
from verenigingen.services.communication.compatibility import send_sepa_email
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.non_resumable_errors import connection_lost, deadlock, lock_wait_timeout
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account

TO = ["member@example.com"]
TEMPLATE = "mail_service_4927"
KEY = "payment_failure"
ENDS_THE_RUN = {
    "deadlock": deadlock,
    "lock wait": lock_wait_timeout,
    "connection gone": connection_lost,
    "connection lost": lambda: connection_lost(2013),
    "job timeout": JobTimeoutException,
}


def _fails_for(target, error, *first_args):
    """A patch in which `target` raises `error` when it is called with `first_args`."""
    owner, name = target.rsplit(".", 1)
    real = getattr(frappe if owner == "frappe" else frappe.get_attr(owner), name)

    def call(*args, **kwargs):
        if args[: len(first_args)] == first_args:
            raise error
        return real(*args, **kwargs)

    # Mock justified: Error injection - the error comes from the server or the clock.
    return patch(target, call)


CONFIG = "verenigingen.services.communication.email_configuration_service."


class TestMailServiceEndsTheRun4927(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        ensure_outgoing_email_account(self)
        frappe.get_doc(
            {"doctype": "Email Template", "name": TEMPLATE, "subject": "Subject", "response": "Body"}
        ).insert()
        self.service = module.EmailService()
        # The shipped text asks for data that does not matter here.
        self.service.template_cache.set("Payment Failure Notification", {"subject": "S", "content": "Body"})

    def _routes_4927(self):
        """Every way to send: `{name: call}`."""
        s = self.service
        mail = {"template_name": TEMPLATE, "recipients": TO}
        return {
            "templated": lambda: s.send_templated_email(**mail),
            "notification": lambda: s.send_notification("payment_failure", TO, {}, bypass_cooldown=True),
            "bulk": lambda: s.send_bulk_emails([mail, mail]),
            "simple": lambda: s.send_simple_email(TO, "Subject", "Body"),
            "sepa, text of staff": lambda: send_sepa_email(TO, "Subject", TEMPLATE),
            "sepa, own text": lambda: send_sepa_email(TO, "Subject", "sepa_mandate_cancelled", {}),
            "sepa, no template": lambda: send_sepa_email(TO, "Subject", context={"message": "Body"}),
        }

    def _is_raised_4927(self, call, make_patch):
        for label, make in ENDS_THE_RUN.items():
            error = make()
            with self.subTest(error=label):
                with make_patch(error), self.assertRaises(type(error)) as raised:
                    call()
                self.assertIs(raised.exception, error)

    def test_every_route_raises_them_when_the_mail_is_queued(self):
        for name, call in self._routes_4927().items():
            with self.subTest(route=name):
                # Mock justified: Error injection - the error comes from the server, the clock or the mail.
                self._is_raised_4927(call, lambda error: patch("frappe.sendmail", side_effect=error))

    def test_every_step_of_a_mail_raises_them(self):
        s, routes = self.service, self._routes_4927()
        templated, simple = routes["templated"], routes["simple"]

        def on_config(name):
            return lambda e: patch(f"{CONFIG}EmailConfigurationService.{name}", side_effect=e)

        with_key = lambda: s.send_simple_email(TO, "Subject", "Body", notification_key=KEY)  # noqa: E731
        member = self.create_test_member(first_name="Mail", last_name="Service")
        about = {"reference_doctype": "Member", "reference_name": member.name}
        delegated = lambda: s.send_simple_email(TO, "Subject", "Body", notification_key=KEY, **about)  # noqa: E731
        steps = {
            "the switch": (templated, on_config("is_email_enabled")),
            "the switch, bulk": (routes["bulk"], on_config("is_email_enabled")),
            "the configuration": (
                simple,
                lambda e: patch(f"{CONFIG}get_email_configuration_service", side_effect=e),
            ),
            "the text": (templated, lambda e: _fails_for("frappe.get_doc", e, "Email Template")),
            "the house style": (templated, lambda e: _fails_for("frappe.get_single", e, "Brand Settings")),
            "the settings": (
                module.EmailService,
                lambda e: _fails_for("frappe.get_single", e, "Verenigingen Settings"),
            ),
            "the account": (simple, lambda e: _fails_for("frappe.get_all", e, "Email Account")),
            "the cooldown": (with_key, on_config("record_send")),
            "the record": (
                lambda: s._create_communication_record(TO, "Subject", "Body"),
                lambda e: patch.object(module, "secure_document_operation", side_effect=e),
            ),
            "the notification of Frappe": (
                delegated,
                lambda e: _fails_for("frappe.get_doc", e, "Notification"),
            ),
        }
        with patch(f"{CONFIG}EmailConfigurationService.check_cooldown", return_value=True):
            for name, (call, make_patch) in steps.items():
                other_way = "a notification" if call is delegated else None
                with (
                    self.subTest(step=name),
                    patch(
                        f"{CONFIG}EmailConfigurationService.get_frappe_notification_for",
                        return_value=other_way,
                    ),
                ):
                    s.template_cache.evict(TEMPLATE)
                    self._is_raised_4927(call, make_patch)

    def test_control_another_error_is_a_failed_result(self):
        self.expectErrorLog("EmailService", "Send")
        for name, call in self._routes_4927().items():
            # Mock justified: Error injection - the error comes from the server, the clock or the mail.
            with self.subTest(route=name), patch("frappe.sendmail", side_effect=ValueError("bad address")):
                result = call()
                if name == "bulk":
                    self.assertEqual((result.data["sent_count"], result.data["failed_count"]), (0, 2))
                else:
                    self.assertFalse(result.success, result)
