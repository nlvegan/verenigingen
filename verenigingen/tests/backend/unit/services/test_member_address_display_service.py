# Copyright (c) 2025, Veganisme.org and contributors
# For license information, please see license.txt

"""
Coverage tests for MemberAddressDisplayService.

This service is presentation-only (HTML generation). The tests pin:
- get_address_members_html: no-address empty state, address-with-no-others state
- update_address_display: no-address empty string, formatted HTML for a real Address
- update_other_members_at_address_display: no-address empty string

Real Member and Address documents are used (no mocks).
"""

import frappe
from frappe.utils import escape_html

from verenigingen.services.member.display.member_address_display_service import (
    MemberAddressDisplayService,
    get_member_address_display_service,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestMemberAddressDisplayService(EnhancedTestCase):
    """Tests for the address display HTML service."""

    def setUp(self):
        super().setUp()
        self.service = MemberAddressDisplayService()

    def _member_with_address(self, **address_kwargs):
        """Create a member linked to a freshly created primary Address."""
        member = self.create_test_member(first_name="Addr", last_name="Display")
        address = self.factory.create_address(link_doctype="Member", link_name=member.name, **address_kwargs)
        member.primary_address = address.name
        member.save()
        return member, address

    def _colocated_pair(self, other_birth_date="1990-01-01", **member_kwargs):
        """Create two Active members sharing the same address_line1 + city.

        member.save() triggers before_save address normalization which populates
        address_fingerprint (a content-hash of normalized line1+city). Both members
        therefore get the SAME fingerprint, and the matcher's fingerprint path
        (SimpleOptimizedAddressMatcher, WHERE address_fingerprint = ...) finds them
        as co-located. Matching is by deterministic content-hash, not site
        sparseness, so this is robust on populated sites; a false positive would
        require a pre-existing member at the exact random "Shared Straat <hash>".

        ``other`` gets an explicit adult birth_date so its age_group is stably
        'Adult' regardless of factory RNG draw order. Returns (primary, other).
        """
        line1 = f"Shared Straat {frappe.generate_hash(length=6)}"
        city = "Amsterdam"

        primary = self.create_test_member(first_name="Primary", last_name="Resident")
        addr_primary = self.factory.create_address(
            address_line1=line1, city=city, link_doctype="Member", link_name=primary.name
        )
        primary.primary_address = addr_primary.name
        primary.save()

        other = self.create_test_member(
            first_name="Other", last_name="Resident", birth_date=other_birth_date, **member_kwargs
        )
        addr_other = self.factory.create_address(
            address_line1=line1, city=city, link_doctype="Member", link_name=other.name
        )
        other.primary_address = addr_other.name
        other.save()

        return primary, other

    # ----- get_address_members_html -----

    def test_get_address_members_html_no_address_returns_empty_state(self):
        """A member with no primary address yields the 'No address selected' empty state."""
        member = self.create_test_member(first_name="NoAddr", last_name="Display")
        html = self.service.get_address_members_html(member)
        self.assertIn("No address selected", html)
        self.assertIn("fa-home", html)

    def test_get_address_members_html_address_no_others(self):
        """A member alone at an address gets the 'No other members found' message."""
        member, _address = self._member_with_address()
        with self.assertNoErrorLog():
            html = self.service.get_address_members_html(member)
        self.assertIn("No other members found at this address", html)

    def test_get_address_members_html_lists_other_member(self):
        """When another member shares the address, a member card is rendered."""
        primary, other = self._colocated_pair()
        with self.assertNoErrorLog():
            html = self.service.get_address_members_html(primary)
        self.assertIn("Other Members at This Address (1 found):", html)
        self.assertIn("member-card", html)
        self.assertIn(other.full_name, html)
        self.assertIn(other.name, html)
        # demographic / status fields the card renders for each co-resident
        self.assertIn("Adult", html)  # age_group
        self.assertIn("Active", html)  # status

    def test_card_shows_unknown_age_group_for_a_member_without_birth_date(self):
        """#672: the matcher now emits '' for no birth date; the card must still say Unknown."""
        primary, other = self._colocated_pair()
        frappe.db.set_value("Member", other.name, "birth_date", None, update_modified=False)
        html = self.service.get_address_members_html(primary)
        self.assertIn(other.full_name, html)
        self.assertIn('fa-birthday-cake"></i> Unknown |', html)

    # ----- update_address_display -----

    def test_update_address_display_no_address_returns_empty_string(self):
        """No primary address produces an empty string (nothing to render)."""
        member = self.create_test_member(first_name="NoAddr2", last_name="Display")
        self.assertEqual(self.service.update_address_display(member), "")

    def test_update_address_display_renders_address_parts(self):
        """A real address renders line1, city, pincode and country into the HTML block."""
        member, _address = self._member_with_address(
            address_line1="Keizersgracht 100", city="Amsterdam", pincode="1015 CX"
        )
        with self.assertNoErrorLog():
            html = self.service.update_address_display(member)
        self.assertIn("Keizersgracht 100", html)
        self.assertIn("Amsterdam", html)
        self.assertIn("1015 CX", html)
        self.assertIn("Netherlands", html)
        self.assertIn("address-display", html)

    def test_update_address_display_renders_line2_and_state(self):
        """address_line2 and state branches render when those fields are populated."""
        member, address = self._member_with_address(
            address_line1="Damrak 1", city="Amsterdam", pincode="1012 LG"
        )
        address.address_line2 = "Floor 3"
        address.state = "Noord-Holland"
        address.save()
        member.reload()

        with self.assertNoErrorLog():
            html = self.service.update_address_display(member)

        self.assertIn("Floor 3", html)
        self.assertIn("Noord-Holland", html)
        self.assertIn("Damrak 1", html)

    def test_update_address_display_missing_address_returns_error_html(self):
        """A dangling primary_address (Address deleted) yields the error fallback."""
        member, address = self._member_with_address()
        # Point primary_address at a non-existent Address so get_doc raises inside
        # the try-block -> the except branch returns the styled error message.
        frappe.db.set_value("Member", member.name, "primary_address", "NONEXISTENT-ADDRESS-XYZ")
        member.reload()

        # The except branch logs via self.logger.error (not frappe.log_error), so
        # no Error Log doc is created -> assertNoErrorLog still holds.
        with self.assertNoErrorLog():
            html = self.service.update_address_display(member)

        self.assertIn("Error loading address information", html)

    # ----- applicant-typed text is shown as text -----
    # PROBE SHORTCUT: values are written with frappe.db.set_value after the insert so the exact
    # stored shape is under test (raw markup, or the entity-encoded form self-service writes
    # leave); the document sanitiser would otherwise decide what reaches the table.

    MARKUP = '<b id="typed-markup">bold</b>'

    def _store_address_text(self, address, **values):
        for fieldname, value in values.items():
            frappe.db.set_value("Address", address.name, fieldname, value, update_modified=False)

    def _stored_address_card(self, **values):
        member, address = self._member_with_address()
        self._store_address_text(address, **values)
        return self.service.update_address_display(member)

    def test_address_card_shows_markup_in_every_text_field_as_text(self):
        """Markup typed into any address text field renders as text, not as elements."""
        card = self._stored_address_card(
            address_line1=self.MARKUP,
            address_line2=self.MARKUP,
            city=self.MARKUP,
            pincode=self.MARKUP,
            state=self.MARKUP,
        )
        self.assertNotIn("<b ", card)
        self.assertNotIn("</b>", card)
        self.assertEqual(card.count("&lt;b id=&quot;typed-markup&quot;&gt;bold&lt;/b&gt;"), 5)

    def test_address_card_reads_apostrophe_and_ampersand_once_escaped(self):
        """Control: raw and already-encoded stored values both read as the typed text."""
        raw = self._stored_address_card(address_line1="Sint Jan's Straat & Co", city="'s-Hertogenbosch")
        typed = "Sint Jan's Straat & Co"
        self.assertIn(f"<strong>{escape_html(typed)}</strong>", raw)
        self.assertIn(escape_html("'s-Hertogenbosch"), raw)
        encoded = self._stored_address_card(address_line1="Sint Jan&#x27;s Straat &amp; Co")
        self.assertIn(f"<strong>{escape_html(typed)}</strong>", encoded)
        self.assertNotIn("&amp;amp;", encoded)
        self.assertNotIn("&amp;#", encoded)

    def test_address_card_keeps_its_own_markup_and_country(self):
        """Control: the card's own tags are untouched; only the stored text is escaped."""
        card = self._stored_address_card(address_line1="Damrak 1")
        self.assertIn("<strong>Damrak 1</strong><br>", card)
        self.assertIn('<small class="text-muted">Netherlands</small>', card)

    def test_housemate_card_shows_stored_text_as_text(self):
        """Text on a co-resident's card (name, email) renders as text; plain values are unchanged."""
        primary, other = self._colocated_pair()
        frappe.db.set_value(
            "Member",
            other.name,
            {"full_name": self.MARKUP, "email": f"x{self.MARKUP}@example.org"},
            update_modified=False,
        )
        html = self.service.get_address_members_html(primary)
        self.assertNotIn("<b ", html)
        self.assertIn("&lt;b id=&quot;typed-markup&quot;&gt;bold&lt;/b&gt;", html)
        self.assertIn(other.name, html)
        self.assertIn("fa fa-users", html)

    def test_address_card_decodes_only_what_escape_html_emits(self):
        """Typed text that merely looks like an entity (or is one escape_html never emits) is kept."""
        typed = "AT&T &copy; &nbsp; &lt x"
        card = self._stored_address_card(address_line1=typed)
        self.assertIn(f"<strong>{escape_html(typed)}</strong>", card)
        encoded = "Jan&apos;s &#39;x&#39; &quot;y&quot; &#x60;z&#x60; &#x27;w&#x27;"
        card = self._stored_address_card(address_line1=encoded)
        decoded = "Jan's 'x' \"y\" `z` 'w'"
        self.assertIn(f"<strong>{escape_html(decoded)}</strong>", card)

    def test_both_member_cards_render_the_same_name_the_same_way(self):
        """The housemate card and the household list show one stored name identically."""
        primary, other = self._colocated_pair()
        frappe.db.set_value(
            "Member", other.name, "full_name", "O&#x27;Brien & Sons", update_modified=False
        )
        typed = "O'Brien & Sons"
        self.assertIn(escape_html(typed), self.service.get_address_members_html(primary))
        household = self.service.update_other_members_at_address_display(primary)
        self.assertIn(escape_html(typed), household)
        self.assertNotIn("&amp;#", household)

    # ----- update_other_members_at_address_display -----

    def test_update_other_members_no_address_returns_empty_string(self):
        """No primary address => empty string for the other-members panel."""
        member = self.create_test_member(first_name="NoAddr3", last_name="Display")
        self.assertEqual(self.service.update_other_members_at_address_display(member), "")

    def test_update_other_members_alone_returns_empty_string(self):
        """A member alone at an address has no panel content (empty string)."""
        member, _address = self._member_with_address()
        with self.assertNoErrorLog():
            html = self.service.update_other_members_at_address_display(member)
        self.assertEqual(html, "")

    def test_update_other_members_renders_card_for_coresident(self):
        """A co-resident produces a member card with link, status badge and age."""
        primary, other = self._colocated_pair()
        with self.assertNoErrorLog():
            html = self.service.update_other_members_at_address_display(primary)

        self.assertIn("Other Members at Same Address (1)", html)
        self.assertIn("member-card", html)
        # link to the co-resident's member form (HTML-escaped name == plain here)
        self.assertIn(f"/app/member/{other.name}", html)
        self.assertIn(other.full_name, html)
        # Active members render the success badge
        self.assertIn("badge-success", html)
        # age is derived from birth_date (factory members have a birth_date)
        self.assertIn("years old", html)

    def test_update_other_members_renders_member_since(self):
        """When the co-resident has member_since, it is shown in the card."""
        primary, other = self._colocated_pair()
        # member_since drives the optional "Member since:" fragment. No commit: the
        # display service reads it in the same transaction and the factory-tracked
        # member rolls back at test end (keep isolation rollback-based).
        frappe.db.set_value("Member", other.name, "member_since", "2020-01-15")

        with self.assertNoErrorLog():
            html = self.service.update_other_members_at_address_display(primary)

        self.assertIn("Member since:", html)
        self.assertIn("2020-01-15", html)

    # ----- singleton accessor -----

    def test_singleton_accessor_returns_service(self):
        """get_member_address_display_service returns a usable service instance."""
        svc = get_member_address_display_service()
        self.assertIsInstance(svc, MemberAddressDisplayService)
