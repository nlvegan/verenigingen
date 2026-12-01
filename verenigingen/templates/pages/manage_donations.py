"""
Manage Donations Portal Page
Allows donors to view and manage their recurring donations
"""

import frappe
from frappe import _
from frappe.utils import flt, today

from verenigingen.utils.member_portal_utils import set_no_member_context

# Import standardized member utilities
from verenigingen.utils.member_utils import (
    get_current_user_member_doc,
    get_current_user_member_name,
    get_current_user_member_name_required,
    require_login,
)

# Import security framework for proper API protection
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    self_service_api,
)
from verenigingen.utils.validation_utilities import DateRangeValidator
from verenigingen.verenigingen_payments.utils.mollie_customer_id_list import (
    split_mollie_customer_ids,
)

# Tri-state result of get_recurring_donation_state(). UNKNOWN means the state could
# NOT be established -- typically because Mollie was unreachable -- and is
# deliberately not the same answer as INACTIVE: collapsing the two hides a healthy
# recurring donation from the donor's portal, where it reads as "already cancelled".
RECURRING_STATE_ACTIVE = "active"
RECURRING_STATE_INACTIVE = "inactive"
RECURRING_STATE_UNKNOWN = "unknown"


def get_member_donor_names(member_name):
    """Names of the Donors linked to this Member (``Donor.member``).

    The portal keys ownership on this link, not on ``Donation.donor_email == Member.email``:
    a typed e-mail proves nothing, so a guest's gift under the member's e-mail is not the
    member's (#3288).
    """
    return frappe.get_all("Donor", filters={"member": member_name}, pluck="name")


def get_context(context):
    """Get context for manage donations page"""
    require_login()

    context.no_cache = 1
    context.show_sidebar = True
    context.title = _("Manage Donations")

    # Ensure CSRF token is available
    context.csrf_token = frappe.session.csrf_token

    # Get member record using standardized utility. An account with no linked Member gets the
    # "not linked" banner, not an error page (#2207).
    if not get_current_user_member_name():
        set_no_member_context(context)
        return context
    context.member = get_current_user_member_doc()

    # Get donation summary statistics. The helper no longer swallows (#593), so the
    # failure is handled here instead: a donor looking at "€0.00 donated" cannot
    # tell that from a query that blew up, and this page is where they would act
    # on it. The zeros are gone entirely -- the template hides the block and shows
    # the notice below.
    try:
        context.donation_summary = get_donation_summary(context.member.name)
    except Exception as e:
        frappe.log_error(f"Error getting donation summary: {str(e)}", "Manage Donations")
        context.donation_summary = None
        context.error_message = _(
            "Your donation overview could not be loaded. Please refresh the page, or contact support if the problem persists."
        )

    # Get active recurring donations
    context.recurring_donations = get_recurring_donations(context.member.name)

    # Get recent donation history (last 10 donations)
    context.recent_donations = get_recent_donations(context.member.name, limit=10)

    return context


def get_donation_summary(member_name):
    """Get donation summary statistics for a member"""
    # No `except` here on purpose. get_donation_stats() below already returns
    # {"error": ...} on failure -- the inner swallow made it answer
    # {"status": "success", "data": {zeros}} instead -- and get_context() now
    # degrades the page rather than showing the donor €0.00 donated (#593).
    # Get all donations for this member (by the Donor -> Member link, #3288)
    if not frappe.db.exists("Member", member_name):
        # An unknown member is an error, not "no donations" (the query-failure contract, #593).
        raise frappe.DoesNotExistError(_("Member {0} not found").format(member_name))
    donor_names = get_member_donor_names(member_name)

    donations = (
        frappe.get_all(
            "Donation",
            filters={"donor": ["in", donor_names]},
            fields=["name", "amount", "status", "paid", "donation_date", "recurring_origin_donation"],
        )
        if donor_names
        else []
    )

    total_donated = 0
    total_donations = len(donations)
    active_recurring = 0

    for donation in donations:
        if donation.paid:
            total_donated += flt(donation.amount)

        # A charge donation (recurring_origin_donation set) is a past
        # payment under the origin's subscription, not a subscription of
        # its own -- same distinction get_recurring_donations makes, so
        # this count matches the list rendered below it on the page.
        if donation.status == "Recurring" and not donation.recurring_origin_donation:
            # Count everything not CONFIRMED inactive, so this counter agrees
            # with the list get_recurring_donations() renders next to it.
            if get_recurring_donation_state(donation.name) != RECURRING_STATE_INACTIVE:
                active_recurring += 1

    return {
        "total_donated": total_donated,
        "total_donations": total_donations,
        "active_recurring": active_recurring,
    }


