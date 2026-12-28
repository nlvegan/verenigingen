# Webhook User Setup for Verenigingen App
# Creates and configures a secure webhook user during app installation

import re

import frappe

from verenigingen.utils.security.api_security_framework import OperationType, critical_api, high_security_api

WEBHOOK_PROFILE = "Verenigingen Webhook User"

# The address _canonical_webhook_email() mints: webhook-user@<domain>, or the webhook-user-N@<domain>
# that the old counter bug produced.
#
# SECURITY (#1680): the account holds the Verenigingen Webhook User role (read/write/create on
# Customer, Contact, Address, Payment Entry, Journal Entry, Bank Transaction...), so it is only as
# safe as it is unreachable. Measured over HTTP on test_site_5: with the password setup stored,
# POST /api/method/login succeeded and the session read Contact, Customer and User through
# /api/resource. Every gateway webhook (Mollie, ING Checkout, Ponto) only does
# frappe.set_user(webhook_user) in-process, so the account holds NO password or API key and
# refuse_webhook_user_authentication() refuses it on every login and every request.
#
# #3385: setup/__init__.py::create_background_service_user also creates an account holding ONLY this
# role, background.service@verenigingen.local (Verenigingen Settings.creation_user usually names it;
# secure_user_context_with_validation / background_service_context only set_user() it in-process).
# Its fixed literal is matched whole, so a look-alike address is never locked out.
_WEBHOOK_ADDRESS = re.compile(
    r"^(webhook-user(-\d+)?@|background\.service@verenigingen\.local$)", re.IGNORECASE
)


def setup_webhook_user():
    """
    Create and configure a dedicated webhook user with minimal required permissions.

    This function creates a secure webhook user account during app installation to ensure
    production deployments have proper security from day one without manual configuration.

    Returns:
        dict: Status and details of the webhook user setup
    """
    try:
        if frappe.db.get_single_value("Verenigingen Payments Settings", "disable_webhook_user_autosetup"):
            # Escape hatch. Without this there is no supported way to stop the
            # after_migrate hook recreating/re-enabling the account: clearing
            # webhook_user does not help, because generate_webhook_user_email falls
            # through to the canonical address and the setting is rewritten.
            frappe.logger().info("Webhook user auto-setup disabled in Verenigingen Payments Settings")
            return {"success": True, "skipped": True, "message": "Auto-setup disabled in settings"}

        webhook_user_email = generate_webhook_user_email()

        if _setup_wizard_is_pending() and not frappe.db.exists("User", webhook_user_email):
            print("   ⏭️ Webhook user setup deferred until the setup wizard is completed")
            return {"success": True, "deferred": True, "message": "Deferred: setup wizard not completed"}

        print("🔐 Setting up secure webhook user...")

        user_result = create_webhook_user_account(webhook_user_email)
        if not user_result["success"]:
            return user_result

        # Assign the webhook role and role profile
        role_result = assign_webhook_roles(webhook_user_email)
        if not role_result["success"]:
            return role_result

        # Configure the webhook user in Verenigingen Payments Settings
        config_result = configure_webhook_user_in_settings(webhook_user_email)
        if not config_result["success"]:
            return config_result

        print("✅ Webhook user setup completed successfully")
        print(f"   📧 User: {webhook_user_email}")
        print("   🛡️ Role: Verenigingen Webhook User")
        print("   ⚙️ Configured in Verenigingen Payments Settings")
        return {
            "success": True,
            "webhook_user_email": webhook_user_email,
            "message": "Webhook user created and configured successfully",
        }

    except Exception as e:
        error_msg = f"Failed to setup webhook user: {str(e)}"
        frappe.logger().error(error_msg)
        print(f"❌ {error_msg}")
        return {"success": False, "message": error_msg}


