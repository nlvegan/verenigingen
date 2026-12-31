"""
Complete Mollie Payment Service

A comprehensive service layer that provides all payment operations needed by the
Verenigingen application. This service encapsulates the business logic for:
- Single payment creation
- Subscription management
- Customer management
- Payment processing and reconciliation

This replaces the scattered payment handling logic with a clean, testable service.
"""

import hashlib
import json
from decimal import Decimal
from typing import Any, Dict, List, Optional, Union

import frappe
from frappe.query_builder import DocType
from mollie.api.error import ResponseError

from verenigingen.utils.db_advisory_lock import AdvisoryLockError, advisory_lock_with_backend
from verenigingen.utils.error_codes import log_operation_error
from verenigingen.verenigingen_payments.utils.mollie_customer_id_list import (
    field_value_after_resolving,
    split_mollie_customer_ids,
)
from verenigingen.verenigingen_payments.utils.payment_data_extractor import get_payment_data_extractor

from ..core.client import MollieClient
from ..exceptions import MolliePaymentError, MollieValidationError, MollieWebhookError, is_payment_not_found
from ..utils.common_helpers import (
    create_error_response,
    create_success_response,
    format_mollie_amount,
    format_mollie_amount_string,
    get_mollie_currency,
    is_valid_mollie_interval,
    merge_metadata_safely,
    mollie_signature_date,
    validate_mollie_amount,
    validate_mollie_interval,
)
from .webhook_wrapper_service_unified import UnifiedWebhookWrapperService


class OrphanSubscriptionRefused(MolliePaymentError):
    """A live, unlinked subscription of this owner exists at Mollie; staff were alerted (#4011, #4115)."""


class ReplacementOutcomeUnknown(MolliePaymentError):
    """The replacement create failed ambiguously and the follow-up check could not run (#4115)."""


# A subscription in one of these states never charges again; it is neither an orphan nor a usable result.
_TERMINAL_SUBSCRIPTION_STATUSES_4011 = frozenset({"canceled", "completed"})
_LOOKUP_UNAVAILABLE_TITLE = "Mollie Subscription Lookup Unavailable"
_ORPHAN_ALERT_KEY = "mollie_orphan_subscription"

# One cent: the Donation amount is not rounded to cents on save, the payment amount is.
_AMOUNT_TOLERANCE = Decimal("0.01")


def _amounts_agree(first: Any, second: Any) -> bool:
    """The one rule for "these two amounts are the amount of this donation"."""
    try:
        return abs(Decimal(str(first)) - Decimal(str(second))) <= _AMOUNT_TOLERANCE
    except ArithmeticError:
        return False


def _is_own_site_url(url: Any) -> bool:
    """True when ``url`` is on this site (same scheme and host[:port] as ``frappe.utils.get_url()``)."""
    from urllib.parse import urlparse

    try:
        candidate, own = urlparse(str(url)), urlparse(frappe.utils.get_url())
    except ValueError:
        return False
    return bool(candidate.scheme and candidate.netloc) and (
        candidate.scheme.lower(),
        candidate.netloc.lower(),
    ) == (own.scheme.lower(), own.netloc.lower())


def _mollie_payment_methods() -> frozenset:
    """The method ids the Mollie SDK knows; a restriction outside this set is not a Mollie method.

    The ids come from the installed SDK, so a method Mollie adds becomes usable here only
    with an SDK upgrade."""
    from mollie.api.objects.method import Method

    return frozenset(v for k, v in vars(Method).items() if k.isupper() and isinstance(v, str))


