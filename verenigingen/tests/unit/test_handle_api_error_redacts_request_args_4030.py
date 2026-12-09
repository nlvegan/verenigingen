"""``@handle_api_error`` must not write a guest's one-time token into the Error Log (#4030).

On an unexpected exception the decorator logged ``str(args)[:200]`` and ``str(kwargs)[:200]``.
An HTTP call arrives as kwargs, so the emailed confirm token of the two guest confirm
endpoints (``confirm_short_application``, ``confirm_volunteer_reapplication``) landed in a
``tabError Log`` row.  ``scrub_metadata`` already ran over the context, but it matches DICT
KEYS and the decorator had already flattened the dict to a string.

Fault injection (stated, not hidden): the endpoint is called through its REAL decorator stack
(whitelist, rate_limit, public_api, handle_api_error) as Guest on a POST, and an unexpected
``RuntimeError`` is forced at one seam -- the first service call after the token check
(``confirmable_submission`` for the short application, ``_consume`` for the volunteer link).
The tokens are valid HMACs of a row name that does not exist, so no real submission is touched.

Controls: the non-secret parameter (the row name) must still be recorded, in both the keyword
shape (an HTTP call) and the positional shape (an in-process call), so the log stays useful and
a fix that simply drops the context cannot pass.
"""

import random
from unittest.mock import patch

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.api import short_application as short_api, volunteer_application as volunteer_api
from verenigingen.services.member.application.short_application_confirm import CONFIRM_TOKEN_PURPOSE
from verenigingen.services.volunteer.volunteer_reapplication_service import TOKEN_PURPOSE
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.error_handling import handle_api_error
from verenigingen.utils.security.guest_return_tokens import generate_guest_return_token

SHORT_SEAM = "verenigingen.services.member.application.application_record.confirmable_submission"
VOLUNTEER_SEAM = "verenigingen.services.volunteer.volunteer_reapplication_service._consume"
ERROR_LOG_FIELDS = ("method", "error", "reference_doctype", "reference_name", "metadata")


class TestHandleApiErrorRedactsRequestArgs(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        # Unique per test: it scopes the Error Log reads to the rows this test caused.
        self.boom = f"seam-exploded-4030-{frappe.generate_hash(length=8)}"
        self._previous = (frappe.session.user, getattr(frappe.local, "request", None))
        self._previous_ip = getattr(frappe.local, "request_ip", None)
        self.row_name = f"ROW-4030-{frappe.generate_hash(length=8)}"
        # Error Log is MyISAM: a test-body rollback does not remove what it wrote.
        self.addCleanup(self._delete_new_error_logs)

    def tearDown(self):
        frappe.local.request, frappe.local.request_ip = self._previous[1], self._previous_ip
        frappe.set_user(self._previous[0])
        super().tearDown()

    def _delete_new_error_logs(self):
        frappe.db.delete("Error Log", {"error": ["like", f"%{self.boom}%"]})

    def _call_as_guest(self, endpoint, seam, *args, **kwargs):
        frappe.local.request = Request(EnvironBuilder(method="POST").get_environ())
        frappe.local.request_ip = f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}"
        frappe.local.message_log = []
        frappe.set_user("Guest")
        try:
            with patch(seam, side_effect=RuntimeError(self.boom)):
                response = endpoint(*args, **kwargs)
        finally:
            frappe.set_user(self._previous[0])
        return response, list(frappe.local.message_log)

    def _new_error_log_text(self):
        ours = frappe.get_all(
            "Error Log", filters={"error": ["like", f"%{self.boom}%"]}, fields=list(ERROR_LOG_FIELDS)
        )
        self.assertTrue(ours, "the forced failure wrote no Error Log row, so the test proves nothing")
        return "\n".join(str(v) for r in ours for v in r.values())

    def _assert_token_absent_row_present(self, token, response, message_log):
        logged = self._new_error_log_text()
        self.assertNotIn(token, logged)
        self.assertNotIn(token, str(message_log))
        self.assertNotIn(token, str(response))
        self.assertIn(self.row_name, logged, "the non-secret parameter must stay in the log")
        self.assertEqual(response["error"]["http_status"], 500)  # response shape unchanged

    def _short_token(self):
        return generate_guest_return_token(CONFIRM_TOKEN_PURPOSE, self.row_name)

    def _volunteer_token(self):
        return generate_guest_return_token(TOKEN_PURPOSE, self.row_name)

    def test_short_application_token_sent_as_kwargs_is_not_logged(self):
        token = self._short_token()
        response, log = self._call_as_guest(
            short_api.confirm_short_application, SHORT_SEAM, submission=self.row_name, token=token
        )
        self._assert_token_absent_row_present(token, response, log)

    def test_short_application_token_passed_positionally_is_not_logged(self):
        token = self._short_token()
        response, log = self._call_as_guest(
            short_api.confirm_short_application, SHORT_SEAM, self.row_name, token
        )
        self._assert_token_absent_row_present(token, response, log)

    def test_volunteer_reapplication_token_sent_as_kwargs_is_not_logged(self):
        token = self._volunteer_token()
        response, log = self._call_as_guest(
            volunteer_api.confirm_volunteer_reapplication, VOLUNTEER_SEAM, request=self.row_name, token=token
        )
        self._assert_token_absent_row_present(token, response, log)

    def test_volunteer_reapplication_token_passed_positionally_is_not_logged(self):
        token = self._volunteer_token()
        response, log = self._call_as_guest(
            volunteer_api.confirm_volunteer_reapplication, VOLUNTEER_SEAM, self.row_name, token
        )
        self._assert_token_absent_row_present(token, response, log)

    def test_a_non_string_nested_key_cannot_turn_the_500_result_into_an_exception(self):
        """The argument logger runs inside the except handler, so it must never raise: a dict
        argument with an int key made scrub_metadata raise AttributeError (key.lower()) and the
        endpoint's structured 500 became an exception."""
        boom = self.boom

        @handle_api_error
        def endpoint(data):
            raise RuntimeError(boom)

        response = endpoint(data={1: "x"})
        self.assertEqual((response.http_status, response.error_code), (500, "SYSTEM_ERROR"))
        self.assertEqual(response.errors, ["RuntimeError"])