def _setup_wizard_is_pending():
    """True on a fresh site: the setup wizard has not run and there is no Company yet (#4730).

    The account's Role Profile carries roles with desk access, so Frappe makes it a System User.
    On migrate, InstalledApplications.update_versions() reads any System User besides Administrator
    as "Frappe's own setup is done", and the wizard then drops its country / currency page and fails.
    A Company also counts as set up: scripted and CI sites get one without the wizard.
    """
    from verenigingen.setup import _resolve_install_company

    return not frappe.is_setup_complete() and not _resolve_install_company()


def ensure_webhook_user_after_wizard(args=None):
    """setup_wizard_success hook: create the user that was deferred while the wizard was pending."""
    ensure_webhook_user()


def holds_system_manager(user):
    """True when the User row itself holds System Manager (a human admin, not a service account)."""
    return bool(
        frappe.db.exists("Has Role", {"parent": user, "parenttype": "User", "role": "System Manager"})
    )


def _settings_named_service_users():
    """The users the settings name as webhook user and as creation / background service user (#3544).

    Whatever their address: both are impersonated in-process only, so neither may hold a session.
    An empty or dangling setting contributes nothing (fail safe: nobody is locked or errors).
    Never returned: Administrator and Guest, and any named user holding System Manager. The
    settings controllers refuse to SAVE such a user (a human admin must never be locked out by
    being named), so a System Manager here is a row saved before that validation existed; it is
    skipped, not locked.
    """
    named = {
        frappe.db.get_single_value("Verenigingen Payments Settings", "webhook_user"),
        frappe.db.get_single_value("Verenigingen Settings", "creation_user"),
    }
    return {
        user
        for user in named
        if user and user not in ("Administrator", "Guest") and not holds_system_manager(user)
    }


def is_webhook_user(user):
    """True for a user the settings name as webhook / creation user (#3544, any address), and for
    the accounts setup creates: those hold the webhook role AND have the address
    `_canonical_webhook_email()` mints (`webhook-user[-N]@<domain>`) or are the background service
    user's fixed address (#3385).

    For the fixed addresses both are required, so a staff user who was granted the role, or who
    merely has a similar address, is never locked out unless the settings name them. Other roles
    are irrelevant on purpose: a webhook user that gained a role (role-profile sync adds some)
    must still never log in.
    """
    if not user or user in ("Administrator", "Guest"):
        return False
    if user in _settings_named_service_users():
        return True
    if not _WEBHOOK_ADDRESS.match(user):
        return False
    return WEBHOOK_PROFILE in frappe.get_roles(user)


def harden_webhook_user():
    """after_migrate: strip every credential from a webhook user that predates #1680.

    Sites set up before then hold an account with a password, and setup keeps the account.
    Reuses the creator's lock: it only deletes the stored password/API secret, the API key, a
    pending reset key and every live session, and leaves the account enabled with its roles.
    Users the settings name (#3544) are locked too, if they exist.
    """
    from verenigingen.setup.public_document_creator_setup import lock_public_creator_credentials

    holders = frappe.get_all(
        "Has Role", filters={"role": WEBHOOK_PROFILE, "parenttype": "User"}, pluck="parent"
    )
    for user in sorted(set(holders) | _settings_named_service_users()):
        if frappe.db.exists("User", user) and is_webhook_user(user):
            lock_public_creator_credentials(user)


def refuse_webhook_user_authentication(login_manager=None):
    """auth_hooks / on_login hook: the webhook user can never hold a session (#1680).

    Refuses exactly as Frappe refuses a wrong password (see #1670's twin of this hook), so a
    refusal is not distinguishable from one. The gateways are unaffected: they switch user
    in-process and never come through here.
    """
    if login_manager is not None:
        if is_webhook_user(login_manager.user):
            # A password set later (reset, admin) must not linger: fail() commits this too.
            from verenigingen.setup.public_document_creator_setup import lock_public_creator_credentials

            lock_public_creator_credentials(login_manager.user)
            login_manager.fail("Invalid login credentials", user=login_manager.user)
    elif is_webhook_user(frappe.session.user):
        raise frappe.AuthenticationError


