"""The 2351 escaping module must leave ``tabEmail Template`` as it found it (#3978).

``test_email_template_escaping_2351`` deletes and re-seeds stock Email Template rows
(``membership_application_rejected`` among them, which it replaces with a ``use_html=0`` body).
Its class tracks no document, so the harness never rolls back, and the uncommitted replacement
was made permanent by whichever later statement committed (CI shard 9: ``test_email_template_render_source_3537``
then read the ``use_html=0`` row).

This test runs that module's tests in-process, through the real ``unittest`` loader and
runner (so setUp, the tests, cleanups and tearDown all execute), and compares the whole
table before and after. Declared shortcut: the comparison is made on the same connection, so it
sees uncommitted rows; that is what makes it independent of WHICH later statement commits.
"""

import io
import unittest

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase

MODULE = "verenigingen.tests.test_email_template_escaping_2351"
FIELDS = ("use_html", "response", "response_html", "subject", "reference_doctype", "modified")


def _template_table_3978():
    return {
        row.name: tuple(str(row.get(f)) for f in FIELDS)
        for row in frappe.get_all("Email Template", fields=["name", *FIELDS], limit_page_length=0)
    }


class TestEscapingModuleRestoresTemplates3978(VereningingenTestCase):
    def test_running_the_escaping_module_leaves_the_template_table_unchanged(self):
        before = _template_table_3978()
        stream = io.StringIO()
        suite = unittest.defaultTestLoader.loadTestsFromName(MODULE)
        result = unittest.TextTestRunner(stream=stream, verbosity=0).run(suite)
        self.assertGreater(result.testsRun, 5, "control: the escaping module's tests must really run")
        self.assertTrue(result.wasSuccessful(), stream.getvalue())

        after = _template_table_3978()
        changed = sorted(n for n in before if before[n] != after.get(n))
        added = sorted(set(after) - set(before))
        self.assertEqual((changed, added), ([], []), "the module left Email Template rows replaced or added")
