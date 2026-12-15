"""#3913 (slice: mandate-reference generators): one generator carries the rule.

A whitelisted copy in `member_utils` counted rows (`len+1`), took no lock and
interpolated `member_id` unescaped, so it suggested a reference that collides on
the `unique: 1` `mandate_id` once a row was deleted. It had no in-app caller, and
was deleted. #4031 then retired the survivor (the #624 manager generator) too:
the one allocator is `sepa_mandate_identity_service.generate_mandate_id`, and
`test_mandate_id_one_allocator_4031` guards every WRITER of `mandate_id`, not a
function name and asserts the retired definitions are gone. What stays here: the
retired name is not whitelisted anywhere.
"""

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase

MEMBER_UTILS = "verenigingen.verenigingen.doctype.member.member_utils"


class TestMandateReferenceSingleGenerator(VereningingenTestCase):
    def test_member_utils_no_longer_exposes_a_second_generator(self):
        import importlib

        module = importlib.import_module(MEMBER_UTILS)
        self.assertFalse(
            hasattr(module, "generate_mandate_reference"),
            "member_utils must not carry its own mandate-reference generator",
        )
        self.assertNotIn(
            "generate_mandate_reference",
            {fn.__name__ for fn in frappe.whitelisted},
            "no whitelisted endpoint may mint a mandate reference outside the manager",
        )
