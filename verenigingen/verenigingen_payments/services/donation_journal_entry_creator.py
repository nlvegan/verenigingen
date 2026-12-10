"""
Donation Journal Entry Creator Service

Creates Journal Entries for donation payments. This is the correct accounting
treatment for donations (not Payment Entries, which are for receivables).

Architecture:
    Mollie Webhook → Bank Transaction → Journal Entry → Record Updates
                     (deposit)          (Debit: Mollie Clearing, Credit: Donation Income)

The Bank Transaction represents the bank statement line item.
The Journal Entry records the actual accounting entry (income recognition).
"""

from typing import Any, Dict, Optional

import frappe
from frappe.utils import flt, getdate, nowdate

from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.services.journal_entry_booking_support import (
    discard_unposted_journal_entry,
    reconcile_bank_transaction_with_journal_entry,
    resolve_journal_entry_by_reference,
)


class DonationJournalEntryCreator:
    """
    Service for creating Journal Entries for donation payments.

    Uses the correct accounting treatment:
    - Debit: Mollie Clearing Account (or cash/bank account)
    - Credit: Donation Income Account

    This is distinct from Payment Entries which handle receivables/payables.
    """

    def __init__(self):
        """Initialize with configuration from Mollie settings."""
        self._config = None

    def _resolve_company(self, donation_doc: Any) -> Optional[str]:
        """
        Resolve company for donation journal entry.

        Fallback order:
        1. donation_doc.company (if set on donation)
        2. Verenigingen Settings.company

        Returns:
            Company name or None if not resolvable
        """
        company = getattr(donation_doc, "company", None)
        if not company:
            settings = frappe.get_single("Verenigingen Settings")
            company = settings.company
            if not company:
                frappe.logger().error("No company on donation and no default in Verenigingen Settings")
                return None
        return company

    def create_from_mollie_payment(
        self,
        payment_data: Dict[str, Any],
        donation_doc: Any,
        bank_transaction_name: Optional[str] = None,
    ) -> Optional[str]:
        """
        Create Journal Entry from Mollie payment for a donation.

        Args:
            payment_data: Mollie payment data dict (id, amount, paid_at, etc.)
            donation_doc: The Donation document
            bank_transaction_name: Optional Bank Transaction to link

        Returns:
            Journal Entry name if created, None on failure
        """
        payment_id = payment_data.get("id")

        # Idempotency check - avoid duplicate Journal Entries
        from verenigingen.verenigingen_payments.utils.payment_data_extractor import get_payment_data_extractor

        existing_je = resolve_journal_entry_by_reference(
            payment_id, get_payment_data_extractor().extract_amount(payment_data, allow_zero=False) or None
        )
        if existing_je:
            frappe.logger().info(f"Journal Entry already exists for {payment_id}: {existing_je}")
            self._link_posted_entry_to_donation(donation_doc.name, existing_je)
            # Still attempt reconciliation in case it wasn't done previously
            if bank_transaction_name:
                from verenigingen.verenigingen_payments.utils.payment_data_extractor import (
                    get_payment_data_extractor,
                )

                extractor = get_payment_data_extractor()
                amount = extractor.extract_amount(payment_data, allow_zero=False) or 0
                reconcile_bank_transaction_with_journal_entry(bank_transaction_name, existing_je, flt(amount))
            return existing_je

        # Resolve company
        company = self._resolve_company(donation_doc)
        if not company:
            return None

        # Get configuration
        config = self._get_config(company)
        if config.get("error"):
            frappe.logger().error(f"Configuration error: {config['error']}")
            return None

        # Extract payment details
        from verenigingen.verenigingen_payments.utils.payment_data_extractor import get_payment_data_extractor

        extractor = get_payment_data_extractor()
        amount = extractor.extract_amount(payment_data, allow_zero=False)
        if not amount:
            frappe.logger().error(f"Invalid or zero amount for payment {payment_id}")
            return None

        # Get posting date from payment or donation
        # The site-local day of the event, not the UTC day (#2378)
        from ..utils.timezone_utils import mollie_timestamp_to_local_date

        paid_at = payment_data.get("paid_at") or payment_data.get("created_at")
        posting_date = mollie_timestamp_to_local_date(paid_at)
        if not posting_date:
            posting_date = donation_doc.donation_date or nowdate()

        # Create Journal Entry
        # NOTE: Customer/party info is tracked on Bank Transaction, not Journal Entry
        # (ERPNext only allows party on Receivable/Payable accounts)
        je_name = self._create_journal_entry(
            posting_date=posting_date,
            company=company,
            amount=amount,
            reference_number=payment_id,
            donation_name=donation_doc.name,
            donor_name=donation_doc.donor,
            clearing_account=config["clearing_account"],
            income_account=config["income_account"],
            cost_center=config.get("cost_center"),
            bank_transaction_name=bank_transaction_name,
        )

        # Write Journal Entry reference back to Donation record
        if je_name:
            self._update_donation_journal_entry(donation_doc.name, je_name)

        return je_name

    def create_from_dict(
        self,
        transaction_data: Dict[str, Any],
        donation_doc: Any,
    ) -> Optional[str]:
        """
        Create Journal Entry from generic transaction data.

        Args:
            transaction_data: Dict with amount, date, reference_number
            donation_doc: The Donation document

        Returns:
            Journal Entry name if created, None on failure
        """
        reference_number = transaction_data.get("reference_number", "")

        # Idempotency check
        if reference_number:
            existing_je = resolve_journal_entry_by_reference(
                reference_number, flt(transaction_data.get("amount", 0)) or None
            )
            if existing_je:
                frappe.logger().info(f"Journal Entry already exists: {existing_je}")
                self._link_posted_entry_to_donation(donation_doc.name, existing_je)
                return existing_je

        # Resolve company
        company = self._resolve_company(donation_doc)
        if not company:
            return None

        # Get configuration
        config = self._get_config(company)
        if config.get("error"):
            frappe.logger().error(f"Configuration error: {config['error']}")
            return None

        amount = flt(transaction_data.get("amount", 0))
        if not amount:
            frappe.logger().error("Invalid or zero amount in transaction data")
            return None

        posting_date = transaction_data.get("date")
        if isinstance(posting_date, str):
            posting_date = getdate(posting_date)
        if not posting_date:
            posting_date = donation_doc.donation_date or nowdate()

        # NOTE: Customer/party info is tracked on Bank Transaction, not Journal Entry
        je_name = self._create_journal_entry(
            posting_date=posting_date,
            company=company,
            amount=amount,
            reference_number=reference_number,
            donation_name=donation_doc.name,
            donor_name=donation_doc.donor,
            clearing_account=config["clearing_account"],
            income_account=config["income_account"],
            cost_center=config.get("cost_center"),
        )

        # Write Journal Entry reference back to Donation record
        if je_name:
            self._update_donation_journal_entry(donation_doc.name, je_name)

        return je_name

    def _link_posted_entry_to_donation(self, donation_name: str, journal_entry_name: str) -> None:
        """Set the Donation marker for an entry that was finished by a later resubmit (#2535).

        Donation.journal_entry is what tells a staff cancel (set) from a discarded
        submit (empty); a draft finished here posts without it ever having been
        written, so a later staff cancel would read as a discard and be re-booked.
        """
        if frappe.db.get_value("Journal Entry", journal_entry_name, "docstatus") != 1:
            return
        if not frappe.db.get_value("Donation", donation_name, "journal_entry"):
            self._update_donation_journal_entry(donation_name, journal_entry_name)

    def _update_donation_journal_entry(self, donation_name: str, journal_entry_name: str) -> None:
        """
        Update the Donation record with the Journal Entry reference.

        Args:
            donation_name: Name of the Donation record
            journal_entry_name: Name of the Journal Entry to link
        """
        try:
            frappe.db.set_value(
                "Donation",
                donation_name,
                "journal_entry",
                journal_entry_name,
                update_modified=False,
            )
            frappe.logger().info(f"Updated Donation {donation_name} with Journal Entry {journal_entry_name}")
        except Exception as e:
            frappe.logger().error(
                f"Failed to update Donation {donation_name} with Journal Entry {journal_entry_name}: {e}"
            )
            # Don't raise - JE was created successfully, just couldn't link back

    def _get_config(self, company: str) -> Dict[str, Any]:
        """
        Get accounting configuration for donation journal entries.

        Returns:
            Dict with clearing_account, income_account, cost_center or error
        """
        if self._config and self._config.get("company") == company:
            return self._config

        try:
            # Get Mollie clearing account
            from verenigingen.verenigingen_payments.services.mollie_configuration_service import (
                get_mollie_config,
            )

            mollie_config = get_mollie_config()
            clearing_account = mollie_config.get_clearing_account()

            # Get donation income account from Verenigingen Settings
            settings = frappe.get_single("Verenigingen Settings")
            income_account = settings.get("unrestricted_donation_account")

            if not income_account:
                # Fallback to company default income account
                income_account = frappe.db.get_value("Company", company, "default_income_account")

            if not income_account:
                # Last resort - find any income account
                income_account = frappe.db.get_value(
                    "Account",
                    {
                        "company": company,
                        "account_type": "Income Account",
                        "is_group": 0,
                    },
                    "name",
                )

            if not clearing_account:
                return {"error": "Mollie clearing account not configured"}
            if not income_account:
                return {"error": "Donation income account not configured"}

            # Get cost center
            cost_center = frappe.db.get_value("Company", company, "cost_center")

            self._config = {
                "company": company,
                "clearing_account": clearing_account,
                "income_account": income_account,
                "cost_center": cost_center,
            }

            return self._config

        except Exception as e:
            return {"error": str(e)}

    def _create_journal_entry(
        self,
        posting_date,
        company: str,
        amount: float,
        reference_number: str,
        donation_name: str,
        donor_name: Optional[str],
        clearing_account: str,
        income_account: str,
        cost_center: Optional[str] = None,
        bank_transaction_name: Optional[str] = None,
    ) -> Optional[str]:
        """
        Create and submit Journal Entry using secure operations framework.

        Accounting entries:
            Debit:  Mollie Clearing Account (asset increases - we received money)
            Credit: Donation Income Account (income recognized)
        """
        try:
            # Build remark
            remark_parts = [f"Donation payment: {donation_name}"]
            if donor_name:
                remark_parts.append(f"Donor: {donor_name}")
            if reference_number:
                remark_parts.append(f"Ref: {reference_number}")
            user_remark = " | ".join(remark_parts)

            # Create Journal Entry
            je = frappe.new_doc("Journal Entry")
            je.voucher_type = "Journal Entry"
            je.company = company
            je.posting_date = posting_date
            # Only set the reference pair when there is a reference number. ERPNext's
            # validate_cheque_info rejects submit ("Reference No is mandatory if you
            # entered Reference Date") when cheque_date is set but cheque_no is empty,
            # which secure_document_operation would silently swallow -> no JE created.
            if reference_number:
                je.cheque_no = reference_number  # Journal Entry uses cheque_no for reference
                je.cheque_date = posting_date
            je.user_remark = user_remark

            # Debit entry - Mollie Clearing (we received money)
            debit_entry = {
                "account": clearing_account,
                "debit_in_account_currency": flt(amount),
                "credit_in_account_currency": 0,
                "user_remark": f"Donation received: {donation_name}",
            }
            if cost_center:
                debit_entry["cost_center"] = cost_center
            je.append("accounts", debit_entry)

            # Credit entry - Donation Income (income recognized)
            # NOTE: Party Type and Party are NOT set on income accounts - ERPNext only
            # allows party data on Receivable/Payable accounts. The donor reference is
            # tracked via user_remark and the Bank Transaction party fields instead.
            credit_entry = {
                "account": income_account,
                "debit_in_account_currency": 0,
                "credit_in_account_currency": flt(amount),
                "user_remark": f"Donation income: {donation_name}"
                + (f" | Donor: {donor_name}" if donor_name else ""),
            }
            if cost_center:
                credit_entry["cost_center"] = cost_center
            je.append("accounts", credit_entry)

            # Create using secure operations framework
            create_result = secure_document_operation(
                operation="create",
                doc=je,
                justification=f"Donation Journal Entry for {donation_name} (ref: {reference_number})",
                required_permissions=["Journal Entry:create"],
                allow_system_user=True,
            )

            if not create_result.success:
                error_msg = ", ".join(create_result.errors) if create_result.errors else "Unknown error"
                frappe.logger().error(f"Failed to create Journal Entry: {error_msg}")
                return None

            je = create_result.document

            # Submit the Journal Entry
            submit_result = secure_document_operation(
                operation="submit",
                doc=je,
                justification=f"Journal Entry submission for donation {donation_name}",
                required_permissions=["Journal Entry:submit"],
                allow_system_user=True,
            )

            if not submit_result.success:
                # See #385: a failed submit does NOT leave a draft. db_update()
                # already wrote docstatus=1 before on_submit (GL posting) threw,
                # so the entry can be sitting there one-sided and still claiming
                # this reference for resolve_journal_entry_by_reference(). Undo it
                # the same way the refund/reversal siblings in this package do.
                return discard_unposted_journal_entry(
                    je.name,
                    subject=f"donation {donation_name}",
                    error_message=(
                        ", ".join(submit_result.errors) if submit_result.errors else "Unknown error"
                    ),
                )

            frappe.logger().info(
                f"Created and submitted Journal Entry {je.name} for donation {donation_name}"
            )

            # Reconcile Bank Transaction with this Journal Entry
            if bank_transaction_name:
                reconcile_bank_transaction_with_journal_entry(bank_transaction_name, je.name, flt(amount))

            return je.name

        except NON_RESUMABLE_DB_ERRORS:
            # The reconcile helper re-raises a lock error (#3741); it must reach the webhook, not become None.
            raise
        except Exception as e:
            frappe.logger().error(f"Failed to create Journal Entry: {e}")
            frappe.log_error(
                title="Donation Journal Entry Error",
                message=f"Journal Entry creation failed for donation {donation_name}: {e}",
            )
            return None


def get_donation_journal_entry_creator() -> DonationJournalEntryCreator:
    """Factory function to get DonationJournalEntryCreator instance."""
    return DonationJournalEntryCreator()
