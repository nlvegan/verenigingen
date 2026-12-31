import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, fmt_money, get_link_to_form

from verenigingen.services.billing.billing_period_calculator import (
    NO_DUES_SCHEDULE_BILLING_PERIOD,
    frequency_from_membership_type,
    get_periods_per_year,
)
from verenigingen.services.billing.template_creation_service import starting_billing_terms
from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api, standard_api
from verenigingen.utils.settings_utils import resolve_company
from verenigingen.utils.validation_utilities import DocumentExistenceValidator

# Role Profile applied to members of a type when none is explicitly configured.
# This mirrors the runtime fallback in
# services/member/account/member_user_account_service.py, so auto-defaulting the
# stored field assigns the same (most-restricted) member profile the system would
# have used at account-creation time anyway. It does not grant any new permission.
DEFAULT_ROLE_PROFILE = "Verenigingen Member"

# What the plan of a new type costs until staff fill in its price. Only used when the type is made (#4972).
STARTING_AMOUNT = 15.0


def _billing_terms(template):
    return template.billing_frequency, template.custom_frequency_number, template.custom_frequency_unit


def _frequency_label(frequency, number=None, unit=None) -> str:
    if frequency == "Custom" and number:
        return f"{_(frequency)} ({number} {_(unit)})"
    return _(frequency)