def get_recurring_donations(member_name):
    """Get active recurring donations for a member"""
    try:
        donor_names = get_member_donor_names(member_name)
        if not donor_names:
            return []

        # Get recurring donations that are still active
        recurring_donations = frappe.get_all(
            "Donation",
            filters={
                "donor": ["in", donor_names],
                "status": "Recurring",
                # A donation created from a subscription charge is a past gift,
                # not a standing arrangement the donor can cancel. Without this
                # a monthly donor accumulates one identical row per charge.
                "recurring_origin_donation": ["is", "not set"],
            },
            fields=[
                "name",
                "amount",
                "donation_date",
                "recurring_frequency",
                "mode_of_payment",
                "fund_designation",
                "mollie_subscription_id",
                "paid",
            ],
            order_by="donation_date desc",
        )

        # Enrich with subscription status for Mollie donations. This runs as its own
        # pass: it used to share the filtering loop below, so a donation the filter
        # skipped lost its Mollie fields too and rendered as "Unknown" with no
        # update/cancel buttons.
        for donation in recurring_donations:
            if donation.mollie_subscription_id:
                subscription_info = get_mollie_subscription_info(donation.mollie_subscription_id)
                donation.update(subscription_info)

        # Drop only donations CONFIRMED inactive, into a NEW list: removing from the
        # list being iterated makes the iterator skip the next element, which then
        # escaped both the enrichment above and this filter entirely.
        return [
            donation
            for donation in recurring_donations
            if get_recurring_donation_state(donation.name) != RECURRING_STATE_INACTIVE
        ]

    except Exception as e:
        frappe.log_error(f"Error getting recurring donations: {str(e)}", "Manage Donations")
        return []


def get_recent_donations(member_name, limit=10):
    """Get recent donation history for a member"""
    try:
        donor_names = get_member_donor_names(member_name)
        if not donor_names:
            return []

        recent_donations = frappe.get_all(
            "Donation",
            filters={"donor": ["in", donor_names]},
            fields=[
                "name",
                "donation_date",
                "amount",
                "status",
                "paid",
                "mode_of_payment",
                "fund_designation",
            ],
            order_by="donation_date desc",
            limit=limit,
        )

        return recent_donations

    except Exception as e:
        frappe.log_error(f"Error getting recent donations: {str(e)}", "Manage Donations")
        return []


def get_recurring_donation_state(donation_name):
    """Determine whether a recurring donation is still active.

    Returns one of RECURRING_STATE_ACTIVE / RECURRING_STATE_INACTIVE /
    RECURRING_STATE_UNKNOWN. UNKNOWN means the answer depended on Mollie and Mollie
    could not supply it; callers must treat it as "not confirmed inactive" and keep
    showing the donation, never as a cancellation.
    """
    try:
        donation = frappe.get_doc("Donation", donation_name)

        # If it has a Mollie subscription, Mollie is the authority on its status.
        if donation.mollie_subscription_id:
            status = get_mollie_subscription_info(donation.mollie_subscription_id).get("subscription_status")
            if status == "active":
                return RECURRING_STATE_ACTIVE
            if not status or status == "unknown":
                # get_mollie_subscription_info() reports "unknown" when the API call
                # failed and no local fallback was available -- an outage, not a
                # cancellation.
                return RECURRING_STATE_UNKNOWN
            return RECURRING_STATE_INACTIVE

        # For non-Mollie recurring donations, check if there are recent payments
        # and no explicit cancellation date
        if hasattr(donation, "recurring_cancelled_date") and donation.recurring_cancelled_date:
            if DateRangeValidator.is_date_in_future(donation.recurring_cancelled_date):
                return RECURRING_STATE_ACTIVE
            return RECURRING_STATE_INACTIVE

        # Default to active if it's a recurring donation without cancellation info
        return RECURRING_STATE_ACTIVE if donation.status == "Recurring" else RECURRING_STATE_INACTIVE

    except frappe.DoesNotExistError:
        # A donation that does not exist is definitively not an active one.
        return RECURRING_STATE_INACTIVE

    except Exception as e:
        # Any other failure is an inconclusive answer, not a cancellation. Returning
        # "inactive" here is what made a transient Mollie failure read to the donor
        # as "already cancelled", with nothing logged to explain it afterwards.
        frappe.log_error(
            f"Could not determine state of recurring donation {donation_name}: {str(e)}",
            "Manage Donations",
        )
        return RECURRING_STATE_UNKNOWN


