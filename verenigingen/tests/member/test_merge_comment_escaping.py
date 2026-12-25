"""The audit comment a member merge leaves on the target shows stored text as text.

Field values in the comment are shown to staff as HTML, so markup in them must read as text, while
values stored raw or already entity-encoded must both read as the typed text, once.
"""

from frappe.utils import escape_html

from verenigingen.services.member_merge_service import MemberMergeService
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

MARKUP = '<b id="typed-markup">bold</b>'


class TestMergeCommentEscaping(EnhancedTestCase):
    def _merge_comment_for(self, from_value, to_value, source_name="MEM-SRC-1"):
        changes = [{"field": "bank_account_name", "from": from_value, "to": to_value}]
        return MemberMergeService()._format_merge_comment(source_name, changes)

    def test_markup_in_either_value_is_text(self):
        for from_value, to_value in ((MARKUP, "plain"), ("plain", MARKUP)):
            comment = self._merge_comment_for(from_value, to_value)
            self.assertNotIn("<b ", comment)
            self.assertIn(escape_html(MARKUP), comment)

    def test_markup_in_the_source_name_is_text(self):
        comment = self._merge_comment_for("a", "b", source_name=MARKUP)
        self.assertNotIn("<b ", comment)
        self.assertIn(escape_html(MARKUP), comment)

    def test_apostrophe_ampersand_and_encoded_values_read_once(self):
        typed = "O'Brien & Sons"
        raw = self._merge_comment_for(typed, "x")
        encoded = self._merge_comment_for("O&#x27;Brien &amp; Sons", "x")
        for comment in (raw, encoded):
            self.assertIn(f"<code>bank_account_name</code>: {escape_html(typed)} →", comment)
            self.assertNotIn("&amp;amp;", comment)

    def test_comment_keeps_its_own_markup_and_empty_marker(self):
        comment = self._merge_comment_for("", None)
        self.assertIn("<li><code>bank_account_name</code>: (empty) → (empty)</li>", comment)
        self.assertIn("<strong>Merged from:</strong> MEM-SRC-1", comment)