def ensure_webhook_user():
    """after_migrate entry point: setup_webhook_user() that cannot fail silently.

    setup_webhook_user reports failure by RETURNING {"success": False}, which the
    after_migrate runner ignores, so a failed setup used to leave webhook_user unset
    with only a print. That was survivable while get_service_user fell back to
    Administrator; now every gateway webhook refuses without the user (#1876), so a
    failure leaves an Error Log row. It does not raise: that would abort the hooks
    after it. A deliberate skip (disable_webhook_user_autosetup) is a success.
    """
    result = setup_webhook_user()
    if result.get("skipped"):
        # An operator opted out of autosetup, which is not an opt-out of the consequence: with
        # no enabled webhook user the gateway webhooks refuse. Say so once per migrate.
        from verenigingen.utils.service_user import get_service_user

        if not get_service_user("Verenigingen Payments Settings", "webhook_user", "Webhook user setup"):
            frappe.log_error(
                title="Webhook user missing and autosetup disabled",
                message=(
                    "disable_webhook_user_autosetup is set and Verenigingen Payments Settings."
                    "webhook_user is unset, disabled, deleted or names Administrator, so Mollie, "
                    "ING Checkout and Ponto webhooks will refuse (5xx) until an enabled user is set."
                ),
            )
    elif not result.get("success"):
        frappe.log_error(
            title="Webhook user setup failed",
            message=(
                f"{result.get('message')}\n\nNo enabled webhook user is guaranteed, so Mollie, "
                f"ING Checkout and Ponto webhooks will refuse (5xx) until this is fixed."
            ),
        )
    return result


def generate_webhook_user_email():
    """Resolve the webhook user's email. DETERMINISTIC -- the same site always
    resolves to the same address.

    This used to walk a counter *while the user existed*, so it deliberately
    returned an address that did NOT exist yet. The existence check in
    create_webhook_user_account could therefore never fire, and every run minted a
    fresh user (webhook-user-1@, webhook-user-2@, ...). That made setup_webhook_user
    non-idempotent, which is why it could only ever be wired into after_install and
    why sites that missed that one-shot could never converge.

    Resolution order:
      1. Whatever is already configured in Verenigingen Payments Settings, so an
         existing deployment keeps its identity (and a deleted user is recreated at
         the SAME address rather than beside it).
      2. The canonical webhook-user@<site>.
    """
    canonical = _canonical_webhook_email()

    try:
        configured = frappe.db.get_single_value("Verenigingen Payments Settings", "webhook_user")
        # A setting naming Administrator is never honoured (#1876): get_service_user refuses
        # it, so keeping it would leave every gateway webhook refusing. Fall through to the
        # canonical user, which configure_webhook_user_in_settings then writes.
        if configured and configured != "Administrator":
            # One-time normalisation: `webhook-user-<n>@<this site>` is the fingerprint
            # of the old counter bug. Keeping it would canonicalise that artefact
            # forever and make every future reader re-diagnose it. Only rewrite when
            # the suffixed user does NOT exist -- if it is a live account, moving off
            # it would orphan the identity that documents are attributed to.
            if re.fullmatch(r"webhook-user-\d+@" + re.escape(canonical.split("@", 1)[1]), configured):
                if not frappe.db.exists("User", configured):
                    return canonical
            return configured
    except Exception:
        pass

    return canonical


def _canonical_webhook_email():
    """webhook-user@<site>, with the site name made valid as an email domain."""
    try:
        site_name = frappe.conf.site_name or frappe.local.site
        # Clean the site name for use as an email domain. Dots MUST be preserved
        # (a dot-less domain like "veg11-veganisme-org" fails Frappe's email
        # validation); only underscores (invalid in domains) are replaced, and a
        # ".local" suffix is appended when the site name has no dot at all.
        clean_site = site_name.replace("_", "-")
        if "." not in clean_site:
            clean_site = f"{clean_site}.local"
        return f"webhook-user@{clean_site}"

    except Exception:
        return "webhook-user@verenigingen-app.local"


