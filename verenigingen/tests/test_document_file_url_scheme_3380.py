"""Organization Document.document_file may not carry a script scheme (#3380).

The board document pages bind ``:href="doc.document_file"`` in Vue, which does not filter schemes.
Two layers close it, both reusing the #2884 allowlist (``utils.jinja_safe_url.safe_url``):

* write time: ``Organization Document.validate`` refuses a hostile value (REST/desk insert or save);
* read time: the portal service blanks a hostile value already in the table (legacy rows, or a
  writer that bypasses validate such as ``frappe.db.set_value``).

Real flow: real Organization Document rows, real DocumentPortalService reads. No faults injected.
Run:
    bench --site test_site_11 run-tests --app verenigingen --module verenigingen.tests.test_document_file_url_scheme_3380
"""

import frappe

from verenigingen.services.document.document_portal_service import get_document_portal_service
from verenigingen.tests.fixtures.test_data_factory import CoreTestDataFactory
from verenigingen.tests.utils.base import VereningingenTestCase

HOSTILE = [
    "javascript:alert(1)",
    "JaVaScRiPt:alert(1)",
    "  javascript:alert(1)",
    "java\tscript:alert(1)",
    "data:text/html;base64,PHNjcmlwdD4=",
    "vbscript:msgbox(1)",
    "//evil.test/x.pdf",
]
ALLOWED = [
    "/files/x.pdf",
    "/private/files/x y.pdf",
    "https://example.org/x.pdf",
]


class TestDocumentFileUrlScheme3380(VereningingenTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.factory = CoreTestDataFactory(cleanup_on_exit=False)
        cls.chapter = cls.factory.create_test_chapter()

    @classmethod
    def tearDownClass(cls):
        cls.factory.cleanup()
        super().tearDownClass()

    def _org_doc_3380(self, document_file, name="Doc 3380"):
        return frappe.get_doc(
            dict(
                doctype="Organization Document",
                organization_type="Chapter",
                chapter=self.chapter.name,
                document_name=name,
                document_type="Other",
                document_file=document_file,
            )
        )

    def _insert_org_doc_3380(self, document_file):
        doc = self._org_doc_3380(document_file)
        doc.flags.ignore_permissions = True
        doc.insert()
        self.addCleanup(
            lambda: frappe.delete_doc("Organization Document", doc.name, ignore_permissions=True, force=True)
        )
        return doc

    def test_hostile_value_refused_on_insert(self):
        for value in HOSTILE:
            with self.subTest(value=value):
                doc = self._org_doc_3380(value)
                with self.assertRaises(frappe.ValidationError):
                    doc.insert()

    def test_hostile_value_refused_on_save_of_existing_row(self):
        doc = self._insert_org_doc_3380("/private/files/ok.pdf")
        for value in HOSTILE:
            with self.subTest(value=value):
                doc.document_file = value
                with self.assertRaises(frappe.ValidationError):
                    doc.save()

    def test_files_and_https_urls_still_accepted(self):
        for value in ALLOWED:
            with self.subTest(value=value):
                self.assertEqual(self._insert_org_doc_3380(value).document_file, value)

    def test_read_path_blanks_a_legacy_hostile_row_and_keeps_a_good_one(self):
        bad = self._insert_org_doc_3380("/private/files/bad.pdf")
        good = self._insert_org_doc_3380("/private/files/good.pdf")
        # A row that predates the write-time check: bypass validate on purpose.
        frappe.db.set_value("Organization Document", bad.name, "document_file", "javascript:alert(1)")
        service = get_document_portal_service()

        browse = service.get_all_accessible_documents(
            user="Administrator", org_type="Chapter", organization=self.chapter.name
        )
        by_name = {d["name"]: d["document_file"] for d in browse["documents"]}
        self.assertEqual(by_name[bad.name], "")
        self.assertEqual(by_name[good.name], "/private/files/good.pdf")

        grouped = service.get_organization_documents("Chapter", self.chapter.name)["documents"]
        flat = {
            d["name"]: d["document_file"]
            for cat in grouped.values()
            for docs in cat["years"].values()
            for d in docs
        }
        self.assertEqual(flat[bad.name], "")
        self.assertEqual(flat[good.name], "/private/files/good.pdf")
