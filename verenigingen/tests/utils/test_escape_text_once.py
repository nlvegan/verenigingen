"""escape_text_once decodes exactly the entities an escaper emits, once, and the JS twin decodes the same set."""

import html
import re
from pathlib import Path

from frappe.utils import escape_html

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.email_subject import _ESCAPE_HTML_ENTITIES, decode_escaped_entities
from verenigingen.utils.escape_text import escape_text_once

JS_HELPERS = Path(__file__).resolve().parents[2] / "public/js/utils/operation-result-helpers.js"
TYPED = "Jan's \"x\" & <y> `z` a=b"


class TestEscapeTextOnce(EnhancedTestCase):
    def test_what_either_python_escaper_emits_reads_as_typed_text_once(self):
        for encoded in (html.escape(TYPED), escape_html(TYPED)):
            self.assertEqual(escape_text_once(encoded), escape_html(TYPED))
        self.assertEqual(decode_escaped_entities("&#X27;&#x3D;&#39;"), "'='")

    def test_raw_text_is_escaped_once_and_typed_entities_survive_one_decode(self):
        self.assertEqual(escape_text_once(TYPED), escape_html(TYPED))
        self.assertEqual(escape_text_once(escape_html("&lt;")), escape_html("&lt;"))

    def test_text_that_only_looks_like_an_entity_is_not_decoded(self):
        typed = "AT&T &copy; &nbsp; &lt x &#65; &#xA9;"
        self.assertEqual(escape_text_once(typed), escape_html(typed))

    def test_empty_values_are_empty(self):
        self.assertEqual(escape_text_once(None), "")
        self.assertEqual(escape_text_once(""), "")

    def test_js_decoder_decodes_the_same_entities_as_python(self):
        source = JS_HELPERS.read_text()
        start = source.index("verenigingen.utils.escapeTextOnce")
        block = source[start : source.index("};", start)]
        js_entities = set(re.findall(r"'(&[#a-z0-9]+;)':", block))
        self.assertEqual(js_entities, set(_ESCAPE_HTML_ENTITIES))
