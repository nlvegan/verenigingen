"""A test that fakes a background job must not leave ``frappe.local.job`` behind (#3980 merge-group reds).

Frappe's ``handler.is_valid_http_method`` returns early when ``hasattr(frappe.local, "job")``, so it
treats the process as a background job and never refuses a GET on a POST-only endpoint. Setting the
attribute to ``None`` in a cleanup does not remove it: ``hasattr`` stays True. Two tests did exactly
that, and every later class in the same shard that dispatches a GET (the sec-w1 / sec-w2 GET-refusal
tests) saw the GET answered: "Account was deleted by a GET", "a GET created a Mollie refund".

The leaking tests are run here through a plain unittest runner, the way the shard runs them, and the
attribute they were meant to restore is checked afterwards. ``frappe.local.job`` was absent before
(asserted first), so "absent afterwards" is the restored state.
"""

import unittest

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase

LEAKY_JOB_TESTS_3980 = (
    "verenigingen.tests.test_member_mail_language_3757."
    "TestMemberMailLanguage.test_dutch_render_inside_a_background_job_first_translation",
    "verenigingen.tests.member.test_background_job_vanished_user."
    "TestBackgroundJobVanishedUser.test_missing_request_with_vanished_job_user_returns_benign_failure",
)


class TestLocalJobLeakBlocksHttpMethodCheck3980(VereningingenTestCase):
    def test_tests_that_fake_a_job_leave_no_job_attribute_behind(self):
        for name in LEAKY_JOB_TESTS_3980:
            with self.subTest(test=name):
                self.assertFalse(hasattr(frappe.local, "job"), "precondition: no job before the test")
                result = unittest.TestResult()
                unittest.defaultTestLoader.loadTestsFromName(name).run(result)
                self.assertEqual(result.testsRun, 1, name)
                self.assertEqual((result.errors, result.failures), ([], []), name)
                leaked = hasattr(frappe.local, "job")
                if leaked:
                    del frappe.local.job  # do not poison the rest of this run
                self.assertFalse(leaked, "the test left frappe.local.job behind; HTTP-method checks are skipped")
