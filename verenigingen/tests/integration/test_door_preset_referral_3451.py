"""#3451: a door's preset referral source reaches the Member through the real flow.

Real flow: submit_short_application -> confirm -> approve_application. The preset and the "posted" source
are rows this test makes; no seeded source name is used.
"""

import frappe

from verenigingen.tests.integration.test_application_record_approval import ApprovalCase

SUBMISSION = "Membership Application Submission"


class TestDoorPresetReferral3451(ApprovalCase):
    def _preset3451_source(self):
        doc = frappe.get_doc(
            {"doctype": "Membership Referral Source", "source": f"Bron {frappe.generate_hash(length=8)}", "enabled": 1}
        ).insert()
        self.track_doc("Membership Referral Source", doc.name)
        return doc.name

    def _preset3451_approved_member(self, door_fields, **form):
        name = self._stage_short_and_confirm(door_fields=door_fields, **form)
        self.assertTrue(self._approve_as(name)["success"])
        return frappe.get_doc("Member", frappe.db.get_value(SUBMISSION, name, "member"))

    def test_member_gets_the_preset_and_not_the_posted_source(self):
        preset, posted = self._preset3451_source(), self._preset3451_source()

        member = self._preset3451_approved_member(
            {"preset_referral_source": preset}, referral_source=posted, referral_source_other="via een vriend"
        )

        self.assertEqual(member.referral_source, preset)
        self.assertFalse(member.referral_source_other)

    def test_a_door_without_a_preset_keeps_the_posted_source(self):
        posted = self._preset3451_source()

        member = self._preset3451_approved_member({}, referral_source=posted, referral_source_other="via een vriend")

        self.assertEqual(member.referral_source, posted)
        self.assertEqual(member.referral_source_other, "via een vriend")


class TestReapplicationReferralOther3458(TestDoorPresetReferral3451):
    """#3458: `referral_source_other` belongs to `referral_source`. A changed source clears a stale "other" text;
    an unchanged one keeps it (Ruling AQ: blank keeps old).

    PROBE SHORTCUT, stated: the earlier application's source and text are written onto the Quit Member with
    db_set; the termination, the reapplication through /word-lid (submit, confirm) and the approval are real."""

    def _reapplicant3458(self, **form):
        old = self._preset3451_source()
        member = self._voluntarily_quit_member_with_iban()
        member.db_set({"referral_source": old, "referral_source_other": "Old Referral"})
        return old, member

    def _reapply3458(self, member, door_fields=None, **form):
        name = self._stage_short_and_confirm(door_fields=door_fields or {}, **form)
        self.assertTrue(self._approve_as(name)["success"])
        member.reload()
        return member

    def test_preset_door_clears_the_old_other_text(self):
        _, member = self._reapplicant3458()
        preset = self._preset3451_source()
        member = self._reapply3458(member, {"preset_referral_source": preset})
        self.assertEqual(member.referral_source, preset)
        self.assertFalse(member.referral_source_other)

    def test_a_different_posted_source_with_blank_other_clears_it(self):
        _, member = self._reapplicant3458()
        new = self._preset3451_source()
        member = self._reapply3458(member, referral_source=new, referral_source_other="")
        self.assertEqual(member.referral_source, new)
        self.assertFalse(member.referral_source_other)

    def test_same_source_with_blank_other_keeps_the_old_text(self):
        old, member = self._reapplicant3458()
        member = self._reapply3458(member, referral_source=old, referral_source_other="")
        self.assertEqual(member.referral_source, old)
        self.assertEqual(member.referral_source_other, "Old Referral")

    def test_a_different_source_with_new_other_stores_the_new_text(self):
        _, member = self._reapplicant3458()
        new = self._preset3451_source()
        member = self._reapply3458(member, referral_source=new, referral_source_other="Nieuw")
        self.assertEqual(member.referral_source, new)
        self.assertEqual(member.referral_source_other, "Nieuw")

    def test_blank_payload_source_keeps_both_old_values(self):
        old, member = self._reapplicant3458()
        member = self._reapply3458(member, referral_source="", referral_source_other="")
        self.assertEqual(member.referral_source, old)
        self.assertEqual(member.referral_source_other, "Old Referral")