def create_webhook_user_account(webhook_email):
    """Create the webhook user account with proper security settings.

    The account is created WITHOUT a password (#1680): the gateways only impersonate it
    in-process via frappe.set_user, so nothing ever logs in as it.
    """
    try:
        if frappe.db.exists("User", webhook_email):
            # Converge rather than no-op: get_service_user() treats a DISABLED user
            # exactly like an unset one and returns None (the gateway webhooks then refuse), so
            # leaving it disabled would leave the whole scoped-service-user model off.
            if not frappe.db.get_value("User", webhook_email, "enabled"):
                # Save the doc rather than db_set: db_set bypasses User.on_update, so
                # the role cache is never cleared and no Version row records the
                # change -- an account re-enabled behind an operator's back with no
                # audit trail. Someone may have disabled it deliberately, so this is
                # also logged, and the whole hook can be switched off via
                # Verenigingen Payments Settings.disable_webhook_user_autosetup.
                existing = frappe.get_doc("User", webhook_email)
                existing.enabled = 1
                existing.save(ignore_permissions=True)
                frappe.db.commit()
                frappe.log_error(
                    title="Webhook User Re-enabled by Setup",
                    message=(
                        f"{webhook_email} was disabled and has been re-enabled by "
                        f"setup_webhook_user (runs on every migrate). If this was "
                        f"disabled deliberately, set "
                        f"Verenigingen Payments Settings.disable_webhook_user_autosetup."
                    ),
                )
                print(f"   ✅ Re-enabled existing webhook user: {webhook_email}")
                return {"success": True, "message": f"Webhook user {webhook_email} re-enabled"}

            print(f"   ℹ️ Webhook user {webhook_email} already exists")
            return {"success": True, "message": "Webhook user already exists"}

        # Create user with minimal privileges
        user_doc = frappe.get_doc(
            {
                "doctype": "User",
                "email": webhook_email,
                "first_name": "Webhook",
                "last_name": "User",
                "full_name": "Webhook User",
                "enabled": 1,
                "user_type": "System User",
                "send_welcome_email": 0,  # Don't send welcome email
                "roles": [{"role": "Verenigingen Webhook User"}],
            }
        )

        user_doc.insert(ignore_permissions=True)
        frappe.db.commit()

        print(f"   ✅ Created webhook user: {webhook_email}")
        return {"success": True, "message": f"Webhook user {webhook_email} created"}

    except Exception as e:
        error_msg = f"Failed to create webhook user account: {str(e)}"
        print(f"   ❌ {error_msg}")
        return {"success": False, "message": error_msg}


