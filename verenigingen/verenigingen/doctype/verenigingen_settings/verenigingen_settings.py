# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from verenigingen.utils.constants import Roles
from verenigingen.utils.email_addresses import check_email_addresses
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api, standard_api


class VerenigingenSettings(Document):
    def validate(self):
        self._keep_issued_member_id_counter()
        self.validate_national_board_chapter_change()
        self.validate_donation_accounts()
        self.validate_grace_period_settings()  # Moved from hooks.py
        self.validate_application_retention_days()
        self.validate_chapter_dues_accounts()
        self.validate_creation_user()
        self.validate_age_bands()
        for field in ("support_email", "stuck_schedule_notification_emails"):
            check_email_addresses(self, field)
        self._check_deprecated_email_fields()
        self.validate_online_donation_limits()

    def validate_online_donation_limits(self):
        """Never-saved limits get their defaults; stored ones must make sense.

        A Single keeps no row for a field nobody saved, and loads it as 0, so the first unrelated
        save would store 0 ("no limit"). A field with no stored row is therefore given its default
        here. Once a row exists, 0 or empty is staff's choice (no maximum / any amount above 0).
        """
        from verenigingen.services.donation.public_donation_service import (
            ONLINE_DONATION_DEFAULT_MAXIMUM,
            ONLINE_DONATION_DEFAULT_MINIMUM,
            has_stored_single_value,
        )

        for fieldname, default in (
            ("online_donation_minimum_amount", ONLINE_DONATION_DEFAULT_MINIMUM),
            ("online_donation_maximum_amount", ONLINE_DONATION_DEFAULT_MAXIMUM),
        ):
            if not has_stored_single_value(fieldname) and not flt(self.get(fieldname)):
                self.set(fieldname, default)
        minimum = flt(self.online_donation_minimum_amount)
        maximum = flt(self.online_donation_maximum_amount)
        if minimum < 0 or maximum < 0:
            frappe.throw(_("The online donation limits cannot be negative."))
        if maximum and maximum < minimum:
            frappe.throw(_("The online donation maximum cannot be lower than the minimum."))

    def validate_age_bands(self):
        """The consent and warning bands must be set; a 0 would make every age check a config error (#4032).

        They are NOT compared with the minimum ages: a minimum above a band just makes that band inert.
        """
        for field in ("parental_consent_below_age", "warn_below_age"):
            if cint(self.get(field)) < 1:
                frappe.throw(_("{0} must be at least 1").format(self.meta.get_label(field)))
        if cint(self.parental_consent_below_age) > cint(self.warn_below_age):
            frappe.throw(_("Parental Consent Below Age cannot be higher than Warn Below Age"))

    def _keep_issued_member_id_counter(self):
        """Never write a stale ``last_member_id`` back (#2316).

        The field is read-only and owned by ``MemberIDManager.get_next_member_id``,
        but a Single save rewrites every field from the in-memory doc, so a form
        loaded before IDs were issued would roll the counter back and let them be
        issued again. Re-read the issued value here so a stale doc cannot write it
        back. The FOR UPDATE mirrors the issuer's lock; it is NOT claimed to make
        read-and-write atomic against a concurrent issuer (a concurrent issuer can
        still hit a deadlock here, see #2339).
        """
        row = frappe.db.sql(
            "SELECT value FROM `tabSingles` WHERE doctype = %s AND field = 'last_member_id' FOR UPDATE",
            (self.doctype,),
        )
        # NULL or '' (an empty Singles value) carries no counter: keep the doc's value.
        if row and row[0][0] not in (None, ""):
            self.last_member_id = cint(row[0][0])

    def on_update(self):
        from verenigingen.utils.document_categories import sync_category_options_to_doctypes

        # #3834: the resync first. The category sync commits, and the new national chapter
        # must not be committed before the seat holders' profiles go with it.
        self._resync_national_board_seat_holders()
        sync_category_options_to_doctypes()

    def validate_national_board_chapter_change(self):
        """Choosing the national chapter decides whose seats grant the national profiles.

        Financial Manager can write this Single, so without a role check repointing it
        at an ordinary chapter would hand that chapter's seat holders the National Board
        Member profile (#1626). Only the Verenigingen Administrator role may change it
        (maintainer ruling on #1626: the Verenigingen Administrator and Verenigingen System
        Administrator profiles carry it; a bare System Manager does not).
        The Administrator user holds every role, so it needs no special case.
        """
        if self.is_new() or frappe.flags.in_install or frappe.flags.in_patch or frappe.flags.in_migrate:
            return
        if not self.has_value_changed("national_board_chapter"):
            return
        if Roles.VERENIGINGEN_ADMIN in frappe.get_roles():
            return
        frappe.throw(
            _("Only a Verenigingen Administrator can change the national board chapter."),
            frappe.PermissionError,
        )

    def _resync_national_board_seat_holders(self):
        """A new national_board_chapter changes what seats on BOTH chapters confer (#1660)."""
        if not self.has_value_changed("national_board_chapter"):
            return
        previous = self.get_doc_before_save()
        from verenigingen.services.member.account.user_role_profile_calculator import (
            resync_chapter_seat_holders,
        )

        for chapter in {
            previous.get("national_board_chapter") if previous else None,
            self.national_board_chapter,
        }:
            if chapter:
                failed = resync_chapter_seat_holders(chapter)
                if failed:
                    self._report_failed_resync(chapter, failed)

    def _report_failed_resync(self, chapter, failed):
        users = ", ".join(failed)
        frappe.log_error(
            title="National board chapter change: role profile resync failed",
            message=f"Seat holders of {chapter} whose role profiles could not be recalculated: {users}",
        )
        frappe.msgprint(
            _("Role profiles could not be recalculated for: {0}. They may keep stale access.").format(users),
            indicator="red",
            alert=True,
        )

    def validate_donation_accounts(self):
        """Validate donation account configuration"""
        if self.automate_donation_payment_entries:
            if not self.donations_gl_account:
                frappe.throw(_("Donations GL Account is required when automating donation payment entries"))
            if not self.donation_debit_account:
                frappe.throw(_("Donation Debit Account is required when automating donation payment entries"))

        # Validate that earmarked accounts are different from main donation account
        if self.campaign_donation_account and self.campaign_donation_account == self.donations_gl_account:
            frappe.msgprint(
                _(
                    "Campaign Donation Account should be different from main Donations GL Account for proper fund segregation"
                ),
                indicator="yellow",
            )

        if self.restricted_donation_account and self.restricted_donation_account == self.donations_gl_account:
            frappe.msgprint(
                _(
                    "Restricted Donation Account should be different from main Donations GL Account for proper fund segregation"
                ),
                indicator="yellow",
            )

    def validate_grace_period_settings(self):
        """Validation for grace period settings (moved from hooks.py)"""
        # Validate grace period settings
        if self.default_grace_period_days:
            if self.default_grace_period_days < 1 or self.default_grace_period_days > 180:
                frappe.throw(_("Default grace period days must be between 1 and 180 days"))

        if self.grace_period_notification_days:
            if self.grace_period_notification_days < 1 or self.grace_period_notification_days > 30:
                frappe.throw(_("Grace period notification days must be between 1 and 30 days"))

    def validate_application_retention_days(self):
        """The confirmation window and purge age of membership applications (#4249). A blank (0) field
        means "never set" and reads as the default, so only a filled-in value is bounded. The purge
        holds the applicant's personal data, so its upper bound is the retention limit."""
        for field, label, upper in (
            ("application_confirmation_days", _("Application confirmation window"), 30),
            ("application_purge_days", _("Application purge age"), 90),
        ):
            value = self.get(field)
            if value and not 1 <= cint(value) <= upper:
                frappe.throw(_("{0} must be between 1 and {1} days").format(label, upper))

    def validate_chapter_dues_accounts(self):
        """Validate chapter dues allocation account configuration.

        Note: dues_income_account (source) was moved to Verenigingen Payments Settings.
        This validation only checks the chapter/national split accounts in this DocType.
        """
        has_chapter_account = getattr(self, "chapter_dues_income_account", None)
        has_national_account = getattr(self, "national_dues_income_account", None)

        # Validate accounts are different if both are configured
        if has_chapter_account and has_national_account:
            if has_chapter_account == has_national_account:
                frappe.throw(
                    _(
                        "Chapter Dues Income Account and National Dues Income Account "
                        "cannot be the same account ({0})"
                    ).format(has_chapter_account)
                )

        # Validate default split percentage if configured
        if getattr(self, "default_chapter_split_percentage", None):
            default_pct = float(self.default_chapter_split_percentage)
            if default_pct < 0 or default_pct > 100:
                frappe.throw(_("Default Chapter Split Percentage must be between 0 and 100"))

    def validate_creation_user(self):
        """Ensure Creation User resolves to a real, enabled account.

        creation_user (verenigingen/utils/secure_operations.py:get_system_user_for_operation)
        is the account many flows escalate to when the acting user lacks direct create
        permission -- donor->customer sync, membership/volunteer application intake,
        the chapter-join portal, and public donation handling all go through it. The
        Link fieldtype only checks existence at the moment THIS document is saved; it
        does not notice the target User being disabled, or deleted, afterwards, so a
        value that was valid when set can go stale silently (#711). Catch both cases
        here with a clear message instead of letting every future escalation attempt
        fail with a generic, hard-to-trace ConfigurationError.
        """
        if not self.creation_user:
            return  # reqd:1 already enforces this; nothing further to check.

        if not frappe.db.exists("User", self.creation_user):
            frappe.throw(
                _("Creation User '{0}' does not exist. Configure an existing, enabled User.").format(
                    self.creation_user
                )
            )

        if not frappe.db.get_value("User", self.creation_user, "enabled"):
            frappe.throw(
                _("Creation User '{0}' is disabled. Configure an enabled User.").format(self.creation_user)
            )

        # #3544: the named user can never log in interactively, so it must not be a human admin.
        # Administrator is exempt: it is the install-time default and is never locked.
        if self.creation_user != "Administrator":
            from verenigingen.setup.webhook_user_setup import holds_system_manager

            if holds_system_manager(self.creation_user):
                frappe.throw(
                    _(
                        "Creation User '{0}' holds the System Manager role. The Creation User is a "
                        "service account that is locked against interactive login; choose a dedicated "
                        "service user instead."
                    ).format(self.creation_user)
                )

    def _check_deprecated_email_fields(self):
        """Show deprecation warnings for fields now managed by Verenigingen Email Configuration.

        These fields have been migrated to the Verenigingen Email Configuration DocType which provides:
        - Centralized email enable/disable control
        - Per-notification-type settings
        - Cooldown tracking per recipient
        - Better recipient management with role-based and fixed policies

        Note: financial_admin_emails moved to Verenigingen Payments Settings.
        """
        deprecated_fields = {
            "stuck_schedule_notification_emails": "system_stuck_schedules",
        }

        deprecated_used = []
        for field, replacement in deprecated_fields.items():
            value = getattr(self, field, None)
            if value:
                deprecated_used.append(
                    f"<li><b>{field}</b> → Verenigingen Email Configuration: {replacement}</li>"
                )

        if deprecated_used:
            frappe.msgprint(
                _(
                    "<p>The following email notification fields are deprecated and now managed "
                    "via <b>Verenigingen Email Configuration</b>:</p><ul>{0}</ul>"
                    "<p>Please update your notification settings in Verenigingen Email Configuration and "
                    "clear these fields to remove this warning.</p>"
                ).format("".join(deprecated_used)),
                title=_("Deprecated Email Settings"),
                indicator="orange",
            )


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_organization_email_domain():
    """Get organization email domain setting for user creation"""
    settings = frappe.get_single("Verenigingen Settings")
    return {"organization_email_domain": getattr(settings, "organization_email_domain", None)}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def validate_donation_configuration():
    """Validate donation system configuration"""
    settings = frappe.get_single("Verenigingen Settings")
    validation_results = {"status": "success", "warnings": [], "errors": [], "configuration": {}}

    # Check basic donation settings
    validation_results["configuration"][
        "automate_donation_payment_entries"
    ] = settings.automate_donation_payment_entries
    # default_donation_type was removed from the doctype (the data model now uses
    # Donation.donation_purpose_type), so guard the read like default_donor_type
    # below — direct attribute access raises AttributeError on a missing field.
    validation_results["configuration"]["default_donation_type"] = getattr(
        settings, "default_donation_type", None
    )
    validation_results["configuration"]["default_donor_type"] = getattr(settings, "default_donor_type", None)

    # Check account configuration
    if settings.automate_donation_payment_entries:
        if not settings.donations_gl_account:
            validation_results["errors"].append("Donations GL Account is not configured")
        if not settings.donation_debit_account:
            validation_results["errors"].append("Donation Debit Account is not configured")

    # Check ANBI configuration
    anbi_amount = getattr(settings, "anbi_minimum_reportable_amount", None)
    if not anbi_amount:
        validation_results["warnings"].append("ANBI minimum reportable amount is not configured")

    # Check earmarked accounts
    if not getattr(settings, "campaign_donation_account", None):
        validation_results["warnings"].append(
            "Campaign Donation Account not configured - campaign earmarking will not create separate GL entries"
        )

    if not getattr(settings, "restricted_donation_account", None):
        validation_results["warnings"].append(
            "Restricted Donation Account not configured - specific goal earmarking will not create separate GL entries"
        )

    # Note: Donation Type DocType was removed - no longer checking for it

    # Check Donor Type exists
    if not getattr(settings, "default_donor_type", None):
        donor_types = frappe.get_all("Donor Type", limit=1)
        if donor_types:
            validation_results["warnings"].append(
                "Default Donor Type not set - new donors will need manual type assignment"
            )
        else:
            validation_results["errors"].append(
                "No Donor Types exist - create donor types before accepting donations"
            )

    if validation_results["errors"]:
        validation_results["status"] = "error"
    elif validation_results["warnings"]:
        validation_results["status"] = "warning"

    return validation_results