def get_mollie_subscription_info(subscription_id):
    """Get REAL Mollie subscription information from API"""
    try:
        # Get real-time subscription status from Mollie API
        from verenigingen.verenigingen_payments.utils.payment_gateways import PaymentGatewayFactory

        gateway = PaymentGatewayFactory.get_gateway("Mollie", "Default")

        # Call actual Mollie API to get subscription details
        try:
            # First, find the member with this subscription ID to get customer ID
            members = frappe.get_all(
                "Member",
                filters={"mollie_subscription_id": subscription_id},
                fields=["name", "mollie_customer_id"],
                limit=1,
            )

            if not members or not members[0].mollie_customer_id:
                raise Exception(f"No member found with mollie_customer_id for subscription {subscription_id}")

            # The field may hold a comma-separated list (#2675): the subscription lives under
            # exactly one of the listed customers, so try each id in turn.
            subscription = None
            last_error = None
            for customer_id in split_mollie_customer_ids(members[0].mollie_customer_id):
                try:
                    subscription = gateway.client.customers.get(customer_id).subscriptions.get(
                        subscription_id
                    )
                    break
                except Exception as lookup_error:
                    last_error = lookup_error
            if subscription is None:
                raise last_error or Exception(
                    f"No usable mollie_customer_id for subscription {subscription_id}"
                )

            return {
                "subscription_status": subscription.status,
                "next_payment_date": (
                    subscription.next_payment_date if hasattr(subscription, "next_payment_date") else None
                ),
                "cancelled_date": subscription.canceled_at if hasattr(subscription, "canceled_at") else None,
                "amount": float(subscription.amount["value"]) if subscription.amount else 0.0,
            }

        except Exception as api_error:
            # If direct API call fails, fall back to local Member data
            frappe.log_error(
                f"Mollie API call failed, using local data: {str(api_error)}", "Manage Donations"
            )

            # Look for member with this subscription ID for fallback data
            members = frappe.get_all(
                "Member",
                filters={"mollie_subscription_id": subscription_id},
                fields=["name", "subscription_status", "next_payment_date", "subscription_cancelled_date"],
                limit=1,
            )

            if members:
                member_data = members[0]
                return {
                    "subscription_status": member_data.subscription_status or "unknown",
                    "next_payment_date": member_data.next_payment_date,
                    "cancelled_date": member_data.subscription_cancelled_date,
                }

            return {
                "subscription_status": "unknown",
                "next_payment_date": None,
                "cancelled_date": None,
            }

    except Exception as e:
        frappe.log_error(f"Error getting Mollie subscription info: {str(e)}", "Manage Donations")
        return {
            "subscription_status": "unknown",
            "next_payment_date": None,
            "cancelled_date": None,
        }