class MembershipType(Document):
    def validate(self):
        self.validate_mapped_role_profile()
        self.set_default_role_profile()
        self.validate_billing_period()
        self.validate_amount()

    def validate_mapped_role_profile(self):
        """Staff edit this field and the member-type-change flow grants the profile (#1618).

        The default profile is exempt: it is what every member gets anyway.
        """
        from verenigingen.services.member.account.role_profile_mapping_guard import validate_mapped_profiles

        previous = set()
        if not self.is_new():
            previous = {("default", frappe.db.get_value("Membership Type", self.name, "role_profile"))}
        validate_mapped_profiles(
            {("default", self.role_profile)} - {("default", DEFAULT_ROLE_PROFILE)},
            previous,
            national_allowed=False,
            system_mapping=bool(self.flags.get("system_profile_mapping")),
        )

    def set_default_role_profile(self):
        """Default the mandatory role_profile to the standard member profile.

        role_profile is reqd on the DocType: every membership type must map to a
        Role Profile that determines member permissions. When a type is created
        without one (e.g. via API/import), fall back to the standard member
        profile rather than rejecting the record, matching the runtime fallback
        used during user-account creation.
        """
        if self.role_profile:
            return
        if frappe.db.exists("Role Profile", DEFAULT_ROLE_PROFILE):
            self.role_profile = DEFAULT_ROLE_PROFILE

    def on_update(self):
        """Update template when membership type changes"""
        if not frappe.flags.in_migrate:
            self.update_dues_schedule_template()
        self.enforce_single_default()

    def enforce_single_default(self):
        """Enforce that at most one Membership Type is the default for new members.

        `default_for_new_members` must be exclusive: when this type is saved with the
        flag set, clear it on every other type. Previously this invariant was enforced
        ONLY client-side (membership_type.js's frappe.confirm handler), so a type
        created/updated via the REST API, Data Import, or bench console could leave
        multiple simultaneous defaults -- a "business logic must be server-side"
        (CLAUDE.md) gap that the `members_without_dues_schedule` report and any
        default-type lookup could then read ambiguously.
        """
        if not self.default_for_new_members:
            return

        other_defaults = frappe.get_all(
            "Membership Type",
            filters={"default_for_new_members": 1, "name": ["!=", self.name]},
            pluck="name",
        )
        for other in other_defaults:
            frappe.db.set_value("Membership Type", other, "default_for_new_members", 0)

    def update_dues_schedule_template(self):
        """Check the dues schedule template at every save, and copy a changed minimum to it.

        A save of the type never changes the price of its template (#4972). The minimum on the template is
        a read-only copy of the one here, so it follows when staff change that.

        A template the schedule controller refuses to save (e.g. a progressive template saved
        before #3944 whose lower threshold is not below its reference income, #4314) must fail
        THIS save with a message naming the template. Swallowing it left the template un-updated
        and the user with no sign of it.
        """
        if not self.dues_schedule_template:
            return

        template = frappe.get_doc("Membership Dues Schedule", self.dues_schedule_template)

        try:
            if self.has_value_changed("minimum_amount"):
                template.save()
            else:
                template.load_doc_before_save()  # its checks compare with what is stored
                template.validate()
        except frappe.ValidationError as e:
            frappe.throw(
                _("Dues schedule template {0} could not be updated: {1}").format(
                    template.name, frappe.utils.strip_html_tags(str(e))
                )
            )
        self._report_other_period_of_template(template)

    def validate_billing_period(self):
        # Legacy period fields have been removed
        # All references now use billing_period and billing_period_in_months directly
        # Note: billing_period is now optional - if not set, the linked Dues Schedule Template
        # defines the billing frequency

        # Skip validation during migration if new fields are not available
        if frappe.flags.in_migrate or not hasattr(self, "billing_period"):
            return

        # Ensure billing_period_in_months is set for custom periods
        if self.billing_period == "Custom" and not self.billing_period_in_months:
            frappe.throw(_("Billing Period in Months is required for Custom billing period"))

        # Clear billing_period_in_months for non-custom periods
        if self.billing_period and self.billing_period != "Custom":
            self.billing_period_in_months = None

    def validate_amount(self):
        # Ensure minimum amount is positive
        if flt(self.minimum_amount) < 0:
            frappe.throw(_("Minimum amount cannot be negative"))

        # Round monetary amounts to 2 decimal places
        if hasattr(self, "minimum_amount"):
            self.minimum_amount = flt(self.minimum_amount, 2)

    # Updated to use dues schedule system

    # Updated to use dues schedule system

    def get_or_create_membership_item(self):
        """Get or create an Item for membership"""
        # Check for explicitly configured membership item first
        if hasattr(self, "membership_item") and self.membership_item:
            if DocumentExistenceValidator.check_document_exists("Item", self.membership_item):
                return self.membership_item
            else:
                frappe.log_error(
                    f"Membership Type '{self.name}' references non-existent item '{self.membership_item}'",
                    "Membership Type Configuration Error",
                )

        # Check if a membership item already exists using exact naming convention
        expected_item_code = f"MEM-{self.membership_type_name}".upper().replace(" ", "-")
        if DocumentExistenceValidator.check_document_exists("Item", expected_item_code):
            return expected_item_code

        # Check for item with exact membership item name
        expected_item_name = f"{self.membership_type_name} Membership"
        existing_item = frappe.db.get_value(
            "Item", {"item_name": expected_item_name, "item_group": "Membership"}, "name"
        )

        if existing_item:
            return existing_item

        # Ensure the "Memberships" Item Group exists before creating the item.
        # Previously this was only a comment ("Create this item group if it
        # doesn't exist") with no implementation, so item creation failed with a
        # LinkValidationError whenever the group was absent (e.g. fresh sites or
        # test isolation), surfacing as "Unable to create membership item".
        if not frappe.db.exists("Item Group", "Memberships"):
            memberships_group = frappe.get_doc(
                {
                    "doctype": "Item Group",
                    "item_group_name": "Memberships",
                    "parent_item_group": "All Item Groups",
                    "is_group": 0,
                }
            )
            # Security: idempotent creation of a fixed master Item Group for
            # membership-item provisioning; runs in approval/background/service
            # flows where the acting user may lack Item Group create rights. The
            # group name is static (no user input), so bypassing perms is safe.
            memberships_group.insert(ignore_permissions=True)

        # Create a new item for membership
        item = frappe.new_doc("Item")
        item.item_name = f"{self.membership_type_name} Membership"
        item.item_code = f"MEM-{self.membership_type_name}".upper().replace(" ", "-")
        item.item_group = "Memberships"
        item.is_stock_item = 0
        item.include_item_in_manufacturing = 0
        item.is_service_item = 1
        # Removed: item.is_legacy_item = 1  # Not needed with dues schedule system

        # Get company from Verenigingen Settings instead of global defaults
        company = resolve_company(required=False)

        # Set item defaults. default_warehouse is "" rather than None on purpose:
        # _set_defaults() fills child rows too and only skips a value that is not
        # None, so None here is replaced by the acting user's default warehouse —
        # which ERPNext then rejects if it belongs to a different company. This is
        # a service item (is_stock_item = 0), so it wants no warehouse at all.
        item.append(
            "item_defaults",
            {"company": company, "default_warehouse": ""},
        )

        item.flags.ignore_mandatory = True
        # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
        item_result = secure_document_operation(
            operation="insert",
            doc=item,
            justification=f"Create membership item for membership type {self.membership_type_name}",
            required_permissions=["Item:create"],
        )

        if not item_result.success:
            # secure_document_operation turns every exception into success=False, so
            # a validation failure used to be reported as a permission problem.
            reason = "; ".join(str(error) for error in item_result.errors)
            frappe.throw(
                _("Unable to create membership item: {0}").format(reason)
                if reason
                else _("Unable to create membership item. Please check permissions or create manually.")
            )
            return None

        frappe.msgprint(_("Item {0} created for membership type").format(item.name))
        return item.name

    def _contribution_options_without_template(self):
        """No plan (or one that cannot be read): the only amount that is known is the minimum (#4975)."""
        minimum = flt(self.minimum_amount)
        return {
            "mode": "Calculator",
            "minimum": minimum,
            "suggested": minimum,
            "maximum": minimum * 10,
            "calculator": {
                "enabled": True,
                "percentage": 0.75,
                "description": "We suggest 0.75% of your monthly net income",
            },
            "tiers": [],
            "quick_amounts": [],
        }

    def get_contribution_options(self):
        """Get contribution options from the dues schedule template"""
        if not self.dues_schedule_template:
            return self._contribution_options_without_template()

        try:
            template = frappe.get_doc("Membership Dues Schedule", self.dues_schedule_template)

            # Get all configuration from the template
            suggested = flt(template.suggested_amount)
            minimum = flt(template.minimum_amount)
            options = {
                "mode": template.contribution_mode or "Income-Based",
                "minimum": minimum,
                "suggested": suggested,
                "maximum": suggested * 10 if suggested > 0 else 0,
                "calculator": {
                    "enabled": (
                        template.enable_income_calculator
                        if hasattr(template, "enable_income_calculator")
                        else True
                    ),
                    "percentage": (
                        template.income_percentage_rate
                        if hasattr(template, "income_percentage_rate")
                        else 0.75
                    ),
                    "description": (
                        template.calculator_description if hasattr(template, "calculator_description") else ""
                    ),
                },
                "tiers": [],
                "quick_amounts": [],
            }

            # Add tiers if available
            if hasattr(template, "predefined_tiers") and template.predefined_tiers:
                for tier in template.predefined_tiers:
                    options["tiers"].append(
                        {
                            "name": tier.tier_name,
                            "display_name": tier.display_name,
                            "amount": tier.amount,
                            "description": tier.description,
                            "requires_verification": getattr(tier, "requires_verification", 0),
                            "is_default": getattr(tier, "is_default", 0),
                            "display_order": getattr(tier, "display_order", 0) or 0,
                        }
                    )

            # Generate quick amounts for calculator mode
            if options["mode"] in ["Calculator", "Both"]:
                multipliers = [0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 5.0]
                for multiplier in multipliers:
                    amount = options["suggested"] * multiplier
                    if amount >= options["minimum"]:
                        options["quick_amounts"].append(
                            {
                                "multiplier": multiplier,
                                "amount": amount,
                                "label": f"{int(multiplier * 100)}%" if multiplier != 1.0 else "Suggested",
                                "is_default": multiplier == 1.0,
                            }
                        )

            # Add Progressive mode configuration if applicable
            if options["mode"] == "Progressive":
                options["progressive"] = {
                    "reference_income": (
                        template.progressive_reference_income
                        if hasattr(template, "progressive_reference_income")
                        else 0
                    ),
                    "lower_threshold": (
                        template.progressive_lower_threshold
                        if hasattr(template, "progressive_lower_threshold")
                        else 0
                    ),
                    "formula_description": (
                        template.progressive_formula_description
                        if hasattr(template, "progressive_formula_description")
                        else ""
                    ),
                    "standard_dues": options["suggested"],
                }

            return options

        except Exception as e:
            frappe.log_error(f"Error getting contribution options: {str(e)}", "Membership Type")
            return self._contribution_options_without_template()

    def after_insert(self):
        """Create dues schedule template after membership type creation"""
        # Skip during migration to avoid validation issues
        if not frappe.flags.in_migrate:
            self.create_dues_schedule_template()

    def create_dues_schedule_template(self):
        """Get or create the dues schedule template for this membership type

        Uses fixture-based templates first, falls back to creation only if needed.
        Standardizes on '[Type] Membership Template' naming pattern.
        """
        # First, check if fixture template exists (preferred pattern)
        fixture_template_name = f"{self.membership_type_name} Template"
        if DocumentExistenceValidator.check_document_exists(
            "Membership Dues Schedule", fixture_template_name
        ):
            # Update membership type to use fixture template
            if self.dues_schedule_template != fixture_template_name:
                frappe.db.set_value(
                    "Membership Type", self.name, "dues_schedule_template", fixture_template_name
                )
            return fixture_template_name

        # Check if any template already exists for this membership type
        existing_template = frappe.db.get_value(
            "Membership Dues Schedule", {"membership_type": self.name, "is_template": 1}, "name"
        )

        if existing_template:
            # Use existing template
            return existing_template
        else:
            # Only create if no fixture and no existing template found
            template = frappe.new_doc("Membership Dues Schedule")
            template.is_template = 1
            # Use fixture naming pattern for consistency
            template.schedule_name = fixture_template_name
            template.membership_type = self.name
            template.status = "Active"
            # Nobody gave a price yet. A price below the minimum would refuse every application.
            template.suggested_amount = template.dues_rate = max(STARTING_AMOUNT, flt(self.minimum_amount))

        template.update(starting_billing_terms(self))
        if not template.contribution_mode:
            template.contribution_mode = "Income-Based"  # Only set default if not already set
        template.auto_generate = 1  # Always ensure auto_generate is enabled
        template.status = "Active"  # Always ensure template is active

        template.insert()
        # Link template back to membership type
        self.dues_schedule_template = template.name
        self.save()
        self._ask_to_check_new_template(template)

        return template.name

    def _ask_to_check_new_template(self, template):
        link = get_link_to_form("Membership Dues Schedule", template.name)
        amount = fmt_money(template.dues_rate, currency=template.currency)
        if self.billing_period == NO_DUES_SCHEDULE_BILLING_PERIOD:  # no schedule, so no frequency to name
            message = _(
                "The dues schedule template {0} starts with an amount of {1}. Check it, also for a free type."
            ).format(link, amount)
        else:
            message = _(
                "The dues schedule template {0} starts with an amount of {1} and billing frequency {2}. "
                "Check both, also for a free type."
            ).format(link, amount, _frequency_label(*_billing_terms(template)))
        frappe.msgprint(message)

    def _report_other_period_of_template(self, template):
        """Say it when new members are billed on another period than the type names (#5054).

        Only a message: the frequency of the template is a choice of staff, and it is what counts.
        """
        of_type = frequency_from_membership_type(self.billing_period, self.billing_period_in_months)
        of_template = _billing_terms(template)
        if not of_type or not template.billing_frequency:  # one of the two names no period
            return
        if get_periods_per_year(*of_type) == get_periods_per_year(*of_template):
            return
        frappe.msgprint(
            _(
                "This membership type has billing period {0}, but its dues schedule template {1} has billing "
                "frequency {2}. New members are billed as the template says. Nothing was changed: change the "
                "template if that is not right. Existing members keep their own dues schedule."
            ).format(
                _frequency_label(*of_type),
                get_link_to_form("Membership Dues Schedule", template.name),
                _frequency_label(*of_template),
            )
        )

    @frappe.whitelist()
    @standard_api(operation_type=OperationType.MEMBER_DATA)
    def get_dues_schedule_template(self):
        """Get the dues schedule template for this membership type"""
        if self.dues_schedule_template:
            return self.dues_schedule_template

        # Try to find existing template
        template_name = frappe.db.get_value(
            "Membership Dues Schedule", {"membership_type": self.name, "is_template": 1}, "name"
        )

        if template_name:
            self.dues_schedule_template = template_name
            self.save()
            return template_name

        # Create new template
        return self.create_dues_schedule_template()


# Updated to use dues schedule system


@frappe.whitelist()
@standard_api(operation_type=OperationType.MEMBER_DATA)
def get_membership_contribution_options(membership_type_name: str):
    """Get contribution options for a specific membership type"""
    membership_type = frappe.get_doc("Membership Type", membership_type_name)
    return membership_type.get_contribution_options()


@frappe.whitelist()
@standard_api(operation_type=OperationType.MEMBER_DATA)
def create_dues_schedule_template(membership_type_name: str):
    """Whitelisted wrapper around the `create_dues_schedule_template` doc method.

    The form's "Create Dues Schedule Template" button calls this module-level
    endpoint by name. The doc method itself is left undecorated because it also
    runs internally during validate (after_insert); decorating it would impose
    API security checks on that internal call.
    """
    membership_type = frappe.get_doc("Membership Type", membership_type_name)
    return membership_type.create_dues_schedule_template()


@frappe.whitelist()
@standard_api(operation_type=OperationType.UTILITY)
def get_template_query():
    """Query function for dues schedule template filter"""
    return {"filters": [["Membership Dues Schedule", "is_template", "=", 1]]}