class CompletePaymentService:
    """
    Complete payment service that handles all Mollie operations for the Verenigingen app.

    This service provides a clean interface for:
    - Creating payments for donations
    - Managing customer subscriptions
    - Processing webhooks
    - Handling payment reconciliation
    """

    def __init__(self, client: Optional[MollieClient] = None):
        """
        Initialize the payment service.

        Args:
            client: Optional MollieClient (for dependency injection in tests)
        """
        self.client = client or MollieClient()
        self.webhook_service = UnifiedWebhookWrapperService()

    def create_donation_payment(self, donation_doc: Any, form_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create a single payment for a donation.

        Args:
            donation_doc: The Donation document
            form_data: Payment form data from frontend

        Returns:
            Dict with payment creation results

        Raises:
            MolliePaymentError: When payment creation fails
        """
        try:
            frappe.logger().info(f"💰 Creating payment for donation {donation_doc.name}")

            # Validate donation and form data
            self._validate_donation_payment_data(donation_doc, form_data)

            # Prepare payment data for Mollie
            payment_data = self._prepare_payment_data(donation_doc, form_data)

            # Create payment in Mollie
            mollie_payment = self.client.create_payment(payment_data)

            # Update donation with Mollie payment details
            self._update_donation_with_payment(donation_doc, mollie_payment)

            frappe.logger().info(f"✅ Payment created: {mollie_payment.id}")

            return {
                "status": "redirect_required",
                "payment_id": mollie_payment.id,
                "payment_url": mollie_payment.checkout_url,
                "checkout_url": mollie_payment.checkout_url,  # For compatibility
                "message": "Payment created successfully",
                "info": "You will be redirected to complete your payment securely",
            }

        except Exception as e:
            error_msg = f"Failed to create payment for donation {donation_doc.name}: {e}"
            frappe.log_error(title="Payment Creation Error", message=error_msg)
            raise MolliePaymentError(error_msg, original_error=e)

    def create_recurring_donation_payment(
        self, donation_doc: Any, form_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Create a recurring donation payment following the legacy pattern.

        Args:
            donation_doc: The Donation document
            form_data: Payment form data from frontend

        Returns:
            Dict with payment creation results
        """
        try:
            frappe.logger().info(f"🔄 Creating recurring donation payment for {donation_doc.name}")

            # Validate donation and form data
            self._validate_donation_payment_data(donation_doc, form_data)

            # Create or get customer first (critical for recurring payments)
            customer_data = {
                "email": form_data.get("donor_email", ""),
                "name": form_data.get("donor_name", ""),
                "locale": form_data.get("locale", "nl_NL"),
            }

            customer_result = self._resolve_customer_by_email(customer_data)

            if not customer_result.get("customer_id"):
                raise MolliePaymentError(
                    f"Failed to create customer for recurring payment: {customer_result.get('error')}"
                )

            # Prepare payment data for first payment in subscription
            payment_data = self._prepare_payment_data(donation_doc, form_data)

            # Add customer ID and subscription setup flag
            payment_data["customerId"] = customer_result["customer_id"]
            payment_data["sequenceType"] = "first"  # This creates the mandate

            # Add subscription metadata like legacy system.
            #
            # Validated here because this is the live producer for public recurring
            # donations, and it runs before the payment exists -- the webhook-side
            # subscription creation happens after the donor has already been charged,
            # where refusing can no longer protect anyone.
            subscription_interval = validate_mollie_interval(
                form_data.get("subscription_interval", "1 month"),
                context=f"donation {donation_doc.name}",
            )
            payment_data["metadata"].update(
                {
                    "subscription_setup": "true",
                    "subscription_interval": subscription_interval,
                    "subscription_amount": format_mollie_amount_string(donation_doc.amount),
                    "subscription_currency": payment_data["amount"]["currency"],
                    "customer_id": customer_result["customer_id"],
                }
            )

            # Create payment in Mollie
            mollie_payment = self.client.create_payment(payment_data)

            # Update donation with payment and customer details
            self._update_donation_with_payment(donation_doc, mollie_payment)

            # Store customer ID on donation for future reference
            donation_doc.db_set("mollie_customer_id", customer_result["customer_id"])

            frappe.logger().info(
                f"✅ Recurring payment created: {mollie_payment.id} with customer {customer_result['customer_id']}"
            )

            return {
                "status": "subscription_redirect_required",
                "payment_id": mollie_payment.id,
                "payment_url": mollie_payment.checkout_url,
                "checkout_url": mollie_payment.checkout_url,  # For compatibility
                "customer_id": customer_result["customer_id"],
                "message": "Setting up recurring donation",
                "info": "After this payment, you'll be charged automatically each period",
            }

        except Exception as e:
            error_msg = f"Failed to create recurring payment for donation {donation_doc.name}: {e}"
            frappe.log_error(title="Recurring Payment Creation Error", message=error_msg)
            raise MolliePaymentError(error_msg, original_error=e)

    def create_customer_subscription(
        self, customer_data: Dict[str, Any], subscription_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Create a customer and subscription for recurring payments.

        Args:
            customer_data: Customer information
            subscription_data: Subscription configuration

        Returns:
            Dict with customer and subscription details

        Raises:
            MolliePaymentError: When customer or subscription creation fails
        """
        try:
            frappe.logger().info(f"🔄 Creating customer subscription for {customer_data.get('email')}")

            # Subscriptions must be enabled in Mollie Settings. Enforced here -
            # inside the standardised create contract - so that no caller wired
            # straight to this service can bypass the gate.
            if not frappe.db.get_single_value("Mollie Settings", "enable_subscriptions"):
                raise MollieValidationError("Subscriptions are not enabled in Mollie Settings")

            # Validate input data
            self._validate_subscription_data(customer_data, subscription_data)

            owner_doctype = customer_data.get("owner_doctype")
            owner_name = customer_data.get("owner_name")
            if owner_doctype and owner_name:
                return self._create_owner_subscription(
                    owner_doctype, owner_name, customer_data, subscription_data
                )
            return self._create_unowned_subscription(customer_data, subscription_data)

        except (MolliePaymentError, MollieValidationError):
            # Already a specific, well-typed Mollie error (mandate provisioning,
            # the subscription create itself, the enable_subscriptions gate, or
            # input validation) - propagate it with its own type and message so
            # callers like unified_payment_api can distinguish a validation
            # failure from a payment failure. Do not relabel or re-log it.
            raise
        except Exception as e:
            error_msg = f"Failed to create subscription: {e}"
            frappe.log_error(title="Subscription Creation Error", message=error_msg)
            raise MolliePaymentError(error_msg, original_error=e)

    def _create_owner_subscription(
        self,
        owner_doctype: str,
        owner_name: str,
        customer_data: Dict[str, Any],
        subscription_data: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Create a subscription owned by a Member/Donor, holding a FOR UPDATE
        lock on the owner row for the whole operation.

        The lock blocks a concurrent create for the same owner: the second
        request waits, then sees the subscription the first one wrote and
        returns it instead of provisioning a duplicate at Mollie. An owner
        that already has a live subscription is likewise returned as-is.
        """
        if owner_doctype not in ("Member", "Donor"):
            raise MollieValidationError(f"Unsupported subscription owner doctype: {owner_doctype}")

        # Existence is checked before begin() so a "not found" raises cleanly
        # without a transaction having to be opened and torn down.
        if not frappe.db.exists(owner_doctype, owner_name):
            raise MollieValidationError(f"{owner_doctype} {owner_name} not found")

        # The SELECT ... FOR UPDATE below takes the row lock inside the ambient
        # request transaction; every exit path commits or rolls back so the lock
        # is always released. The lock is held across the Mollie API calls below -
        # that is intentional: it only ever blocks a concurrent create for the
        # *same* owner, which is exactly the duplicate this prevents.
        #
        # Deliberately NO frappe.db.begin(): START TRANSACTION trips Frappe's
        # implicit-commit guard (ImplicitCommitError) whenever the request has
        # already written anything, and create_subscription() swallows that into
        # a generic "Subscription creation failed" - so any caller that saved a
        # document first failed 100% of the time. Do not convert to a savepoint
        # either: releasing a savepoint does not free row locks, only
        # commit/rollback does.
        try:
            owner = DocType(owner_doctype)
            locked_row = (
                frappe.qb.from_(owner)
                .select(owner.mollie_customer_id, owner.mollie_subscription_id)
                .where(owner.name == owner_name)
                .for_update()
                .run(as_dict=True)
            )
            if not locked_row:
                # Raced with a delete between the exists-check and the lock.
                raise MollieValidationError(f"{owner_doctype} {owner_name} not found")

            stored_customer_id = locked_row[0].get("mollie_customer_id")
            stored_subscription_id = locked_row[0].get("mollie_subscription_id")

            # Idempotent: an owner that already has a live (active/pending)
            # subscription gets that subscription back - no duplicate is
            # provisioned. Both ids must be present: a subscription id is only
            # usable together with its customer id.
            if stored_subscription_id and stored_customer_id:
                # The field may hold a comma-separated list (#3251, #2675); the subscription
                # lives under at most one listed customer.
                for listed_id in split_mollie_customer_ids(stored_customer_id):
                    existing = self._get_active_subscription(listed_id, stored_subscription_id)
                    if existing is not None:
                        frappe.db.commit()
                        frappe.logger().info(
                            f"{owner_doctype} {owner_name} already has subscription {existing.id}"
                        )
                        return self._subscription_result(
                            listed_id, existing, message="Subscription already exists"
                        )
            elif stored_subscription_id:
                # Subscription id without a customer id - the stored
                # subscription cannot be looked up. Surface it and provision
                # a fresh one rather than billing against an unknown customer.
                frappe.log_error(
                    title="Mollie Subscription Create",
                    message=f"{owner_doctype} {owner_name} has mollie_subscription_id "
                    f"{stored_subscription_id} but no mollie_customer_id; "
                    f"provisioning a fresh subscription.",
                )

            subscription_data = self._with_owner_reference(subscription_data, owner_doctype, owner_name)
            customer_id = self._resolve_customer_id_locked(stored_customer_id, customer_data)
            known_subscription_ids = self._refuse_if_orphan_subscription(
                owner_doctype, owner_name, customer_id, stored_subscription_id
            )
            mollie_subscription = self._provision_and_create_subscription(
                customer_id, customer_data, subscription_data, anchor_ids=known_subscription_ids
            )

            # The service owns the owning-DocType update.
            owner_values = {
                "mollie_customer_id": field_value_after_resolving(
                    stored_customer_id, customer_id, owner_doctype
                ),
                "mollie_subscription_id": mollie_subscription.id,
                "subscription_status": mollie_subscription.status,
                "next_payment_date": getattr(mollie_subscription, "next_payment_date", None),
            }
            # Persist the pinned mandate so portal self-service (bank-account
            # update) can revoke it later. Only when present: a subscription
            # created without an IBAN pins no mandate, and overwriting an
            # existing value with NULL would lose information.
            mandate_id = getattr(mollie_subscription, "mandate_id", None)
            if mandate_id:
                owner_values["mollie_mandate_id"] = mandate_id
            self._update_owner_record(owner_doctype, owner_name, owner_values)
            frappe.db.commit()
            frappe.logger().info(f"✅ Subscription created: {mollie_subscription.id}")
            return self._subscription_result(customer_id, mollie_subscription)

        except (MolliePaymentError, MollieValidationError):
            frappe.db.rollback()
            raise
        except Exception as e:
            frappe.db.rollback()
            error_msg = f"Failed to create subscription: {e}"
            frappe.log_error(title="Subscription Creation Error", message=error_msg)
            raise MolliePaymentError(error_msg, original_error=e)

    def _create_unowned_subscription(
        self, customer_data: Dict[str, Any], subscription_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Create a subscription with no explicit owner record (donation flow).

        The Mollie customer is resolved by Donor email; nothing is written
        back to a Frappe record here.

        The create is serialised per e-mail (#4011): by the Donor row's FOR UPDATE lock when exactly one
        Donor has the address (taken in ``_create_unowned_locked``), otherwise by a named advisory lock,
        since a first-time donor has no row to lock. Held across customer resolution and the create.
        """
        email = customer_data["email"]
        if len(frappe.get_all("Donor", filters={"donor_email": email}, pluck="name")) == 1:
            return self._create_unowned_locked(customer_data, subscription_data)
        lock_name = self._unowned_lock_name(email)
        try:
            with advisory_lock_with_backend(lock_name, timeout=30):
                return self._create_unowned_locked(customer_data, subscription_data)
        except AdvisoryLockError as e:
            raise MolliePaymentError(
                "Another subscription request for this e-mail address is still being processed. "
                "Please try again later.",
                original_error=e,
            )

    @staticmethod
    def _unowned_lock_name(email: str) -> str:
        """MariaDB GET_LOCK names are server-wide, so the site is part of the hashed input (#4011).

        Without it two sites on one server would serialise each other's donors. 26 + 1 + 32 <= 64.
        """
        digest = hashlib.sha256(f"{frappe.local.site}|{email.lower()}".encode()).hexdigest()[:32]
        return "mollie_unowned_subscription:" + digest

    def _create_unowned_locked(
        self, customer_data: Dict[str, Any], subscription_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        customer_result = self._resolve_customer_by_email(customer_data, fail_closed=True)
        if not customer_result.get("customer_id"):
            raise MolliePaymentError(
                f"Failed to create customer for subscription: {customer_result.get('error')}"
            )
        customer_id = customer_result["customer_id"]
        # Same FOR UPDATE lock as the owner path (#4011), taken AFTER the customer resolution above
        # (which commits, so it cannot hold it) and held through the create. Not rolled back on failure:
        # this path writes nothing, and a rollback would discard the caller's own uncommitted writes;
        # the lock then ends with the caller's transaction. With no single Donor for the email the
        # advisory lock in the caller is what serialises.
        self._lock_donor_for_email(customer_data["email"])
        mollie_subscription = self._provision_and_create_subscription(
            customer_id, customer_data, subscription_data
        )
        frappe.db.commit()  # release the Donor lock
        frappe.logger().info(f"✅ Subscription created: {mollie_subscription.id}")
        return self._subscription_result(customer_id, mollie_subscription)

    @staticmethod
    def _with_owner_reference(
        subscription_data: Dict[str, Any], owner_doctype: str, owner_name: str
    ) -> Dict[str, Any]:
        """
        The payload with this owner's reference stamped into its metadata (#4011).

        The orphan check finds an earlier lost-answer subscription by this fingerprint, so the service
        sets it itself rather than relying on every caller to remember it.
        """
        metadata = {
            **(subscription_data.get("metadata") or {}),
            "reference_doctype": owner_doctype,
            "reference_docname": owner_name,
        }
        return {**subscription_data, "metadata": metadata}

    def _lock_donor_for_email(self, email: str) -> None:
        """FOR UPDATE the one Donor row holding this email, if there is exactly one."""
        donor_names = frappe.get_all("Donor", filters={"donor_email": email}, pluck="name")
        if len(donor_names) != 1:
            return
        donor = DocType("Donor")
        frappe.qb.from_(donor).select(donor.name).where(donor.name == donor_names[0]).for_update().run()

    def _provision_and_create_subscription(
        self,
        customer_id: str,
        customer_data: Dict[str, Any],
        subscription_data: Dict[str, Any],
        anchor_ids: Optional[List[str]] = None,
    ) -> Any:
        """
        Provision a SEPA mandate from an IBAN (when `consumerAccount` is given)
        and create the Mollie subscription.

        A mandate is only provisioned when the customer does not already have
        a usable directdebit mandate for that IBAN - so a re-subscribe after a
        cancellation reuses the existing mandate instead of stacking a
        duplicate one at Mollie.

        The mandate is then pinned on the subscription via `mandateId`, so
        Mollie does not auto-select a different mandate the customer may
        still hold (e.g. an older one for a previous bank account).

        `consumerAccount` is mandate-only input - Mollie's subscription API
        does not accept it - so it is always stripped before the create.
        """
        consumer_account = subscription_data.get("consumerAccount")
        mandate_id = None
        if consumer_account:
            existing_mandate = self._find_usable_directdebit_mandate(customer_id, consumer_account)
            if existing_mandate is None:
                # No usable mandate for this IBAN - provision one. A mandate
                # created via the Mandates API with directdebit details is
                # valid immediately, so its id is safe to pin below.
                created = self.client.create_mandate(
                    customer_id,
                    {
                        "method": "directdebit",
                        "consumerName": customer_data.get("name", ""),
                        "consumerAccount": consumer_account,
                        # UTC date (see mollie_signature_date): Mollie 422s a future
                        # signature date, which site-local today() can produce east
                        # of Mollie's timezone.
                        "signatureDate": mollie_signature_date(),
                        "mandateReference": f"MANDATE-{frappe.utils.random_string(8)}",
                    },
                )
                mandate_id = getattr(created, "id", None)
                if mandate_id is None:
                    # Mollie returning a mandate object without an id should
                    # not happen, but if it does the subscription would fall
                    # through to no-pin and re-introduce the auto-select
                    # risk. Surface it loudly rather than silently degrade.
                    frappe.logger().warning(
                        f"Mollie created a mandate for customer {customer_id} "
                        f"without an id; subscription will be created without "
                        f"mandateId and risks auto-selecting a stale mandate."
                    )
            else:
                # Reuse the existing mandate. Both `valid` and `pending` are
                # pinned: pinning `pending` does not bill yet, but it prevents
                # Mollie from auto-selecting an older valid mandate that may
                # exist for a previous IBAN (the bank-change wrong-account
                # risk). Mollie either accepts the pending mandate and waits
                # for it to become valid, or rejects the create with a clear
                # error - both beat silent wrong-account billing.
                mandate_id = getattr(existing_mandate, "id", None)

        if "consumerAccount" in subscription_data:
            subscription_data = {k: v for k, v in subscription_data.items() if k != "consumerAccount"}

        # Pin the mandate so Mollie cannot auto-select a different one (an
        # older mandate for a previous IBAN would otherwise bill the wrong
        # account). A caller-supplied mandateId is left untouched.
        if mandate_id and not subscription_data.get("mandateId"):
            subscription_data = {**subscription_data, "mandateId": mandate_id}

        # Without a mandate (no consumerAccount and none established via a
        # sequenceType="first" payment) Mollie rejects the create.
        try:
            return self._create_keyed_subscription(customer_id, subscription_data, anchor_ids)
        except Exception as e:
            if "No suitable mandates found" in str(e):
                raise MolliePaymentError(
                    "Cannot create subscription: No mandate exists for customer. "
                    "For recurring donations, use create_recurring_donation_payment() "
                    "to establish mandate first with sequenceType='first' payment.",
                    original_error=e,
                )
            raise

    def create_guarded_replacement_subscription(
        self,
        owner_doctype: str,
        owner_name: str,
        customer_id: str,
        subscription_data: Dict[str, Any],
        stored_subscription_id: str,
    ) -> Any:
        """
        Create the replacement for ``stored_subscription_id`` under the same guards as the owner path (#4115).

        For a caller that already holds a validated payload (an amendment swap): stamps the owner
        reference, refuses (and alerts staff) when an unlinked live subscription of this owner exists or
        the lookup fails, then creates under a deterministic key. The payload's own metadata
        (``previous_subscription_id``, ``amendment_id``) is part of the key, so a retry of the same
        swap reuses it and a different swap does not.
        """
        subscription_data = self._with_owner_reference(subscription_data, owner_doctype, owner_name)
        known_subscription_ids = self._refuse_if_orphan_subscription(
            owner_doctype, owner_name, customer_id, stored_subscription_id
        )
        try:
            return self._create_keyed_subscription(customer_id, subscription_data, known_subscription_ids)
        except MolliePaymentError as create_error:
            if self._create_may_have_reached_mollie(create_error):
                self._refuse_if_this_swaps_replacement_exists(
                    owner_doctype,
                    owner_name,
                    customer_id,
                    subscription_data,
                    stored_subscription_id,
                    create_error,
                )
            raise

    @staticmethod
    def _create_may_have_reached_mollie(error: MolliePaymentError) -> bool:
        """
        True unless Mollie definitely refused the create (a 4xx answer) (#4115).

        The client wraps every SDK failure with ``original_error``; a timeout, a dropped connection or
        a 5xx says nothing about whether Mollie created the subscription. A failure with no
        ``original_error`` (the terminal-status refusal) was answered by Mollie and created nothing new.
        """
        original = getattr(error, "original_error", None)
        if original is None:
            return False
        status = getattr(original, "status", None)
        return not (isinstance(original, ResponseError) and isinstance(status, int) and 400 <= status < 500)

    def _refuse_if_this_swaps_replacement_exists(
        self,
        owner_doctype: str,
        owner_name: str,
        customer_id: str,
        subscription_data: Dict[str, Any],
        stored_subscription_id: str,
        create_error: BaseException,
    ) -> None:
        """
        After an ambiguous create failure, look NOW for the replacement it may have left (#4115).

        Waiting for a retry is not safe: a retry happens only if someone saves the amendment again,
        and until then the member is billed twice. A live subscription carrying this owner reference
        and this amendment is refused and finance alerted, like #4011's orphan (never adopted). When
        the check itself fails the outcome is unknown, and the caller is told so.
        """
        amendment_id = (subscription_data.get("metadata") or {}).get("amendment_id")
        try:
            held = self.client.list_subscriptions(customer_id)
        except Exception as list_error:
            frappe.log_error(
                title=_LOOKUP_UNAVAILABLE_TITLE,
                message=f"The replacement create for {owner_doctype} {owner_name} failed ambiguously "
                f"({create_error}) and the subscriptions of {customer_id} could not be checked: {list_error}",
            )
            raise ReplacementOutcomeUnknown(
                f"A replacement subscription may exist at Mollie for {owner_doctype} {owner_name}, but "
                f"Mollie could not be checked afterwards. Please verify it by hand.",
                original_error=create_error,
            )
        orphans = [
            subscription
            for subscription in held
            if getattr(subscription, "id", None) != stored_subscription_id
            and getattr(subscription, "status", None) not in _TERMINAL_SUBSCRIPTION_STATUSES_4011
            and self._references_owner(subscription, owner_doctype, owner_name)
            and (getattr(subscription, "metadata", None) or {}).get("amendment_id") == amendment_id
        ]
        if orphans:
            self._refuse_orphan_subscription(owner_doctype, owner_name, customer_id, orphans)

    def _create_keyed_subscription(
        self, customer_id: str, subscription_data: Dict[str, Any], anchor_ids: Optional[List[str]]
    ) -> Any:
        created = self.client.create_subscription(
            customer_id,
            subscription_data,
            idempotency_key=self._subscription_idempotency_key(customer_id, subscription_data, anchor_ids),
        )
        if getattr(created, "status", None) in _TERMINAL_SUBSCRIPTION_STATUSES_4011:
            # Mollie replays the first answer for a reused key for an hour: a cancelled subscription
            # coming back here would be recorded as the live one. Never report that as success.
            raise MolliePaymentError(
                f"Mollie returned the already {created.status} subscription {getattr(created, 'id', '?')} "
                f"for this request; no live subscription was created."
            )
        return created

    def _subscription_idempotency_key(
        self, customer_id: str, subscription_data: Dict[str, Any], anchor_ids: Optional[List[str]]
    ) -> str:
        """
        A key that is the same for a retry of the same create and different for a new one (#4011).

        Without it the SDK mints a random key per call, so a retry after a lost response is a brand-new
        create. Built from the customer and the FINAL payload, so a changed payload is never a reused
        key (Mollie 400s that). ``anchor_ids`` are the subscriptions the customer already had when the
        owner path looked: a resubscribe after a cancel sees the cancelled one, so it gets a fresh key
        and cannot be handed the cancelled subscription back. Mollie keeps a key for one hour only; the
        orphan check, not this key, is the durable guard.
        """
        fingerprint = json.dumps(
            [customer_id, subscription_data, sorted(anchor_ids or [])], sort_keys=True, default=str
        )
        return "verenigingen-sub-" + hashlib.sha256(fingerprint.encode()).hexdigest()[:40]

    def _refuse_if_orphan_subscription(
        self, owner_doctype: str, owner_name: str, customer_id: str, stored_subscription_id: Optional[str]
    ) -> List[str]:
        """
        Refuse (and alert staff) when this owner already has a LIVE subscription at Mollie that no local
        record references; return the ids of every subscription the customer holds (#4011).

        An orphan is what a create whose answer was lost leaves behind. Maintainer ruling 2026-12-08: no
        automatic adoption, no second subscription; finance resolves it by hand. The fingerprint is the
        ``reference_doctype``/``reference_docname`` metadata the member path stamps on every create;
        only the customer being used is searched. A lookup failure refuses too (fail closed).
        """
        try:
            held = self.client.list_subscriptions(customer_id)
        except Exception as e:
            self._refuse_lookup_unavailable(f"the subscriptions of Mollie customer {customer_id}", e)
        orphans = [
            subscription
            for subscription in held
            if getattr(subscription, "id", None) != stored_subscription_id
            and getattr(subscription, "status", None) not in _TERMINAL_SUBSCRIPTION_STATUSES_4011
            and self._references_owner(subscription, owner_doctype, owner_name)
        ]
        if orphans:
            self._refuse_orphan_subscription(owner_doctype, owner_name, customer_id, orphans)
        return [getattr(subscription, "id", "") for subscription in held]

    @staticmethod
    def _references_owner(subscription: Any, owner_doctype: str, owner_name: str) -> bool:
        metadata = getattr(subscription, "metadata", None)
        return (
            isinstance(metadata, dict)
            and metadata.get("reference_doctype") == owner_doctype
            and metadata.get("reference_docname") == owner_name
        )

    def _refuse_orphan_subscription(
        self, owner_doctype: str, owner_name: str, customer_id: str, orphans: List[Any]
    ) -> None:
        orphan_ids = ", ".join(str(getattr(o, "id", "?")) for o in orphans)
        details = (
            f"{owner_doctype} {owner_name} was refused a new Mollie subscription: customer {customer_id} "
            f"already holds live subscription(s) {orphan_ids} that no local record references (an earlier "
            f"create whose answer was lost). Nothing was adopted and nothing new was created. Action "
            f"required: decide by hand whether to link or cancel it."
        )
        frappe.log_error(title="Mollie Subscription Create", message=details)
        if self._orphan_alert_due(owner_name):
            self._alert_orphan_subscription(owner_doctype, owner_name, details)
        raise OrphanSubscriptionRefused(
            f"A Mollie subscription already exists for {owner_doctype} {owner_name} that is not linked "
            f"here ({orphan_ids}). Staff have been alerted; no second subscription was created."
        )

    @staticmethod
    def _orphan_alert_due(owner_name: str) -> bool:
        """
        False inside the key's cooldown (registry ``cooldown_minutes``) for this owner (#4011).

        A refused retry used to notify every recipient again. ``notify_administrators`` has no cooldown
        of its own, so this uses the Email Configuration service's, scoped by the owner's name.
        """
        from verenigingen.services.communication.email_configuration_service import (
            get_email_configuration_service,
        )

        return get_email_configuration_service().check_cooldown(_ORPHAN_ALERT_KEY, owner_name)

    def _alert_orphan_subscription(self, owner_doctype: str, owner_name: str, details: str) -> None:
        from verenigingen.services.communication.email_configuration_service import (
            get_email_configuration_service,
        )
        from verenigingen.utils.notification_helpers import notify_administrators

        try:
            result = notify_administrators(
                subject=f"Mollie subscription for {owner_doctype} {owner_name} refused: an unlinked one exists",
                message=f"<p>{frappe.utils.escape_html(details)}</p>",
                notification_key="mollie_orphan_subscription",  # literal: key discovery greps for it (= _ORPHAN_ALERT_KEY)
                document_type=owner_doctype,  # with document_name: one event per owner, not per attempt
                document_name=owner_name,
                exclude_users=["Administrator"],  # ruling 2026-11-01: staff alerts never go to Administrator
                staff_alert=True,
            )
        except Exception as alert_error:
            # Not recorded as sent: the next retry tries the alert again.
            frappe.log_error(
                title="Mollie Subscription Create",
                message=f"The orphan-subscription staff alert could not be sent ({alert_error}). {details}",
            )
            return
        if not (result or {}).get("notifications_created"):
            # Nobody was reached (no deliverable recipient, key or channel disabled): not recorded as
            # sent, so the next retry tries again instead of being silenced for the cooldown.
            frappe.log_error(
                title="Mollie Subscription Create",
                message=f"The orphan-subscription staff alert reached nobody ({result}). {details}",
            )
            return
        get_email_configuration_service().record_send(_ORPHAN_ALERT_KEY, owner_name)

    def _refuse_lookup_unavailable(self, what: str, error: BaseException) -> None:
        """Refuse a create because ``what`` could not be checked at Mollie (non-404): retryable (#4011)."""
        frappe.log_error(
            title=_LOOKUP_UNAVAILABLE_TITLE,
            message=f"Could not check {what}; refusing to create a subscription so a duplicate cannot "
            f"be provisioned: {error}",
        )
        raise MolliePaymentError(
            f"Could not verify {what} with Mollie. Please try again later.", original_error=error
        )

    def _find_usable_directdebit_mandate(self, customer_id: str, iban: str) -> Optional[Any]:
        """
        Return the customer's SEPA directdebit mandate for this IBAN, or None.

        A `valid` mandate is preferred and returned as soon as one is found.
        A `pending` mandate (still being established) is returned only if no
        valid one exists. Both block provisioning a duplicate AND are pinned
        by the caller - pinning a pending mandate prevents Mollie from
        falling back to a stale valid mandate for a different IBAN.

        IBAN comparison ignores spacing and case. Fails open: if the mandate
        list cannot be retrieved, returns None so the caller still provisions
        a mandate rather than risking a subscription create with no mandate.
        """
        target = iban.replace(" ", "").upper()
        try:
            mandates = self.client.list_mandates(customer_id)
        except Exception as e:
            frappe.logger().warning(
                f"Could not list mandates for customer {customer_id}; " f"provisioning a mandate anyway: {e}"
            )
            return None

        pending_match = None
        for mandate in mandates:
            if getattr(mandate, "method", None) != "directdebit":
                continue
            status = getattr(mandate, "status", None)
            if status not in ("valid", "pending"):
                continue
            details = getattr(mandate, "details", None) or {}
            if isinstance(details, dict):
                existing = details.get("consumerAccount")
            else:
                existing = getattr(details, "consumerAccount", None)
            if not existing or existing.replace(" ", "").upper() != target:
                continue
            if status == "valid":
                return mandate
            pending_match = pending_match or mandate
        return pending_match

    def _resolve_customer_id_locked(
        self, stored_customer_id: Optional[str], customer_data: Dict[str, Any]
    ) -> str:
        """
        Resolve the Mollie customer id while the owner row is already locked:
        reuse the stored id if it still resolves at Mollie, otherwise create a
        fresh customer. No transaction control - the caller owns the lock.
        """
        # The stored value may be a comma-separated list (#3251, #2675): first listed id that resolves.
        for listed_id in split_mollie_customer_ids(stored_customer_id):
            try:
                return self.client.get_customer(listed_id).id
            except Exception as e:
                if not is_payment_not_found(e):
                    # A 5xx/timeout says nothing about whether the customer exists: creating another
                    # customer (and subscription) could orphan the one that does (#4011).
                    self._refuse_lookup_unavailable(f"Mollie customer {listed_id}", e)
                frappe.logger().warning(f"Stored Mollie customer {listed_id} not retrievable: {e}")
                # A real 404: stale id - try the next, else fall through and create a fresh customer.
        return self.client.create_customer(self._mollie_customer_payload(customer_data)).id

    def _get_active_subscription(self, customer_id: Optional[str], subscription_id: str) -> Optional[Any]:
        """
        Return the Mollie subscription if it still exists and is active or
        pending; otherwise None (so the caller provisions a fresh one).
        """
        try:
            subscription = self.client.get_subscription(customer_id, subscription_id)
        except Exception as e:
            if not is_payment_not_found(e):
                # Not "gone": a 5xx/timeout. Returning None here made the caller provision a SECOND
                # subscription while the first kept billing (#4011).
                self._refuse_lookup_unavailable(f"subscription {subscription_id}", e)
            frappe.logger().warning(f"Stored subscription {subscription_id} not retrievable: {e}")
            return None
        if getattr(subscription, "status", None) in ("active", "pending"):
            return subscription
        return None

    def _subscription_result(
        self,
        customer_id: Optional[str],
        mollie_subscription: Any,
        message: str = "Subscription created successfully",
    ) -> Dict[str, Any]:
        """Build the standard create-subscription result dict."""
        return {
            "status": "success",
            "customer_id": customer_id,
            "subscription_id": mollie_subscription.id,
            "subscription_status": mollie_subscription.status,
            "next_payment_date": getattr(mollie_subscription, "next_payment_date", None),
            "message": message,
        }

    def cancel_subscription(
        self,
        customer_id: str,
        subscription_id: str,
        reason: str = "Customer request",
        owner_doctype: Optional[str] = None,
        owner_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Cancel a subscription.

        Args:
            customer_id: Mollie customer ID
            subscription_id: Subscription to cancel
            reason: Cancellation reason
            owner_doctype: Owning DocType ("Member"/"Donor"). When given with
                owner_name, the owning record is updated directly instead of
                being reverse-resolved from the (non-unique) subscription id.
            owner_name: Owning record name

        Returns:
            Dict with cancellation results
        """
        try:
            frappe.logger().info(f"❌ Cancelling subscription {subscription_id}")

            # Cancel in Mollie
            self.client.cancel_subscription(customer_id, subscription_id)

            # Flip the owning Member/Donor onto the cancelled status.
            self._update_subscription_status(subscription_id, "canceled", reason, owner_doctype, owner_name)

            frappe.logger().info(f"✅ Subscription cancelled: {subscription_id}")

            # Standard cancel result shape.
            return {
                "status": "success",
                "subscription_id": subscription_id,
                "message": "Subscription cancelled successfully",
            }

        except Exception as e:
            error_msg = f"Failed to cancel subscription {subscription_id}: {e}"
            frappe.log_error(title="Subscription Cancellation Error", message=error_msg)
            raise MolliePaymentError(error_msg, original_error=e)

    def get_payment_status(self, payment_id: str) -> Dict[str, Any]:
        """
        Get the current status of a payment.

        Args:
            payment_id: Mollie payment ID

        Returns:
            Dict with payment status information
        """
        try:
            mollie_payment = self.client.get_payment(payment_id)

            return {
                "payment_id": payment_id,
                "status": mollie_payment.status,
                "amount": {
                    "value": mollie_payment.amount["value"],
                    "currency": mollie_payment.amount["currency"],
                },
                "description": mollie_payment.description,
                "created_at": mollie_payment.created_at,
                "paid_at": getattr(mollie_payment, "paid_at", None),
            }

        except Exception as e:
            error_msg = f"Failed to get payment status for {payment_id}: {e}"
            frappe.log_error(title="Payment Status Error", message=error_msg)
            raise MolliePaymentError(error_msg, payment_id=payment_id, original_error=e)

    def _validate_donation_payment_data(self, donation_doc: Any, form_data: Dict[str, Any]) -> None:
        """Validate donation and form data for payment creation."""
        if not donation_doc:
            raise MollieValidationError("Donation document is required")

        # Use validate_mollie_amount for proper validation and error handling
        if not form_data.get("amount"):
            raise MollieValidationError("Amount is required")

        try:
            validate_mollie_amount(form_data["amount"])
        except ValueError as e:
            raise MollieValidationError(f"Invalid amount: {e}") from e

        if not form_data.get("currency"):
            raise MollieValidationError("Currency is required")

        if not form_data.get("return_url"):
            raise MollieValidationError("Return URL is required")

        # The payment is built from the Donation, so what the caller passes must agree with it.
        # A mismatch is refused, not replaced: a caller that disagrees with the document is
        # wrong about something, and charging the document's amount would hide that.
        if not _amounts_agree(form_data["amount"], donation_doc.amount):
            raise MollieValidationError(
                f"Payment amount {form_data['amount']} does not match donation {donation_doc.name} "
                f"({donation_doc.amount})"
            )
        if str(form_data["currency"]).upper() != get_mollie_currency():
            raise MollieValidationError(
                f"Payment currency {form_data['currency']} is not the donation currency "
                f"{get_mollie_currency()}"
            )
        if not _is_own_site_url(form_data["return_url"]):
            raise MollieValidationError("Return URL must point to this site")
        if form_data.get("method") and form_data["method"] not in _mollie_payment_methods():
            raise MollieValidationError(f"Unsupported payment method: {form_data['method']}")

    def _validate_subscription_data(
        self, customer_data: Dict[str, Any], subscription_data: Dict[str, Any]
    ) -> None:
        """Validate customer and subscription data."""
        if not customer_data.get("email"):
            raise MollieValidationError("Customer email is required")

        if not subscription_data.get("amount"):
            raise MollieValidationError("Subscription amount is required")

        # Mollie's subscription API requires `amount` as a {"value", "currency"}
        # dict, so callers pass that shape. Validate the numeric value out of it
        # (a bare scalar is also accepted for backward compatibility).
        amount = subscription_data["amount"]
        if isinstance(amount, dict):
            if "value" not in amount:
                raise MollieValidationError("Subscription amount dict must contain a 'value' key")
            amount_value = amount["value"]
        else:
            amount_value = amount
        try:
            validate_mollie_amount(amount_value)
        except (ValueError, TypeError) as e:
            raise MollieValidationError(f"Invalid subscription amount: {e}") from e

        if not subscription_data.get("interval"):
            raise MollieValidationError("Subscription interval is required")

        # Validate interval format (should be like "1 month", "3 months", "1 day")
        interval = subscription_data["interval"]
        if not self._is_valid_interval(interval):
            raise MollieValidationError(f"Invalid interval format: {interval}")

    def _is_valid_interval(self, interval: str) -> bool:
        """Validate subscription interval format.

        Delegates so there is one grammar for one API. This used to be a separate
        implementation that accepted "0 months" and "-1 months" (both refused by
        Mollie) -- two divergent notions of "valid" for the same endpoint is the
        shape of defect this whole change is about.
        """
        return is_valid_mollie_interval(interval)

    def _prepare_payment_data(self, donation_doc: Any, form_data: Dict[str, Any]) -> Dict[str, Any]:
        """Prepare payment data for Mollie API."""
        # Core metadata (whitelisted, non-PII)
        base_metadata = {
            # Webhook handler expects donation-first flow format
            "reference_doctype": "Donation",
            "reference_docname": donation_doc.name,
            # Keep original fields for backward compatibility
            "donation_id": donation_doc.name,
            "donation_type": getattr(donation_doc, "donation_type", "general"),
        }

        # The metadata of a donation payment is built here; a ``metadata`` passed in form_data
        # is not merged (no caller passes one, and it would reach Mollie, which the webhook
        # reads back).
        sanitized_metadata = merge_metadata_safely(base_metadata, None)

        # Amount and currency come from the Donation (_validate_donation_payment_data has
        # already refused a caller value that disagrees); sequenceType is never read from the
        # caller -- the recurring path sets it itself.
        payment_data = {
            "amount": format_mollie_amount(donation_doc.amount, get_mollie_currency()),
            "description": f"Donation {donation_doc.name}",
            "redirectUrl": form_data["return_url"],
            "webhookUrl": self.client.get_webhook_url(),
            "metadata": sanitized_metadata,
        }

        # Add optional payment method restrictions
        if form_data.get("method"):
            payment_data["method"] = form_data["method"]

        return payment_data

    def _resolve_customer_by_email(
        self, customer_data: Dict[str, Any], fail_closed: bool = False
    ) -> Dict[str, Any]:
        """
        Resolve the Mollie customer by Donor email - the fallback for donation
        flows that do not name an explicit owner record.

        ``fail_closed`` (the unowned subscription create, #4011): a Mollie lookup failing with
        anything but a 404 returns an error response instead of falling through to a fresh customer.
        The donation payment callers keep the fail-open default.

        Uses SELECT ... FOR UPDATE on the Donor row so concurrent requests for
        the same donor cannot create duplicate Mollie customers.

        More than one Donor sharing this e-mail is an unresolvable
        ambiguity: reading an existing mollie_customer_id off one of them,
        or writing a newly-created one onto one of them, would be a
        financially-relevant misattribution to a possibly-unrelated donor
        - the same rule #1356/#1384/#1389/#1392/#1406 established for every
        other Donor-by-email sibling (#1396). Falls back to
        _create_mollie_customer_only (the same "no owner record" path
        already used when zero Donors match) so the payment still succeeds
        without touching either ambiguous Donor.
        """
        email = customer_data["email"]

        # Quick path: no Donor with this email -> no race, create without a lock.
        existing_donors = frappe.get_all(
            "Donor", filters={"donor_email": email}, fields=["name", "mollie_customer_id"]
        )
        if not existing_donors:
            return self._create_mollie_customer_only(customer_data, idempotent=fail_closed)

        if len(existing_donors) > 1:
            # MAINTAINER DECISION (#1396): on ambiguity, create a fresh Mollie
            # customer written to no Donor - deliberately NOT #1389's
            # refuse-on-ambiguity. #1389 guards check_donor_exists, called only
            # from an authenticated/internal duplicate-creation check, where
            # refusing costs nothing. This resolves a public donation/subscription
            # payment: refusing would fail that payment for a member of the
            # public, so availability wins. Accepted cost: an extra Mollie
            # customer object with no linked Donor, plus the DONOR_001 log below
            # for admin review.
            donor_names = [d["name"] for d in existing_donors]
            frappe.logger("verenigingen.donor_mapping").warning(
                f"Multiple donors ({len(existing_donors)}) found for donor_email={email!r}. "
                f"Refusing to read/write an arbitrary one: {donor_names}"
            )
            log_operation_error(
                "DONOR_001",
                f"donor_email {email}",
                additional_info={"donor_email": email, "matching_donors": donor_names},
            )
            return self._create_mollie_customer_only(customer_data, idempotent=fail_closed)

        donor_name = existing_donors[0]["name"]

        # The FOR UPDATE below takes the Donor lock inside the ambient request
        # transaction; commit()/rollback() release it. Deliberately NO
        # frappe.db.begin(), for the same reason as _create_owner_subscription
        # above: START TRANSACTION raises ImplicitCommitError once the request has
        # written anything, and MolliePaymentError is swallowed into a generic
        # error response by the callers. Measured 2026-07-26 that both live
        # callers (create_recurring_donation_payment via public_donation_service,
        # which commits in _save_donation_as_system_user, and
        # unified_payment_api.create_subscription) currently arrive clean - but
        # that is a caller-side accident, not a property of this function.
        try:
            donor = DocType("Donor")
            locked_row = (
                frappe.qb.from_(donor)
                .select(donor.mollie_customer_id)
                .where(donor.name == donor_name)
                .for_update()
                .run(as_dict=True)
            )

            if not locked_row:
                frappe.db.commit()
                return self._create_mollie_customer_only(customer_data, idempotent=fail_closed)

            existing_customer_id = locked_row[0].get("mollie_customer_id")
            # The field may be a comma-separated list (#3251, #2675): first listed id that resolves.
            for listed_id in split_mollie_customer_ids(existing_customer_id):
                try:
                    customer = self.client.get_customer(listed_id)
                    frappe.db.commit()  # Release lock
                    frappe.logger().info(
                        f"Found existing Mollie customer {customer.id} for donor {donor_name}"
                    )
                    return {"status": "found", "customer_id": customer.id}
                except Exception as e:
                    if fail_closed and not is_payment_not_found(e):
                        self._refuse_lookup_unavailable(f"Mollie customer {listed_id}", e)
                    frappe.logger().warning(f"Existing customer ID {listed_id} not found in Mollie: {e}")
                    # Stale id - try the next, else fall through and create a fresh customer.

            customer = self.client.create_customer(self._mollie_customer_payload(customer_data))
            frappe.db.set_value(
                "Donor",
                donor_name,
                "mollie_customer_id",
                field_value_after_resolving(existing_customer_id, customer.id, "Donor"),
                update_modified=False,
            )
            frappe.db.commit()  # Commit and release lock
            frappe.logger().info(f"Saved customer ID {customer.id} to donor {donor_name}")
            return {"status": "created", "customer_id": customer.id}

        except Exception as e:
            frappe.db.rollback()
            error_msg = f"Failed to create or get Mollie customer: {e}"
            frappe.log_error(title="Mollie Customer Error", message=error_msg)
            return create_error_response(error_msg)

    def _create_mollie_customer_only(
        self, customer_data: Dict[str, Any], idempotent: bool = False
    ) -> Dict[str, Any]:
        """
        Create a Mollie customer without recording it on any Frappe document.

        ``idempotent`` (the unowned subscription create, #4011): the create carries a key built from the
        payload, so a repeat for the same e-mail within Mollie's hour gets the FIRST customer back and
        its subscription create then carries the same key. Nothing local records such a customer.
        """
        try:
            payload = self._mollie_customer_payload(customer_data)
            if idempotent:
                key = (
                    "verenigingen-cust-"
                    + hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[
                        :40
                    ]
                )
                customer = self.client.create_customer(payload, idempotency_key=key)
            else:
                customer = self.client.create_customer(payload)
            frappe.logger().info(f"Created new Mollie customer {customer.id} (no owner record)")
            return {"status": "created", "customer_id": customer.id}
        except Exception as e:
            error_msg = f"Failed to create Mollie customer: {e}"
            frappe.log_error(title="Mollie Customer Error", message=error_msg)
            return create_error_response(error_msg)

    def _mollie_customer_payload(self, customer_data: Dict[str, Any]) -> Dict[str, Any]:
        """Build the customer dict passed to the Mollie SDK (name/email/locale/metadata)."""
        payload = {
            "name": customer_data.get("name", ""),
            "email": customer_data["email"],
        }
        if customer_data.get("locale"):
            payload["locale"] = customer_data["locale"]
        if customer_data.get("metadata"):
            payload["metadata"] = customer_data["metadata"]
        return payload

    def _update_donation_with_payment(self, donation_doc: Any, mollie_payment: Any) -> None:
        """Update donation document with Mollie payment details."""
        donation_doc.db_set("payment_id", mollie_payment.id)
        # Note: payment_status and payment_url fields don't exist in current Donation DocType schema
        # The payment_id is sufficient for tracking and webhook processing

        # Save payment amount in case it differs from requested amount (use centralized extractor)
        extractor = get_payment_data_extractor()
        payment_amount = extractor.extract_amount(mollie_payment, allow_zero=False)
        # Use Decimal for precise comparison to avoid floating-point issues
        if not _amounts_agree(payment_amount, donation_doc.amount):
            frappe.logger().warning(
                f"Payment amount {payment_amount} differs from donation amount {donation_doc.amount}"
            )

    def _update_subscription_status(
        self,
        subscription_id: str,
        status: str,
        reason: str = "",
        owner_doctype: Optional[str] = None,
        owner_name: Optional[str] = None,
    ) -> None:
        """
        Flip the owning Member/Donor's subscription status after a cancel.

        When the owner is known (the caller had the record in hand) it is used
        directly. Otherwise the owner is reverse-resolved by
        `mollie_subscription_id` - Member before Donor - which is best-effort:
        `mollie_subscription_id` carries no uniqueness constraint, so a missing
        match is logged as an error rather than passing silently.
        """
        cancel_values = {
            "subscription_status": status,
            "subscription_cancelled_date": frappe.utils.today(),
        }

        if owner_doctype and owner_name:
            self._update_owner_record(owner_doctype, owner_name, cancel_values)
            frappe.logger().info(
                f"{owner_doctype} {owner_name}: subscription {subscription_id} -> {status} ({reason})"
            )
            return

        for candidate_doctype in ("Member", "Donor"):
            candidate_name = frappe.db.get_value(
                candidate_doctype, {"mollie_subscription_id": subscription_id}, "name"
            )
            if candidate_name:
                self._update_owner_record(candidate_doctype, candidate_name, cancel_values)
                frappe.logger().info(
                    f"{candidate_doctype} {candidate_name}: subscription "
                    f"{subscription_id} -> {status} ({reason})"
                )
                return

        # The Mollie-side cancel succeeded but no local record was updated -
        # surface it so the inconsistency can be reconciled.
        frappe.log_error(
            title="Mollie Subscription Cancel",
            message=f"Cancelled Mollie subscription {subscription_id} but found no owning "
            f"Member/Donor to update (reason: {reason})",
        )

    def _update_owner_record(self, owner_doctype: str, owner_name: str, values: Dict[str, Any]) -> None:
        """
        Write subscription fields onto a Member/Donor record.

        Any field the DocType does not define is skipped - Donor, unlike
        Member, has no subscription_status / next_payment_date fields.
        """
        meta = frappe.get_meta(owner_doctype)
        payload = {key: value for key, value in values.items() if meta.has_field(key)}
        if payload:
            frappe.db.set_value(owner_doctype, owner_name, payload, update_modified=False)

    def get_client_info(self) -> Dict[str, Any]:
        """Get information about the Mollie client configuration."""
        return {
            "is_test_mode": self.client.is_test_mode(),
            "webhook_url": self.client.get_webhook_url(),
            "api_key_type": "test" if self.client.is_test_mode() else "live",
        }
