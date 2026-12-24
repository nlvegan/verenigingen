# Copyright (c) 2025, Your Name and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class MemberSEPAMandateLink(Document):
    """Child table (istable: 1) of Member.sepa_mandates.

    #596: this class used to define validate() -- validate_mandate() (a msgprint
    warning if the linked mandate isn't Active -- cosmetic, blocked nothing) and
    check_current_mandate() (clear a sibling link's is_current when this one is
    set). Frappe never runs it -- there is no d.run_method("validate") for
    children anywhere in insert()/save(); had it ever run, check_current_mandate()
    would have crashed, since self.parent is the parent's NAME (a str), not a
    document -- `self.parent.sepa_mandates` is not a thing a string has. That bug
    dating to "always" is what #584 (a duplicate-Active-mandate defect) traced
    this dead code to in the first place.

    Not moved to the parent, because the rule itself was wrong: a member may hold one
    Active mandate PER PURPOSE (SEPAMandate.validate_single_active_mandate_per_purpose),
    so two current links are normal. `is_current` only repeats the linked mandate's
    `is_active` (#4813): SEPAMandateMemberIntegrationService writes it on every save of
    the mandate and `fetch_from` on every save of the Member. It does not say which
    mandate collects what; choose on the mandate's status and `used_for_*` for that.
    """