@frappe.whitelist(allow_guest=False)
@self_service_api(operation_type=OperationType.FINANCIAL, implicit_allowed=True, audit_level="detailed")
def cancel_recurring_donation():
    """Cancel a recurring donation - with proper security framework"""
    try:
        # Get request data
        data = frappe.form_dict
        donation_id = data.get("donation_id")

        if not donation_id:
            frappe.throw(_("Donation ID is required"))

        # Get member record using improved utility
        member_name = get_current_user_member_name_required()

        # Resolve ownership from a cheap field lookup, not frappe.get_doc, and
        # decide it BEFORE any response could reveal whether donation_id
        # exists at all (#1314): an unauthorized caller then gets the
        # identical refusal whether donation_id is unknown or belongs to
        # someone else. Ownership is the Donor -> Member link (#3288), never the
        # typed e-mail; a donation with no donor matches no member.
        donation_donor = frappe.db.get_value("Donation", donation_id, "donor")
        if not donation_donor or donation_donor not in get_member_donor_names(member_name):
            frappe.throw(_("You can only cancel your own donations"))

        # Get and validate the donation -- only reached once ownership (and
        # therefore existence) is established.
        donation = frappe.get_doc("Donation", donation_id)

        # A charge donation satisfies every other gate below: it carries
        # status="Recurring" and the SAME mollie_subscription_id, so the liveness
        # check asks Mollie about the real subscription and gets "active".
        # Cancelling it would stamp recurring_cancelled_date on one past payment
        # and leave the subscription charging. The donor is handed these ids --
        # send_payment_confirmation_email puts the charge's document name in its
        # context every period -- so this is reachable without guessing.
        if donation.recurring_origin_donation:
            frappe.throw(_("This is a past charge, not the recurring donation. Use the subscription itself."))

        # Verify it's a recurring donation
        if donation.status != "Recurring":
            frappe.throw(_("This is not a recurring donation"))

        # Refuse only when the donation is CONFIRMED inactive. If its state could not
        # be determined (Mollie unreachable) let the cancellation proceed: the Mollie
        # call below then fails with its own real error instead of this misleading one.
        if get_recurring_donation_state(donation_id) == RECURRING_STATE_INACTIVE:
            frappe.throw(_("This recurring donation is already cancelled or inactive"))

        # Handle Mollie subscription cancellation
        if donation.mollie_subscription_id:
            try:
                from verenigingen.verenigingen_payments.utils.payment_gateways import (
                    cancel_mollie_subscription_by_id,
                )

                result = cancel_mollie_subscription_by_id(donation.mollie_subscription_id)

                if result.get("status") != "success":
                    frappe.throw(
                        _("Failed to cancel Mollie subscription: {0}").format(
                            result.get("message", "Unknown error")
                        )
                    )

            except ImportError:
                # Fallback if Mollie integration not available
                frappe.log_error(
                    "Mollie integration not available for subscription cancellation", "Manage Donations"
                )
            except frappe.ValidationError:
                # The "Failed to cancel Mollie subscription" throw above is deliberate and
                # already carries Mollie's reason. The handler below would catch it and
                # re-wrap it as an "Error cancelling..." message, so the donor saw the
                # reason twice, relabelled as an unexpected error.
                raise

            except Exception as e:
                frappe.log_error(f"Error cancelling Mollie subscription: {str(e)}", "Manage Donations")
                frappe.throw(_("Error cancelling Mollie subscription: {0}").format(str(e)))

        # Mark the recurring donation cancelled. The Donation status enum has no
        # "Cancelled" value; cancellation is tracked via recurring_cancelled_date,
        # which get_recurring_donation_state() honours. Status stays "Recurring".
        # Use db_set (not save) to write ONLY this field: ownership is already
        # verified, db_set bypasses the Donation write DocPerm a plain member lacks,
        # and it avoids persisting the whole in-memory document.
        # Note: the active-check above reads the in-memory doc, so two concurrent
        # portal sessions could both pass it; the db_set is idempotent (same date)
        # but a Mollie donation could see a double cancel API call — acceptable for
        # a low-frequency self-service action.
        donation.db_set("recurring_cancelled_date", today())
        donation.add_comment("Comment", _("Recurring donation cancelled by donor via portal"))

        return {
            "status": "success",
            "message": _("Recurring donation cancelled successfully"),
            "donation_id": donation_id,
        }

    except (frappe.ValidationError, frappe.PermissionError):
        # Every refusal above is a deliberate, translated frappe.throw. Letting the
        # blanket handler below catch them replaced all of them with one catch-all
        # sentence, so the donor was never told what actually went wrong and the
        # guards were indistinguishable from outside the endpoint. Both classes are
        # needed: frappe.PermissionError does NOT subclass frappe.ValidationError.
        raise

    except Exception as e:
        frappe.log_error(f"Recurring donation cancellation error: {str(e)}", "Manage Donations")
        frappe.throw(
            _(
                "An error occurred while cancelling your recurring donation. Please try again or contact support."
            )
        )


