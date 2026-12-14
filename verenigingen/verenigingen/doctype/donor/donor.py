# Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.contacts.address_and_contact import load_address_and_contact
from frappe.model.document import Document
from frappe.utils import cstr, validate_email_address
from frappe.utils.password import decrypt, encrypt

from verenigingen.services.customer_group_resolver import resolve_non_group_customer_group
from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout


class Donor(Document):
    def onload(self):
        """Load address and contacts in `__onload`"""
        load_address_and_contact(self)

        # Decrypt BSN/RSIN for authorized users only
        if self.has_permlevel_access():
            self.decrypt_sensitive_fields()

    def validate(self):
        if self.donor_email:
            validate_email_address(self.donor_email.strip(), True)

        # Validate BSN/RSIN format before encryption
        self.validate_tax_identifiers()

        # Set ANBI consent date if consent is given
        if self.anbi_consent and not self.anbi_consent_date:
            self.anbi_consent_date = frappe.utils.now()

        # NOTE: Customer sync handled by document event handlers in hooks.py after save

    def before_save(self):
        """Encrypt sensitive fields before saving"""
        self.encrypt_sensitive_fields()

    def has_permlevel_access(self):
        """Check if user has permlevel 1 access to this doctype"""
        # Check if user has read permission on the document first
        if not frappe.has_permission(self.doctype, ptype="read"):
            return False

        # Check if user has permlevel 1 access by checking user permissions
        # This is a simplified check - in production you might want more sophisticated logic
        user_roles = frappe.get_roles(frappe.session.user)

        # System Manager and Administrator roles typically have all permissions
        if Roles.SYSTEM_MANAGER in user_roles or "Administrator" in user_roles:
            return True

        # Check if user has specific roles that should have permlevel access
        # You can customize this based on your role structure
        privileged_roles = [Roles.VERENIGINGEN_ADMIN, "Donor Administrator", Roles.FINANCIAL_MANAGER]
        return any(role in user_roles for role in privileged_roles)

    def validate_tax_identifiers(self):
        """Validate BSN and RSIN format"""
        # BSN validation (9 digits)
        # Skip validation if already encrypted (was validated during original save)
        if self.bsn_citizen_service_number and not self.is_encrypted(self.bsn_citizen_service_number):
            bsn = re.sub(r"\D", "", self.bsn_citizen_service_number)  # Remove non-digits
            if len(bsn) != 9:
                frappe.throw(_("BSN must be exactly 9 digits"))

            # BSN eleven-proof validation
            if not self.validate_bsn_eleven_proof(bsn):
                frappe.throw(_("Invalid BSN number (failed eleven-proof validation)"))

            # Store cleaned BSN
            self.bsn_citizen_service_number = bsn

        # RSIN validation (8 or 9 digits)
        # Skip validation if already encrypted (was validated during original save)
        if self.rsin_organization_tax_number and not self.is_encrypted(self.rsin_organization_tax_number):
            rsin = re.sub(r"\D", "", self.rsin_organization_tax_number)  # Remove non-digits
            if len(rsin) not in [8, 9]:
                frappe.throw(_("RSIN must be 8 or 9 digits"))

            # For 9-digit RSINs, apply eleven-proof validation
            if len(rsin) == 9 and not self.validate_rsin_eleven_proof(rsin):
                frappe.throw(_("Invalid RSIN number (failed eleven-proof validation)"))

            # Store cleaned RSIN
            self.rsin_organization_tax_number = rsin

    def validate_bsn_eleven_proof(self, bsn):
        """Validate BSN using eleven-proof algorithm"""
        if len(bsn) != 9:
            return False

        try:
            # Convert to list of integers
            digits = [int(d) for d in bsn]

            # Apply eleven-proof algorithm
            # (9×A + 8×B + 7×C + 6×D + 5×E + 4×F + 3×G + 2×H + -1×I) must be divisible by 11
            weights = [9, 8, 7, 6, 5, 4, 3, 2, -1]
            total = sum(digit * weight for digit, weight in zip(digits, weights))

            return total % 11 == 0
        except (ValueError, TypeError) as e:
            frappe.log_error(f"BSN eleven-proof validation failed for {bsn}: {e}", "DonorValidation")
            return False

    def validate_rsin_eleven_proof(self, rsin):
        """Validate RSIN using eleven-proof algorithm"""
        if len(rsin) != 9:
            return False

        try:
            # Convert to list of integers
            digits = [int(d) for d in rsin]

            # Apply eleven-proof algorithm for RSIN
            # (9×A + 8×B + 7×C + 6×D + 5×E + 4×F + 3×G + 2×H + 1×I) must be divisible by 11
            weights = [9, 8, 7, 6, 5, 4, 3, 2, 1]  # Note: last weight is 1 for RSIN (vs -1 for BSN)
            total = sum(digit * weight for digit, weight in zip(digits, weights))

            return total % 11 == 0
        except (ValueError, TypeError) as e:
            frappe.log_error(f"RSIN eleven-proof validation failed for {rsin}: {e}", "DonorValidation")
            return False

    def encrypt_sensitive_fields(self):
        """Encrypt BSN and RSIN fields before saving"""
        # Check if fields need encryption (not already encrypted)
        if self.bsn_citizen_service_number and not self.is_encrypted(self.bsn_citizen_service_number):
            self.bsn_citizen_service_number = self.encrypt_field(self.bsn_citizen_service_number)

        if self.rsin_organization_tax_number and not self.is_encrypted(self.rsin_organization_tax_number):
            self.rsin_organization_tax_number = self.encrypt_field(self.rsin_organization_tax_number)

    def decrypt_sensitive_fields(self):
        """Decrypt BSN and RSIN fields for authorized users"""
        try:
            if self.bsn_citizen_service_number and self.is_encrypted(self.bsn_citizen_service_number):
                decrypted_bsn = self.decrypt_field(self.bsn_citizen_service_number)
                # Mask for display (show only last 4 digits)
                self.bsn_citizen_service_number = self.mask_identifier(decrypted_bsn)

            if self.rsin_organization_tax_number and self.is_encrypted(self.rsin_organization_tax_number):
                decrypted_rsin = self.decrypt_field(self.rsin_organization_tax_number)
                # Mask for display (show only last 4 digits)
                self.rsin_organization_tax_number = self.mask_identifier(decrypted_rsin)
        except Exception as e:
            frappe.log_error(f"Failed to decrypt donor fields: {str(e)}", "Donor Decryption Error")

    def encrypt_field(self, value):
        """Encrypt a field value"""
        if not value:
            return value

        # Add prefix to indicate encryption
        return f"ENC:{encrypt(cstr(value))}"

    def decrypt_field(self, value):
        """Decrypt a field value"""
        if not value or not value.startswith("ENC:"):
            return value

        try:
            # Remove prefix and decrypt
            encrypted_value = value[4:]  # Remove "ENC:" prefix
            return decrypt(encrypted_value)
        except Exception:
            return value

    def is_encrypted(self, value):
        """Check if a value is encrypted"""
        return value and value.startswith("ENC:")

    def mask_identifier(self, identifier):
        """Mask identifier for display, showing only last 4 digits"""
        if not identifier or len(identifier) < 4:
            return identifier

        return "*" * (len(identifier) - 4) + identifier[-4:]

    def get_decrypted_bsn(self):
        """Get decrypted BSN for authorized users (for ANBI reporting)"""
        if not self.has_permlevel_access():
            frappe.throw(_("Insufficient permissions to access BSN"))

        if self.bsn_citizen_service_number and self.is_encrypted(self.bsn_citizen_service_number):
            return self.decrypt_field(self.bsn_citizen_service_number)

        return self.bsn_citizen_service_number

    def get_decrypted_rsin(self):
        """Get decrypted RSIN for authorized users (for ANBI reporting)"""
        if not self.has_permlevel_access():
            frappe.throw(_("Insufficient permissions to access RSIN"))

        if self.rsin_organization_tax_number and self.is_encrypted(self.rsin_organization_tax_number):
            return self.decrypt_field(self.rsin_organization_tax_number)

        return self.rsin_organization_tax_number

    # ========== Customer Integration Methods ==========

    def _calculate_sync_hash(self):
        """Calculate a hash of the syncable donor fields to detect changes"""
        import hashlib

        # Include fields that should trigger customer sync
        email = self.donor_email or ""
        phone = getattr(self, "phone", "") or ""
        sync_data = f"{self.donor_name}|{email}|{phone}"
        # In-memory change detection only (never persisted); sha256 keeps the digest of donor PII off MD5.
        return hashlib.sha256(sync_data.encode()).hexdigest()

    def sync_with_customer(self):
        """Create or sync with corresponding Customer record"""
        # Debug logging during tests
        if frappe.flags.get("in_test"):
            print(f"🚀 sync_with_customer called for donor {self.name}")
            print(f"   flags.ignore_customer_sync: {self.flags.get('ignore_customer_sync')}")
            print(f"   in_test: {frappe.flags.get('in_test')}")
            print(f"   flags.enable_customer_sync_in_test: {self.flags.get('enable_customer_sync_in_test')}")

        # Skip sync if explicitly disabled (to prevent loops)
        if self.flags.ignore_customer_sync:
            if frappe.flags.get("in_test"):
                print("❌ Sync skipped: ignore_customer_sync flag is set")
            return

        # Check if donor data has changed since last sync to determine if we need to sync again
        current_sync_hash = self._calculate_sync_hash()
        last_sync_hash = getattr(self, "_last_sync_hash", None)

        if (
            hasattr(self, "_sync_already_done")
            and self._sync_already_done
            and current_sync_hash == last_sync_hash
        ):
            if frappe.flags.get("in_test"):
                print("❌ Sync skipped: already completed in this transaction with same data")
            return

        # Clear sync flag if data has changed
        if current_sync_hash != last_sync_hash:
            if frappe.flags.get("in_test"):
                print("🔄 Data changed, clearing sync deduplication flag")
            self._sync_already_done = False
            self._last_sync_hash = current_sync_hash

        # During tests, only sync if explicitly enabled. The opt-in can be set
        # either on the document (self.flags) or globally (frappe.flags) so that
        # an explicit, user-triggered sync (e.g. force_donor_customer_sync, which
        # re-fetches the donor internally) can enable it for the whole request.
        if (
            frappe.flags.get("in_test")
            and not self.flags.get("enable_customer_sync_in_test")
            and not frappe.flags.get("enable_customer_sync_in_test")
        ):
            if frappe.flags.get("in_test"):
                print("❌ Sync skipped: enable_customer_sync_in_test flag not set")
            return

        try:
            # Find existing customer by donor reference or create new one
            customer_name = self.get_or_create_customer()

            # Debug logging during tests
            if frappe.flags.get("in_test"):
                print(f"🔄 sync_with_customer called for donor {self.name}, found customer: {customer_name}")

            if customer_name:
                # Update donor's customer link if it changed
                if customer_name != self.customer:
                    self.customer = customer_name
                    if frappe.flags.get("in_test"):
                        print(f"🔗 Donor customer link updated to: {customer_name}")

                # Always sync data to customer to ensure it's up to date
                if frappe.flags.get("in_test"):
                    print(f"📤 Syncing data from donor {self.name} to customer {customer_name}")
                self.sync_data_to_customer(customer_name)

                # Update sync status
                self.customer_sync_status = "Synced"
                self.last_customer_sync = frappe.utils.now()

                # Mark sync as completed to prevent duplicate syncs in same transaction
                self._sync_already_done = True

                # DON'T save here - just update the in-memory object
                # The calling code will handle the save
                # This avoids timestamp mismatch errors

        except NON_RESUMABLE_DB_ERRORS:
            # This handler's whole job is to WRITE the failure down. After a 1213 the
            # transaction is gone, so that write lands on state the server discarded --
            # the defect secure_document_operation documents at its own catch-all.
            raise
        except Exception as e:
            # Update sync status on error
            self.customer_sync_status = "Error"
            frappe.db.set_value("Donor", self.name, "customer_sync_status", "Error")
            # Explicit title=/message=: log_error is (title, message), and the previous
            # positional call had no "\n" in the first argument, so frappe's swap-heuristic
            # (frappe/utils/error.py) never rescued it -- the diagnostic (e.g. the
            # ConfigurationError raised for a creation_user that does not exist, #711)
            # landed in the 140-char `method` column, truncated, while the traceback
            # column held only the literal label.
            frappe.log_error(
                title="Donor-Customer Sync Error",
                message=f"Error syncing donor {self.name} with customer: {str(e)}",
            )

    def get_or_create_customer(self):
        """Get existing customer or create new one"""
        # First, check if we already have a customer linked
        if self.customer and frappe.db.exists("Customer", self.customer):
            return self.customer

        # Look for customer with donor reference
        existing_customer = frappe.db.get_value("Customer", {"donor": self.name}, "name")

        if existing_customer:
            return existing_customer

        # Look for customer with matching email
        if self.donor_email:
            email_customer = frappe.db.get_value("Customer", {"email_id": self.donor_email}, "name")

            if email_customer:
                # Link existing customer to this donor
                frappe.db.set_value("Customer", email_customer, "donor", self.name)
                return email_customer

        # Create new customer
        return self.create_customer_from_donor()

    def create_customer_from_donor(self):
        """Create new Customer record from Donor data"""
        try:
            # Ensure required customer group exists
            self.ensure_donor_customer_group()

            customer = frappe.new_doc("Customer")
            customer.customer_name = self.donor_name
            customer.customer_type = "Company" if self.donor_type == "Organization" else "Individual"

            # Set territory (default or from settings)
            customer.territory = (
                frappe.db.get_single_value("Selling Settings", "territory") or "All Territories"
            )

            # Get donor customer group from configuration
            donor_group = self._get_donor_customer_group()
            customer.customer_group = donor_group

            # Set flags to prevent validation loops
            customer.flags.ignore_mandatory = True
            customer.flags.from_donor_sync = True

            # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
            from verenigingen.utils.secure_operations import secure_document_operation

            customer_result = secure_document_operation(
                operation="insert",
                doc=customer,
                justification=f"Create customer record for donor {self.name}",
                required_permissions=["Customer:create"],
            )

            if not customer_result.success:
                frappe.logger().error(
                    f"Failed to create customer for donor: {'; '.join(customer_result.errors)}"
                )
                frappe.throw(
                    _("Failed to create customer for donor: {0}").format("; ".join(customer_result.errors))
                )

            # Now set the donor link after both documents exist
            if self.name:  # Only if donor has been saved
                frappe.db.set_value("Customer", customer.name, "donor", self.name)

            # Create Contact record for email/mobile (Customer fields are read-only).
            # Raises once its retries are spent, so there is no None branch to guard.
            self.create_new_customer_contact(customer.name)

            frappe.logger().info(f"Created customer {customer.name} for donor {self.name}")
            return customer.name

        except Exception as e:
            # Enhanced error logging for debugging
            import traceback

            error_details = traceback.format_exc()
            frappe.log_error(
                f"Error creating customer for donor {self.name}:\n"
                f"Error: {str(e)}\n"
                f"Full traceback:\n{error_details}",
                "Donor Customer Creation Error",
            )
            # Also print to console during tests for immediate feedback
            if frappe.flags.get("in_test"):
                print(f"❌ Customer creation failed for donor {self.name}")
                print(f"❌ Error: {str(e)}")
                print(f"❌ Full traceback:\n{error_details}")
            # Returning None made sync_with_customer skip its whole status block, so a
            # failed creation left customer_sync_status untouched (#666). Propagate to
            # sync_with_customer, which records "Error"; it does not block the save.
            # A Contact failure now aborts after the Customer row exists, so Donor.customer
            # is left unset; the next sync re-resolves it via the {"donor": name} lookup.
            raise

    def sync_data_to_customer(self, customer_name):
        """Sync donor data to customer record"""
        if not customer_name:
            return

        try:
            customer_doc = frappe.get_doc("Customer", customer_name)

            # Clean up any broken link fields before modifying/saving
            # This prevents validation errors from orphaned references (Member, Contact, Address)
            from verenigingen.utils.link_sanitizer import sanitize_customer_links

            cleared_fields = sanitize_customer_links(customer_doc)
            if cleared_fields and frappe.flags.get("in_test"):
                print(f"🧹 Cleared broken link fields on Customer: {cleared_fields}")

            # Debug logging during tests
            if frappe.flags.get("in_test"):
                print(f"📋 Comparing values for sync (Donor: {self.name}):")
                print(f"  customer_name: '{customer_doc.customer_name}' vs donor_name: '{self.donor_name}'")
                print(f"  email_id: '{customer_doc.email_id}' vs donor_email: '{self.donor_email}'")
                if hasattr(self, "phone"):
                    print(f"  mobile_no: '{customer_doc.mobile_no}' vs phone: '{self.phone}'")

            # Track if any changes were made
            changes_made = False

            # Sync basic information
            if customer_doc.customer_name != self.donor_name:
                if frappe.flags.get("in_test"):
                    print(f"✏️ Updating customer_name: '{customer_doc.customer_name}' -> '{self.donor_name}'")
                customer_doc.customer_name = self.donor_name
                changes_made = True

            # Handle contact info via Contact record (Customer email/mobile are read-only).
            # Pass the in-memory customer_doc (which may already hold a pending
            # customer_name/customer_type change) so the Contact-triggered Customer
            # save persists those pending changes too. Otherwise the contact sync
            # re-fetches a fresh Customer, saves it without the pending name change,
            # then sets _contact_triggered_customer_save which suppresses the real
            # save below — silently dropping the customer_name update.
            contact_updated = self.sync_donor_to_customer_contact(customer_name, customer_doc=customer_doc)
            if frappe.flags.get("in_test"):
                print(f"📞 Contact sync returned: contact_updated={contact_updated}")

            # Always trigger Customer save if we have contact info to sync
            # This ensures fetch_from fields are refreshed from Contact
            has_contact_info = bool(self.donor_email or (hasattr(self, "phone") and self.phone))
            if contact_updated or has_contact_info:
                changes_made = True
                if frappe.flags.get("in_test"):
                    print(
                        f"📞 Marking Customer for save due to contact info (contact_updated={contact_updated}, has_contact_info={has_contact_info})"
                    )

            # Sync customer type
            expected_type = "Company" if self.donor_type == "Organization" else "Individual"
            if customer_doc.customer_type != expected_type:
                customer_doc.customer_type = expected_type
                changes_made = True

            # Ensure donor reference is set
            if customer_doc.donor != self.name:
                customer_doc.donor = self.name
                changes_made = True

            # Check if Customer was already saved during Contact sync
            customer_already_saved = getattr(frappe.local, "_contact_triggered_customer_save", {}).get(
                customer_name, False
            )

            # Save if changes were made and Customer wasn't already saved during Contact sync
            if changes_made and not customer_already_saved:
                if frappe.flags.get("in_test"):
                    print(f"💾 Saving customer changes (changes_made: {changes_made})")
                customer_doc.flags.ignore_mandatory = True
                customer_doc.flags.from_donor_sync = True

                # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
                from verenigingen.utils.secure_operations import secure_document_operation

                customer_update_result = secure_document_operation(
                    operation="save",
                    doc=customer_doc,
                    justification=f"Update customer record from donor {self.name} sync",
                    required_permissions=["Customer:write"],
                )

                if not customer_update_result.success:
                    frappe.logger().error(
                        f"Failed to update customer from donor sync: {'; '.join(customer_update_result.errors)}"
                    )
                    frappe.throw(
                        _("Failed to update customer from donor sync: {0}").format(
                            "; ".join(customer_update_result.errors)
                        )
                    )

                try:
                    # Debug: Check field values just before save
                    if frappe.flags.get("in_test"):
                        print("🔍 Pre-save field values:")
                        print(f"   customer_name: '{customer_doc.customer_name}'")
                        print(f"   email_id: '{customer_doc.email_id}'")
                        print(f"   mobile_no: '{customer_doc.mobile_no}'")

                        # Check for any validation errors that might prevent save
                        customer_doc.validate()
                        print("✅ Customer validation passed")

                    # This secure operation was moved above, this call should not be reached

                    # Commit during tests to ensure visibility
                    if frappe.flags.get("in_test"):
                        frappe.db.commit()
                        print("✅ Customer saved and committed successfully!")

                        # Verify the save actually worked by reloading
                        customer_doc.reload()
                        print("🔍 Post-save verification:")
                        print(f"   customer_name: '{customer_doc.customer_name}'")
                        print(f"   email_id: '{customer_doc.email_id}'")
                        print(f"   mobile_no: '{customer_doc.mobile_no}'")

                except Exception as e:
                    if frappe.flags.get("in_test"):
                        print(f"❌ Customer save failed: {str(e)}")
                    # Re-raise to preserve original behavior
                    raise

                frappe.logger().info(f"Synced donor {self.name} data to customer {customer_name}")
            elif customer_already_saved:
                if frappe.flags.get("in_test"):
                    print("⏭️ Customer already saved during Contact sync, skipping duplicate save")
            else:
                if frappe.flags.get("in_test"):
                    print("⏭️ No changes made, skipping customer save")

        except Exception as e:
            # Explicit title=/message=: see the note at sync_with_customer's handler.
            frappe.log_error(
                title="Donor-Customer Data Sync Error",
                message=f"Error syncing data from donor {self.name} to customer {customer_name}: {str(e)}",
            )
            # Swallowing here let sync_with_customer fall through to
            # customer_sync_status = "Synced" for a sync that failed (#666). Re-raise so
            # its handler records "Error" instead -- that handler is the only caller, so
            # the donor save is still never blocked by a Customer failure.
            #
            # Everything, not just frappe.ValidationError. Every failure reachable TODAY
            # arrives as one anyway (secure_document_operation converts even a
            # PermissionError to success=False and the caller re-throws it), so this is a
            # latent shape rather than a live bug -- but the raw customer.save() in
            # refresh_customer_from_contact and the four bare frappe.db.set_value calls on
            # this path are not funnelled through it, and frappe.PermissionError and
            # frappe.DuplicateEntryError are not ValidationError subclasses (measured).
            raise

    def sync_donor_to_customer_contact(self, customer_name, customer_doc=None):
        """
        Create or update Contact record for Customer with donor contact info.
        Returns True if contact was updated, False if nothing needed changing, and
        raises if the contact could not be synced (see sync_with_customer, #666).

        Args:
            customer_name: Customer name
            customer_doc: Optional in-memory Customer document with pending changes
                (e.g. an updated customer_name) so the Contact-triggered Customer
                save persists those changes instead of overwriting them from a
                fresh DB copy.
        """
        try:
            # Find existing primary contact for this customer
            contact = self.get_or_create_customer_contact(customer_name)
            if not contact:
                return False

            changes_made = False

            # Update contact with donor information using child tables
            if self.donor_email and contact.email_id != self.donor_email:
                if frappe.flags.get("in_test"):
                    print(f"📧 Updating Contact email: '{contact.email_id}' -> '{self.donor_email}'")

                # Clear existing emails and add new primary email
                contact.email_ids = []
                contact.append("email_ids", {"email_id": self.donor_email, "is_primary": 1})
                changes_made = True

            if hasattr(self, "phone") and self.phone and contact.mobile_no != self.phone:
                if frappe.flags.get("in_test"):
                    print(f"📱 Updating Contact mobile: '{contact.mobile_no}' -> '{self.phone}'")

                # Clear existing phone numbers and add new primary mobile
                contact.phone_nos = []
                contact.append("phone_nos", {"phone": self.phone, "is_primary_mobile_no": 1})
                changes_made = True

            # Update contact name based on donor name
            expected_first_name, expected_last_name = self.parse_donor_name_for_contact()
            if contact.first_name != expected_first_name or contact.last_name != expected_last_name:
                if frappe.flags.get("in_test"):
                    print(
                        f"👤 Updating Contact name: '{contact.first_name} {contact.last_name}' -> '{expected_first_name} {expected_last_name}'"
                    )
                contact.first_name = expected_first_name
                contact.last_name = expected_last_name
                changes_made = True

            # Save contact if changes were made
            if changes_made:
                # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
                from verenigingen.utils.secure_operations import secure_document_operation

                contact_update_result = secure_document_operation(
                    operation="save",
                    doc=contact,
                    justification=f"Update contact record from donor {self.name} sync",
                    required_permissions=["Contact:write"],
                )

                if not contact_update_result.success:
                    frappe.logger().error(
                        f"Failed to update contact from donor sync: {'; '.join(contact_update_result.errors)}"
                    )
                    frappe.throw(
                        _("Failed to update contact from donor sync: {0}").format(
                            "; ".join(contact_update_result.errors)
                        )
                    )

                # Debug: Check contact data right after save
                if frappe.flags.get("in_test"):
                    # Force commit to ensure data is saved
                    frappe.db.commit()
                    # Check what was actually saved
                    saved_contact_data = frappe.db.get_value(
                        "Contact", contact.name, ["email_id", "mobile_no"], as_dict=True
                    )
                    print(f"📋 Contact {contact.name} after save: {saved_contact_data}")

                # Trigger Customer field refresh from Contact
                # This saves the Customer, so mark it to prevent double-save later.
                # Pass the in-memory customer_doc so any pending changes on it
                # (e.g. customer_name) are persisted by this single save.
                self.refresh_customer_from_contact(customer_name, contact.name, customer_doc=customer_doc)

                # Set flag to prevent double Customer save in main sync logic
                if hasattr(frappe.local, "_contact_triggered_customer_save"):
                    frappe.local._contact_triggered_customer_save[customer_name] = True
                else:
                    frappe.local._contact_triggered_customer_save = {customer_name: True}

                if frappe.flags.get("in_test"):
                    print(f"✅ Contact {contact.name} updated successfully")

            return changes_made

        except Exception as e:
            # Explicit title=/message=: see the note at sync_with_customer's handler.
            frappe.log_error(
                title="Donor-Customer Contact Sync Error",
                message=f"Error syncing donor {self.name} contact info to customer {customer_name}: {str(e)}",
            )
            # `return False` reads as "the contact needed no update"; the caller then
            # saved the Customer and reported "Synced" for a donor whose email never
            # reached the Contact (#666).
            raise

    def get_or_create_customer_contact(self, customer_name):
        """Get existing or create new primary contact for customer"""
        try:
            # First, check if customer already has a primary contact
            customer = frappe.get_doc("Customer", customer_name)
            if customer.customer_primary_contact:
                return frappe.get_doc("Contact", customer.customer_primary_contact)

            # Look for existing contact linked to this customer
            contacts = frappe.get_all(
                "Dynamic Link",
                filters={"link_doctype": "Customer", "link_name": customer_name, "parenttype": "Contact"},
                fields=["parent"],
            )

            if contacts:
                # Use the first existing contact
                contact = frappe.get_doc("Contact", contacts[0].parent)
                # Set as primary contact on customer if not already set
                if not customer.customer_primary_contact:
                    frappe.db.set_value("Customer", customer_name, "customer_primary_contact", contact.name)
                return contact

            # Create new contact
            return self.create_new_customer_contact(customer_name)

        except Exception as e:
            # Explicit title=/message=: see the note at sync_with_customer's handler.
            frappe.log_error(
                title="Customer Contact Creation Error",
                message=f"Error getting/creating contact for customer {customer_name}: {str(e)}",
            )
            # Not one of the four sites #666 lists -- no literal frappe.throw in this try
            # body, so the AST predicate misses it -- but it swallows the one
            # create_new_customer_contact now re-raises, which would nullify that fix on
            # the re-sync path and keep reporting "Synced" (#666).
            raise

    def create_new_customer_contact(self, customer_name, max_retries=3):
        """Create a new Contact record for the customer with retry logic"""
        import time

        for attempt in range(max_retries):
            try:
                first_name, last_name = self.parse_donor_name_for_contact()

                contact = frappe.new_doc("Contact")
                contact.first_name = first_name
                contact.last_name = last_name

                # Add email to email_ids child table (don't set read-only email_id field)
                if self.donor_email:
                    contact.append("email_ids", {"email_id": self.donor_email, "is_primary": 1})

                # Add phone to phone_nos child table (don't set read-only mobile_no field)
                if hasattr(self, "phone") and self.phone:
                    contact.append("phone_nos", {"phone": self.phone, "is_primary_mobile_no": 1})

                # Link to customer
                contact.append("links", {"link_doctype": "Customer", "link_name": customer_name})

                # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
                from verenigingen.utils.secure_operations import secure_document_operation

                contact_result = secure_document_operation(
                    operation="insert",
                    doc=contact,
                    justification=f"Create contact record for donor {self.name}",
                    required_permissions=["Contact:create"],
                )

                if not contact_result.success:
                    frappe.logger().error(
                        f"Failed to create contact for donor: {'; '.join(contact_result.errors)}"
                    )
                    frappe.throw(
                        _("Failed to create contact for donor: {0}").format("; ".join(contact_result.errors))
                    )

                # Set as primary contact on customer
                frappe.db.set_value("Customer", customer_name, "customer_primary_contact", contact.name)

                if frappe.flags.get("in_test"):
                    print(f"✨ Created new Contact {contact.name} for customer {customer_name}")

                return contact

            except Exception as e:
                reraise_if_job_timeout(e)  # #2112
                attempt_num = attempt + 1
                is_last_attempt = attempt_num == max_retries

                if frappe.flags.get("in_test"):
                    print(f"❌ Contact creation attempt {attempt_num}/{max_retries} failed: {str(e)}")

                if is_last_attempt:
                    # Final failure - log comprehensive error.
                    # Explicit title=/message=: see the note at sync_with_customer's handler.
                    frappe.log_error(
                        title="Donor Customer Contact Creation Error",
                        message=(
                            f"Error creating contact for customer {customer_name} and donor {self.name} "
                            f"after {max_retries} attempts: {str(e)}"
                        ),
                    )
                    if frappe.flags.get("in_test"):
                        print(
                            f"❌ All {max_retries} Contact creation attempts failed for customer {customer_name}"
                        )
                    # Raise only once the retries are spent, so the backoff below still
                    # runs. `return None` reported the sync as "Synced" for a Customer
                    # that never got the donor's email or phone (#666).
                    raise
                else:
                    # Wait before retry with exponential backoff (0.5s, 1s, 2s)
                    wait_time = 0.5 * (2**attempt)
                    if frappe.flags.get("in_test"):
                        print(f"⏳ Retrying Contact creation in {wait_time}s...")
                    time.sleep(wait_time)

        return None

    def parse_donor_name_for_contact(self):
        """Parse donor name into first/last name for Contact record"""
        if not self.donor_name:
            return "", ""

        # Simple parsing - split on last space
        name_parts = self.donor_name.strip().split()
        if len(name_parts) == 1:
            return name_parts[0], ""
        else:
            return " ".join(name_parts[:-1]), name_parts[-1]

    def refresh_customer_from_contact(self, customer_name, contact_name, customer_doc=None):
        """
        Set Customer's primary contact reference - ERPNext handles fetch_from automatically.

        Args:
            customer_name: Customer name
            contact_name: Contact name
            customer_doc: Optional Customer document with pending changes
        """
        try:
            # Use provided customer_doc if available, otherwise fetch fresh
            customer = customer_doc if customer_doc else frappe.get_doc("Customer", customer_name)

            # Set the primary contact reference - ERPNext will handle fetch_from automatically.
            primary_contact_changed = customer.customer_primary_contact != contact_name
            if primary_contact_changed:
                customer.customer_primary_contact = contact_name

            # Save when the primary contact changed OR an in-memory customer_doc was
            # passed in. When customer_doc is provided, the caller hands us the
            # authoritative document (which may carry pending changes such as an
            # updated customer_name) AND sets _contact_triggered_customer_save to
            # suppress its own later save — so we MUST persist it here, or those
            # pending changes are silently dropped.
            if primary_contact_changed or customer_doc is not None:
                customer.flags.from_donor_sync = True
                customer.save()

                if frappe.flags.get("in_test"):
                    print(f"🔄 Set Customer {customer_name} primary contact to {contact_name}")
                    print("   ERPNext will handle fetch_from fields automatically")

        except Exception as e:
            # Explicit title=/message=: see the note at sync_with_customer's handler.
            frappe.log_error(
                title="Customer Contact Link Error",
                message=f"Error setting customer {customer_name} primary contact to {contact_name}: {str(e)}",
            )
            # This method saves the Customer on the caller's behalf, and the caller then
            # sets _contact_triggered_customer_save to suppress its own save. Swallowing
            # here therefore also cancelled the only retry, leaving an unsaved Customer
            # recorded as "Synced" (#666).
            raise

    def _get_donor_customer_group(self):
        """Get donor customer group from configuration with auto-repair"""
        # Check Verenigingen Settings for donor customer group configuration.
        # Accept only when the configured group exists AND is a leaf - same
        # is_group guard the shared resolver applies to the Selling Settings
        # default. A group-node value here would fail Customer.insert with
        # the strict-validation rejection.
        try:
            settings = frappe.get_single("Verenigingen Settings")
            if hasattr(settings, "donor_customer_group") and settings.donor_customer_group:
                is_group = frappe.db.get_value("Customer Group", settings.donor_customer_group, "is_group")
                if is_group == 0:
                    return settings.donor_customer_group
                if frappe.flags.get("in_test"):
                    print(
                        f"⚠️ Configured donor customer group '{settings.donor_customer_group}' "
                        f"is missing or a group node (is_group={is_group}); falling back."
                    )
                frappe.log_error(
                    message=(
                        f"Configured donor customer group "
                        f"'{settings.donor_customer_group}' is missing or a group "
                        f"node (is_group={is_group}); falling back to auto-creation."
                    ),
                    title="Donor Customer Group Configuration Error",
                )
        except Exception:
            pass

        # Check if "Donors" group exists (legacy default)
        if frappe.db.exists("Customer Group", "Donors"):
            return "Donors"

        # Auto-create "Donors" customer group proactively
        if frappe.flags.get("in_test"):
            print("🔧 Auto-creating 'Donors' customer group")
        try:
            self._create_donor_customer_group()
            return "Donors"
        except Exception as e:
            if frappe.flags.get("in_test"):
                print(f"❌ Failed to auto-create 'Donors' customer group: {str(e)}")
            # Explicit title=/message=: see the note at sync_with_customer's handler.
            frappe.log_error(
                title="Customer Group Auto-Creation Error",
                message=f"Failed to auto-create 'Donors' customer group: {str(e)}",
            )

        # Shared resolver: returns Selling Settings default if it's a leaf,
        # else "Individual" or any leaf, else throws. Previously this path
        # would happily return "All Customer Groups" (a group node) which
        # ERPNext's validate_customer_group rejects.
        if frappe.flags.get("in_test"):
            print("📋 Delegating to shared customer_group_resolver")
        return resolve_non_group_customer_group()

    def ensure_donor_customer_group(self):
        """Ensure 'Donors' customer group exists - legacy method, calls _create_donor_customer_group"""
        self._create_donor_customer_group()

    def _create_donor_customer_group(self):
        """Create 'Donors' customer group if it doesn't exist"""
        if not frappe.db.exists("Customer Group", "Donors"):
            try:
                donor_group = frappe.new_doc("Customer Group")
                donor_group.customer_group_name = "Donors"
                donor_group.parent_customer_group = "All Customer Groups"
                donor_group.is_group = 0
                # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
                from verenigingen.utils.secure_operations import secure_document_operation

                donor_group_result = secure_document_operation(
                    operation="insert",
                    doc=donor_group,
                    justification="Create Donors customer group for donor categorization",
                    required_permissions=["Customer Group:create"],
                )

                if not donor_group_result.success:
                    frappe.logger().error(
                        f"Failed to create Donors customer group: {'; '.join(donor_group_result.errors)}"
                    )
                    frappe.throw(
                        _("Failed to create Donors customer group: {0}").format(
                            "; ".join(donor_group_result.errors)
                        )
                    )

                if frappe.flags.get("in_test"):
                    print("✅ Successfully created 'Donors' customer group")

                frappe.logger().info("Auto-created 'Donors' customer group for donor-customer integration")

            except Exception as e:
                if frappe.flags.get("in_test"):
                    print(f"❌ Error creating 'Donors' customer group: {str(e)}")
                raise

    def get_customer_info(self):
        """Get related customer information for display"""
        if not self.customer:
            return {}

        try:
            customer_data = frappe.db.get_value(
                "Customer",
                self.customer,
                [
                    "name",
                    "customer_name",
                    "customer_type",
                    "territory",
                    "customer_group",
                    "email_id",
                    "mobile_no",
                ],
                as_dict=True,
            )

            if customer_data:
                # Get customer's total outstanding
                outstanding = frappe.db.sql(
                    """
                    SELECT COALESCE(SUM(outstanding_amount), 0) as outstanding
                    FROM `tabSales Invoice`
                    WHERE customer = %s AND docstatus = 1
                """,
                    (self.customer,),
                )[0][0]

                customer_data["outstanding_amount"] = outstanding

            return customer_data or {}

        except Exception as e:
            frappe.log_error(f"Error getting customer info for donor {self.name}: {str(e)}")
            return {}

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.FINANCIAL)
    def refresh_customer_sync(self):
        """Manual refresh of customer synchronization"""
        self.flags.ignore_customer_sync = False
        # Ensure sync works even in test environment
        if frappe.flags.get("in_test"):
            self.flags.enable_customer_sync_in_test = True
        self.sync_with_customer()
        # Save the donor to persist any customer link updates
        self.save()
        # Reload document to get updated values from database
        self.reload()
        return {"message": "Customer synchronization refreshed successfully"}