def assign_webhook_roles(webhook_email):
    """Assign the webhook role and role profile to the user"""
    try:
        user_doc = frappe.get_doc("User", webhook_email)

        # Check if user already has the webhook role
        has_webhook_role = any(role.role == "Verenigingen Webhook User" for role in user_doc.roles)

        if not has_webhook_role:
            # Add the webhook role
            user_doc.append("roles", {"role": "Verenigingen Webhook User"})

        # Set the role profile. Frappe v16 moved role profiles to the
        # `role_profiles` child table; setting the deprecated scalar
        # `role_profile_name` directly is nulled out on save when the child
        # table is empty (User.move_role_profile_name_to_role_profiles). We must
        # append to `role_profiles` instead — User.sync_role_profile_name then
        # repopulates role_profile_name from it for display/verification.
        has_role_profile = any(
            rp.role_profile == "Verenigingen Webhook User" for rp in user_doc.role_profiles
        )
        if not has_role_profile:
            user_doc.append("role_profiles", {"role_profile": "Verenigingen Webhook User"})

        # Ensure the Module Profile exists before linking it. In production the
        # v2_1 sync_module_profiles patch creates it during migrate, but on a fresh
        # site (or a test DB where this setup runs before that patch) the record is
        # absent and assigning a non-existent Module Profile fails User validation.
        # Create it idempotently, mirroring the patch's in_install flag handling
        # (its Module Profile on_update queues a locked background job otherwise).
        if not frappe.db.exists("Module Profile", "Verenigingen Webhook User"):
            from verenigingen.patches.v2_1.sync_module_profiles_safely import sync_module_profiles

            original_in_install = frappe.flags.in_install
            frappe.flags.in_install = True
            try:
                sync_module_profiles()
            finally:
                frappe.flags.in_install = original_in_install
        # The roles themselves, not just the profile row: the profile can gain a role
        # after this user was set up (its fan-out to users is a background job), and a
        # user holding the profile row but not the role was never repaired. A save
        # re-applies the profile's roles. Without them the webhook gateways now refuse
        # to run as anyone else (#1876).
        profile_roles = {r.role for r in frappe.get_doc("Role Profile", "Verenigingen Webhook User").roles}
        needs_profile_roles = not profile_roles <= {r.role for r in user_doc.roles}

        needs_module_profile = user_doc.module_profile != "Verenigingen Webhook User"
        if needs_module_profile:
            user_doc.module_profile = "Verenigingen Webhook User"

        # Save ONLY when something actually changed. This runs on every migrate now,
        # and an unconditional save bumps `modified` and re-fires the whole User
        # on_update chain (role-cache invalidation, field sync, desk settings,
        # chapter permission cleanup) plus Frappe's own share/role work, every time.
        if not (has_webhook_role and has_role_profile) or needs_module_profile or needs_profile_roles:
            user_doc.save(ignore_permissions=True)
            frappe.db.commit()

        print(f"   ✅ Assigned webhook role and profiles to {webhook_email}")
        return {"success": True, "message": "Webhook roles assigned"}

    except Exception as e:
        error_msg = f"Failed to assign webhook roles: {str(e)}"
        print(f"   ❌ {error_msg}")
        return {"success": False, "message": error_msg}


def configure_webhook_user_in_settings(webhook_email):
    """Configure the webhook user in Verenigingen Payments Settings"""
    try:
        # Get or create the payments settings. DocumentExistenceValidator
        # (like frappe.db.exists(dt, dt) underneath it) is unconditionally
        # truthy for a Single, so it can never report "not yet created" here
        # -- check whether it has actually been saved instead (#889).
        if not frappe.db.get_singles_dict("Verenigingen Payments Settings"):
            settings_doc = frappe.get_doc({"doctype": "Verenigingen Payments Settings"})
            settings_doc.insert(ignore_permissions=True)
        else:
            settings_doc = frappe.get_doc("Verenigingen Payments Settings", "Verenigingen Payments Settings")

        # Only save when it actually changes -- this runs on every migrate, and an
        # unconditional save bumps `modified` on the Single and re-runs its validate()
        # each time.
        if settings_doc.webhook_user != webhook_email:
            settings_doc.webhook_user = webhook_email
            settings_doc.save(ignore_permissions=True)
            frappe.db.commit()

        print(f"   ✅ Configured {webhook_email} in Verenigingen Payments Settings")
        return {"success": True, "message": "Webhook user configured in settings"}

    except Exception as e:
        error_msg = f"Failed to configure webhook user in settings: {str(e)}"
        print(f"   ❌ {error_msg}")
        return {"success": False, "message": error_msg}