@frappe.whitelist(allow_guest=False)
@self_service_api(operation_type=OperationType.FINANCIAL, implicit_allowed=True, audit_level="detailed")
def update_recurring_donation():
    """Update a recurring donation amount - with proper security framework"""
    try:
        # Get request data
        data = frappe.form_dict
        donation_id = data.get("donation_id")
        new_amount = flt(data.get("new_amount"))

        if not donation_id:
            frappe.throw(_("Donation ID is required"))

        if new_amount <= 0:
            frappe.throw(_("Amount must be greater than zero"))

        # Get member record using improved utility
        member_name = get_current_user_member_name_required()

        # Resolve ownership from a cheap field lookup, not frappe.get_doc, and
        # decide it BEFORE any response could reveal whether donation_id
        # exists at all (#1314): an unauthorized caller then gets the
        # identical refusal whether donation_id is unknown or belongs to
        # someone else. Ownership is the Donor -> Member link (#3288), never the
        # typed e-mail; a donation with no donor matches no member.
        donation_donor = frappe.db.get_value("Donation", donation_id, "donor")
        if not donation_donor or donation_donor not in get_member_donor_names(member_name):
            frappe.throw(_("You can only update your own donations"))

        # Get and validate the donation -- only reached once ownership (and
        # therefore existence) is established.
        donation = frappe.get_doc("Donation", donation_id)

        # A charge donation passes every other gate below (status "Recurring",
        # the origin's mollie_subscription_id, so the liveness check reports the
        # real subscription as active), and the db_set at the end of this
        # function does NOT check whether the row is already booked. Updating one
        # would rewrite the historical amount of a settled record -- the Journal
        # Entry, the GL and the agreement's child row would keep the real figure
        # while the Donation claimed another. The donor is handed these ids:
        # send_payment_confirmation_email carries the charge's document name.
        if donation.recurring_origin_donation:
            frappe.throw(_("This is a past charge, not the recurring donation. Use the subscription itself."))

        # #355: the ORIGIN itself can be exactly as settled as a charge. The very
        # first payment on a subscription books directly against the origin's own
        # record -- paid=1 and journal_entry get set on it, not on a separate
        # charge -- so an origin that has already been charged once carries the
        # same historical amount a Journal Entry and the GL rely on. Rewriting it
        # here would make the Donation disagree with the books it was booked
        # against.
        if donation.paid or donation.journal_entry or donation.sales_invoice:
            frappe.throw(
                _("This recurring donation has already been charged and its amount cannot be changed here.")
            )

        # Verify it's a recurring donation
        if donation.status != "Recurring":
            frappe.throw(_("This is not a recurring donation"))

        # Refuse only when the donation is CONFIRMED inactive; an undeterminable
        # state must not masquerade as a cancellation (see cancel_recurring_donation).
        if get_recurring_donation_state(donation_id) == RECURRING_STATE_INACTIVE:
            frappe.throw(_("This recurring donation is not active"))

        old_amount = flt(donation.amount)

        # Handle Mollie subscription update
        if donation.mollie_subscription_id:
            try:
                from verenigingen.verenigingen_payments.utils.payment_gateways import (
                    update_mollie_subscription_amount,
                )

                result = update_mollie_subscription_amount(donation.mollie_subscription_id, new_amount)

                if result.get("status") != "success":
                    frappe.throw(
                        _("Failed to update Mollie subscription: {0}").format(
                            result.get("message", "Unknown error")
                        )
                    )

            except ImportError:
                # Fallback if Mollie integration not available
                frappe.log_error(
                    "Mollie integration not available for subscription update", "Manage Donations"
                )
                frappe.throw(_("Mollie subscription update not available. Please contact support."))
            except frappe.ValidationError:
                # See cancel_recurring_donation: the deliberate "Failed to update Mollie
                # subscription" throw above must not be re-wrapped by the handler below.
                raise

            except Exception as e:
                frappe.log_error(f"Error updating Mollie subscription: {str(e)}", "Manage Donations")
                frappe.throw(_("Error updating Mollie subscription: {0}").format(str(e)))

        # Update only the amount. Use db_set (not save): ownership is already
        # verified, db_set bypasses the Donation write DocPerm a plain member lacks,
        # and it avoids persisting the whole in-memory document.
        donation.db_set("amount", new_amount)
        donation.add_comment(
            "Comment",
            _("Recurring donation amount updated by donor via portal: €{0} → €{1}").format(
                old_amount, new_amount
            ),
        )

        return {
            "status": "success",
            "message": _("Recurring donation updated successfully"),
            "donation_id": donation_id,
            "old_amount": old_amount,
            "new_amount": new_amount,
        }

    except (frappe.ValidationError, frappe.PermissionError):
        # See cancel_recurring_donation: the endpoint's own refusals must reach the
        # donor unchanged instead of being genericised by the handler below.
        raise

    except Exception as e:
        frappe.log_error(f"Recurring donation update error: {str(e)}", "Manage Donations")
        frappe.throw(
            _(
                "An error occurred while updating your recurring donation. Please try again or contact support."
            )
        )


@frappe.whitelist()
@self_service_api(operation_type=OperationType.FINANCIAL, implicit_allowed=True, audit_level="detailed")
def get_donation_stats():
    """Get donation statistics for the logged-in member (for AJAX calls).

    Self-service: returns only the caller's own summary (member derived from the
    session via get_current_user_member_name); plain members must be able to see
    their own donation stats, same as the cancel/update endpoints below/above.
    """
    try:
        if frappe.session.user == "Guest":
            return {"error": "Not logged in"}

        member_name = get_current_user_member_name()
        if not member_name:
            return {"error": "No member record found"}

        summary = get_donation_summary(member_name)
        return {"status": "success", "data": summary}

    except Exception as e:
        frappe.log_error(f"Error getting donation stats: {str(e)}", "Manage Donations")
        return {"error": str(e)}
