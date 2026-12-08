"""One debtor name outside the EPC basic Latin set must not fail the whole pain.008 (#3485).

`EnhancedSEPAXMLGenerator` validates every name against `SEPA_CHAR_PATTERN` and
raises once for the whole message. Before this fix nothing transliterated the
name first, so a single member called "Zoe" with a diaeresis, or an "&" in a
name, refused every other member's debit in the same batch.

The tests drive the real adapter (`generate_xml_for_batch`) on a real Direct
Debit Batch; only the in-memory `member_name` of a child row is changed, which
is the exact field the adapter reads (`row.member_name`).
"""

import xml.etree.ElementTree as ET
from unittest.mock import patch

from verenigingen.tests.sepa.test_sepa_sequence_type_compliance import _q, _SEPASeqBase
from verenigingen.verenigingen_payments.services.sepa_configuration_service import sepa_config_service
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import get_sepa_xml_adapter


def _debtor_names(xml_string):
    root = ET.fromstring(xml_string)
    return [n.text for n in root.findall(f".//{_q('Dbtr')}/{_q('Nm')}")]


class TestDebtorNameCharset3485(_SEPASeqBase):
    def _generate(self, names):
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=len(names))
        self._track("Direct Debit Batch", batch.name)
        for row, name in zip(batch.invoices, names):
            row.member_name = name
        adapter = get_sepa_xml_adapter()
        adapter.clear_cache()
        return adapter.generate_xml_for_batch(
            batch_doc=batch, message_id=f"MSG-3485-{len(names)}", payment_info_id="PMT-3485"
        )

    def test_a_diacritic_debtor_does_not_fail_the_batch(self):
        names = _debtor_names(self._generate(["Jan Jansen", "Zoë de Vries"]))
        self.assertEqual(names, ["Jan Jansen", "Zoe de Vries"])

    def test_an_ampersand_debtor_does_not_fail_the_batch(self):
        names = _debtor_names(self._generate(["Jan & Piet Jansen", "Piet de Vries"]))
        self.assertEqual(names, ["Jan + Piet Jansen", "Piet de Vries"])

    def test_a_name_with_no_basic_latin_letters_skips_only_that_row(self):
        """Nothing is left of this name once transliterated. Only its row is left
        out (like an invalid IBAN); the other debtor still ships."""
        self.expectErrorLog("SEPA XML Adapter - Transaction Build Error")
        adapter_names = _debtor_names(self._generate(["王小明", "Piet de Vries"]))
        self.assertEqual(adapter_names, ["Piet de Vries"])

    def test_control_plain_names_pass_through_unchanged(self):
        names = _debtor_names(self._generate(["Jan Jansen", "Piet de Vries"]))
        self.assertEqual(names, ["Jan Jansen", "Piet de Vries"])

    def test_the_organisation_name_is_transliterated_for_creditor_and_initiating_party(self):
        """Same refusal for the whole message from the settings-derived names (the
        issue's initiating-party / creditor lines). Only the settings READ is
        substituted; the adapter and generator run for real."""
        real = sepa_config_service.get_sepa_settings()
        settings = {**real, "organization_name": "Caf\u00e9 Zo\u00eb & Co"}
        with patch.object(sepa_config_service, "get_sepa_settings", return_value=settings):
            xml_string = self._generate(["Jan Jansen"])

        root = ET.fromstring(xml_string)
        self.assertEqual(root.find(f".//{_q('InitgPty')}/{_q('Nm')}").text, "Cafe Zoe + Co")
        self.assertEqual(root.find(f".//{_q('Cdtr')}/{_q('Nm')}").text, "Cafe Zoe + Co")


class TestPartyNameLength3535(_SEPASeqBase):
    """A name over the EPC 70-character limit is cut after sanitising, not refused (#3535).

    Same `_generate` as the #3485 class (real adapter + generator on a real batch).
    """

    _generate = TestDebtorNameCharset3485._generate

    def test_a_71_character_debtor_is_truncated_and_the_batch_still_generates(self):
        long_name = "A" * 71
        names = _debtor_names(self._generate([long_name, "Piet de Vries"]))
        self.assertEqual(names, ["A" * 70, "Piet de Vries"])

    def test_the_cut_follows_sanitising_not_the_raw_name(self):
        """Five CJK characters vanish when sanitised and "   " collapses to one
        space, so only a cut AFTER sanitising keeps a full 70 characters."""
        raw = "王" * 5 + "B" * 60 + "   " + "C" * 10
        expected = ("B" * 60 + " " + "C" * 10)[:70]
        self.assertEqual(expected, "B" * 60 + " " + "C" * 9)
        names = _debtor_names(self._generate([raw]))
        self.assertEqual(names, [expected])

    def test_trailing_space_left_by_the_cut_is_trimmed(self):
        raw = "D" * 69 + " " + "E" * 5
        names = _debtor_names(self._generate([raw]))
        self.assertEqual(names, ["D" * 69])

    def test_control_a_70_character_debtor_is_unchanged(self):
        names = _debtor_names(self._generate(["F" * 70, "Piet de Vries"]))
        self.assertEqual(names, ["F" * 70, "Piet de Vries"])

    def test_control_a_name_that_sanitises_to_empty_still_skips_only_its_row(self):
        self.expectErrorLog("SEPA XML Adapter - Transaction Build Error")
        names = _debtor_names(self._generate(["王" * 80, "G" * 71]))
        self.assertEqual(names, ["G" * 70])

    def test_an_over_long_organisation_name_is_truncated_for_creditor_and_initiating_party(self):
        real = sepa_config_service.get_sepa_settings()
        settings = {**real, "organization_name": "H" * 75}
        with patch.object(sepa_config_service, "get_sepa_settings", return_value=settings):
            xml_string = self._generate(["Jan Jansen"])
        root = ET.fromstring(xml_string)
        self.assertEqual(root.find(f".//{_q('InitgPty')}/{_q('Nm')}").text, "H" * 70)
        self.assertEqual(root.find(f".//{_q('Cdtr')}/{_q('Nm')}").text, "H" * 70)