def verify_webhook_user_setup():
    """
    Verify that the webhook user is properly set up and configured.

    Returns:
        dict: Verification results showing setup status
    """
    try:
        print("🔍 Verifying webhook user setup...")

        verification = {
            "settings_exist": False,
            "webhook_user_configured": False,
            "webhook_user_exists": False,
            "webhook_user_has_role": False,
            "webhook_user_has_profile": False,
            "setup_complete": False,
        }

        # Check if Verenigingen Payments Settings exists. frappe.db.exists(dt,
        # dt) is unconditionally truthy for a Single (#889); check whether it
        # has actually been saved instead, so this diagnostic reflects real
        # configuration state.
        if frappe.db.get_singles_dict("Verenigingen Payments Settings"):
            verification["settings_exist"] = True

            # Check if webhook user is configured
            settings = frappe.get_doc("Verenigingen Payments Settings", "Verenigingen Payments Settings")
            webhook_user = getattr(settings, "webhook_user", None)

            if webhook_user:
                verification["webhook_user_configured"] = True

                # Check if webhook user exists
                if frappe.db.exists("User", webhook_user):
                    verification["webhook_user_exists"] = True

                    # Check if user has proper role
                    user_doc = frappe.get_doc("User", webhook_user)
                    has_role = any(role.role == "Verenigingen Webhook User" for role in user_doc.roles)
                    verification["webhook_user_has_role"] = has_role

                    # Check if user has proper role profile
                    has_profile = user_doc.role_profile_name == "Verenigingen Webhook User"
                    verification["webhook_user_has_profile"] = has_profile

                    verification["webhook_user_email"] = webhook_user

        # Determine if setup is complete
        verification["setup_complete"] = (
            verification["settings_exist"]
            and verification["webhook_user_configured"]
            and verification["webhook_user_exists"]
            and verification["webhook_user_has_role"]
            and verification["webhook_user_has_profile"]
        )

        status = "✅ Complete" if verification["setup_complete"] else "❌ Incomplete"
        print(f"   🔍 Webhook user setup verification: {status}")

        return {
            "success": True,
            "verification": verification,
            "setup_complete": verification["setup_complete"],
        }

    except Exception as e:
        error_msg = f"Failed to verify webhook user setup: {str(e)}"
        print(f"   ❌ {error_msg}")
        return {"success": False, "message": error_msg}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def setup_webhook_user_manual():
    """Manual API endpoint to setup webhook user (for development/troubleshooting)"""
    try:
        result = setup_webhook_user()
        return result
    except Exception as e:
        return {"success": False, "message": str(e)}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def verify_webhook_user_setup_manual():
    """Manual API endpoint to verify webhook user setup"""
    try:
        result = verify_webhook_user_setup()
        return result
    except Exception as e:
        return {"success": False, "message": str(e)}


def get_webhook_credentials_for_display():
    """
    Get webhook user credentials for display in setup instructions.

    Note: This only returns the email, not the password for security reasons.
    The password is only shown during initial setup.

    Returns:
        dict: Webhook user information for display
    """
    try:
        # frappe.db.exists(dt, dt) is unconditionally truthy for a Single
        # (#889); check whether it has actually been saved instead.
        if not frappe.db.get_singles_dict("Verenigingen Payments Settings"):
            return {"success": False, "message": "Verenigingen Payments Settings not configured"}

        settings = frappe.get_doc("Verenigingen Payments Settings", "Verenigingen Payments Settings")
        webhook_user = getattr(settings, "webhook_user", None)

        if not webhook_user:
            return {"success": False, "message": "No webhook user configured"}

        from verenigingen.utils.validation_utilities import DocumentExistenceValidator

        if not DocumentExistenceValidator.validate_document_exists(
            "User", webhook_user, throw_on_error=False
        ):
            return {"success": False, "message": "Configured webhook user does not exist"}

        return {
            "success": True,
            "webhook_user_email": webhook_user,
            "message": "Webhook user is configured and active",
        }

    except Exception as e:
        return {"success": False, "message": str(e)}


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def get_webhook_credentials_manual():
    """Manual API endpoint to get webhook credentials for display"""
    try:
        result = get_webhook_credentials_for_display()
        return result
    except Exception as e:
        return {"success": False, "message": str(e)}
