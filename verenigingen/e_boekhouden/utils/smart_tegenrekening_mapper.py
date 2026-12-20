"""
Smart Tegenrekening Mapper - DEPRECATED

⚠️ WARNING: This module is deprecated and not used in production invoice processing.

Production code uses `eboekhouden_improved_item_naming.get_or_create_item_improved()` instead,
which provides comprehensive business logic for:
- Bank cost detection and special handling
- Event ticket items
- COGS vs Expense classification
- Intelligent item naming

This module was designed for pre-seeding EB-{account_code} items, but that pattern
is not actively used in production. The deployment guide claims integration that doesn't exist.

For new integrations, use:
    from verenigingen.e_boekhouden.utils.eboekhouden_improved_item_naming import get_or_create_item_improved

History: Created alongside improved_item_naming in commit e0fc5752 but never integrated
into production invoice processing pipeline (invoice_helpers.py).
"""

import frappe

from verenigingen.utils.security.api_security_framework import OperationType, development_only_api


class SmartTegenrekeningMapper:
    """
    Smart mapping system for E-Boekhouden tegenrekening codes to ERPNext items

    ⚠️ DEPRECATED: This class is not used in production invoice processing.

    Production code uses `eboekhouden_improved_item_naming.get_or_create_item_improved()` instead,
    which provides more comprehensive business logic for bank costs, events, COGS detection, etc.

    This class was designed for pre-seeding EB-{account_code} items before migration,
    but that pattern is not actively used in the invoice processing pipeline.

    Consider using `get_or_create_item_improved()` from eboekhouden_improved_item_naming.py
    for any new integrations.
    """

    def __init__(self, company=None):
        # Emit deprecation warning
        frappe.logger().warning(
            "SmartTegenrekeningMapper is deprecated. "
            "Use eboekhouden_improved_item_naming.get_or_create_item_improved() instead."
        )

        if not company:
            from verenigingen.e_boekhouden.utils.eboekhouden_migration_config import (
                get_eboekhouden_default_company,
            )

            company = get_eboekhouden_default_company()
        self.company = company
        self._ledger_mapping_cache = None
        self._account_cache = {}
        self._logged_missing_ledgers = set()  # Track logged missing ledgers to avoid spam

    def get_item_for_tegenrekening(self, account_code, description="", transaction_type="purchase", amount=0):
        """
        Get appropriate ERPNext item for an E-Boekhouden tegenrekening code

        Args:
            account_code: E-Boekhouden account code (e.g., "80001", "42200")
            description: Transaction description (for fallback mapping)
            transaction_type: "purchase" or "sales"
            amount: Transaction amount (for validation)

        Returns:
            dict: {
                'item_code': ERPNext item code,
                'item_name': Item name,
                'account': ERPNext account for this transaction,
                'item_group': Item group
            }
        """

        if not account_code:
            error_msg = (
                "No account code provided for transaction. Cannot proceed without proper account mapping."
            )
            frappe.throw(error_msg, title="Account Code Missing")

        # Strategy 1: Use pre-created smart items
        smart_item = self._get_smart_item(account_code)
        if smart_item:
            return smart_item

        # Strategy 2: Dynamic item creation based on account
        dynamic_item = self._create_dynamic_item(account_code, description, transaction_type)
        if dynamic_item:
            return dynamic_item

        # No mapping found - raise error instead of using generic fallback
        error_msg = f"No mapping found for E-Boekhouden account {account_code}. Please configure the account and item mapping before importing transactions."
        frappe.throw(error_msg, title="Account Mapping Missing")

    def _get_smart_item(self, account_code):
        """Get pre-created smart item for account code"""
        item_code = f"EB-{account_code}"

        item_data = frappe.db.get_value("Item", item_code, ["name", "item_name", "item_group"], as_dict=True)

        if item_data:
            # Get account from E-Boekhouden mapping
            account = self._get_account_by_code(account_code)

            # Use descriptive name from account instead of internal item code
            descriptive_name = self._get_descriptive_name_from_account(account_code, account)

            return {
                "item_code": item_data.name,
                "item_name": descriptive_name or item_data.item_name,
                "account": account,
                "item_group": item_data.item_group,
                "source": "smart_mapping",
            }

        return None

    def _create_dynamic_item(self, account_code, description, transaction_type):
        """Create item dynamically if account exists but item doesn't"""

        # Check if we have an ERPNext account for this code
        erpnext_account = self._get_account_by_code(account_code)
        if not erpnext_account:
            return None

        # Get account details
        account_details = frappe.db.get_value(
            "Account", erpnext_account, ["account_name", "account_type", "root_type"], as_dict=True
        )

        if not account_details:
            return None

        # Generate item name and properties
        item_code = f"EB-{account_code}"
        # Use descriptive name from account instead of technical item name
        item_name = self._get_descriptive_name_from_account(
            account_code, erpnext_account
        ) or self._generate_item_name(account_details.account_name, account_code)

        # Determine item properties
        # Always enable both sales and purchase for flexibility
        is_sales_item = 1
        is_purchase_item = 1
        item_group = "E-Boekhouden Import"

        # Check account name for specific patterns to determine proper categorization
        account_name_lower = account_details.account_name.lower()

        if account_details.account_type == "Income Account":
            item_group = "Revenue Items"
        elif account_details.account_type == "Cost of Goods Sold":
            item_group = "Cost of Goods Sold Items"
        elif account_details.account_type == "Expense Account":
            item_group = "Expense Items"
        # Special handling for material/inkoop accounts that should be COGS
        elif any(
            keyword in account_name_lower for keyword in ["inkoop", "materiaal", "grondstoffen", "kostprijs"]
        ):
            item_group = "Cost of Goods Sold Items"
        elif transaction_type == "sales":
            item_group = "Revenue Items"
        else:
            item_group = "Expense Items"

        try:
            # Create the item
            item = frappe.new_doc("Item")
            item.item_code = item_code
            item.item_name = item_name
            item.item_group = item_group
            item.stock_uom = "Nos"
            item.is_stock_item = 0
            item.is_sales_item = is_sales_item
            item.is_purchase_item = is_purchase_item

            # Add Item Default to link to the expense/income account
            item.append(
                "item_defaults",
                {
                    "company": self.company,
                    "expense_account": erpnext_account if is_purchase_item else None,
                    "income_account": erpnext_account if is_sales_item else None,
                },
            )

            # Use secure operation framework instead of bypassing permissions
            from verenigingen.utils.secure_operations import secure_document_operation

            result = secure_document_operation(
                operation="insert",
                doc=item,
                justification=f"Dynamic item creation for E-Boekhouden account {account_code} during migration",
                required_permissions=["Item:create"],
            )

            if not result.success:
                # Build detailed error message from result
                error_details = "\n".join(result.errors) if result.errors else "Unknown error"
                error_msg = (
                    f"Failed to create item {item_code} for E-Boekhouden account {account_code}.\n"
                    f"Error: {error_details}\n\n"
                    f"This item is required for transaction processing. Please ensure:\n"
                    f"1. The current user has 'Create' permission for Item DocType, OR\n"
                    f"2. A system user is configured in Verenigingen Settings with Item creation rights"
                )
                frappe.throw(error_msg, title="Item Creation Failed")

            return {
                "item_code": item_code,
                "item_name": item_name,
                "account": erpnext_account,
                "item_group": item_group,
                "source": "dynamic_creation",
            }

        except Exception as e:
            frappe.log_error(f"Failed to create dynamic item for account {account_code}: {str(e)}")
            return None

    def _get_account_by_code(self, account_code):
        """Get ERPNext account by E-Boekhouden code"""
        if account_code in self._account_cache:
            return self._account_cache[account_code]

        # First check if this is a ledger ID (all digits) vs account code
        if str(account_code).isdigit() and len(str(account_code)) > 5:
            # This looks like a ledger ID, not an account code
            # Try to get the actual account code from ledger mapping
            from verenigingen.e_boekhouden.utils.eboekhouden_ledger_mapping import (
                get_account_code_from_ledger_id,
            )

            mapped_code = get_account_code_from_ledger_id(account_code)
            if mapped_code:
                account_code = mapped_code
            else:
                # Log once and return None
                if account_code not in self._logged_missing_ledgers:
                    frappe.log_error(
                        title="Tegenrekening Mapping",
                        message=f"Ledger ID {account_code} not found in mapping",  # noqa: E713
                    )
                    self._logged_missing_ledgers.add(account_code)
                self._account_cache[account_code] = None
                return None

        # Try by eboekhouden_grootboek_nummer field
        account = frappe.db.get_value(
            "Account", {"company": self.company, "eboekhouden_grootboek_nummer": account_code}, "name"
        )

        if not account:
            # Try by account_number field
            account = frappe.db.get_value(
                "Account", {"company": self.company, "account_number": account_code}, "name"
            )

        if not account:
            # Try by name pattern (e.g., "1101 - Account Name - NVV")
            company_abbr = frappe.db.get_value("Company", self.company, "abbr")
            if company_abbr:
                name_pattern = f"{account_code} - % - {company_abbr}"
                account = frappe.db.get_value(
                    "Account",
                    {"company": self.company, "name": ("like", name_pattern)},
                    "name",
                )

        if not account:
            # Log missing account code for debugging
            frappe.log_error(
                title="Tegenrekening Mapping",
                message=f"Account code {account_code} not found in company {self.company}",
            )

        self._account_cache[account_code] = account
        return account

    def _generate_item_name(self, account_name, account_code):
        """Generate meaningful item name from account name"""
        # Clean up account name (strip the company suffix and account-code prefix
        # that eBoekhouden bakes into account names, e.g. "4500 - Foo - NVV").
        item_name = account_name
        item_name = item_name.replace(f" - {self.company}", "")
        item_name = item_name.replace(f"{account_code} - ", "")

        # Limit length
        if len(item_name) > 60:
            item_name = item_name[:57] + "..."

        return item_name

    def _get_descriptive_name_from_account(self, account_code, erpnext_account):
        """Get descriptive name from ERPNext account name"""
        if not erpnext_account:
            return None

        # Extract the descriptive part from account name
        # Format: "42308 - Bijeenkomsten: deelnemersbijdragen - NVV"
        # We want: "Bijeenkomsten: deelnemersbijdragen"
        parts = erpnext_account.split(" - ")
        if len(parts) >= 2:
            # Remove the account code prefix and company suffix
            descriptive_part = " - ".join(parts[1:-1]) if len(parts) > 2 else parts[1]
            return descriptive_part.strip()

        return None

    def _get_fallback_item(self, transaction_type, description):
        """Get fallback generic item"""
        if transaction_type == "sales":
            item_code = "EB-GENERIC-INCOME"
            item_name = "Generic Income Item"
            item_group = "Revenue Items"
            account_type = "Income Account"
            # Use specific income account from existing CoA
            fallback_account = "80005 - Donaties - direct op bankrekening - NVV"  # Generic income
        else:
            item_code = "EB-GENERIC-EXPENSE"
            item_name = "Generic Expense Item"
            item_group = "Expense Items"
            account_type = "Expense Account"
            # Use algemene kosten (general expenses) from existing CoA
            fallback_account = None  # No fallback - proper mapping required

        # Ensure fallback item exists
        if not frappe.db.exists("Item", item_code):
            self._create_fallback_item(item_code, item_name, item_group, transaction_type, fallback_account)

        # Get appropriate account - must find proper mapping, no fallback allowed
        account = frappe.db.get_value(
            "Account", {"company": self.company, "account_type": account_type, "is_group": 0}, "name"
        )

        if not account:
            raise ValueError(
                f"No {account_type} account found for company {self.company}. Proper account mapping is required - cannot use fallback accounts."
            )

        return {
            "item_code": item_code,
            "item_name": item_name,
            "account": account,
            "item_group": item_group,
            "source": "fallback",
        }

    def _create_fallback_item(self, item_code, item_name, item_group, transaction_type, account=None):
        """Create fallback generic item"""
        try:
            item = frappe.new_doc("Item")
            item.item_code = item_code
            item.item_name = item_name
            item.item_group = item_group
            item.stock_uom = "Nos"
            item.is_stock_item = 0
            # Always enable both for flexibility
            item.is_sales_item = 1
            item.is_purchase_item = 1

            # Add Item Default if account provided
            if account:
                item.append(
                    "item_defaults",
                    {
                        "company": self.company,
                        "expense_account": account if transaction_type == "purchase" else None,
                        "income_account": account if transaction_type == "sales" else None,
                    },
                )

            # Use secure operation framework instead of bypassing permissions
            from verenigingen.utils.secure_operations import (
                is_duplicate_key_error,
                secure_document_operation,
            )

            result = secure_document_operation(
                operation="insert",
                doc=item,
                justification=f"Fallback item creation for {transaction_type} transactions",
                required_permissions=["Item:create"],
            )

            if not result.success:
                # Build detailed error message from result
                error_details = "\n".join(result.errors) if result.errors else "Unknown error"

                # secure_document_operation() swallows the DuplicateEntryError a
                # concurrent caller's pre-existing-item race raises here and
                # reports success=False instead of re-raising -- an
                # `except frappe.DuplicateEntryError` written for exactly this
                # race used to sit here and could never be reached (#1336).
                # Item already existing is expected and safe to ignore, same
                # as that dead except clause intended.
                if is_duplicate_key_error(error_details):
                    return

                frappe.log_error(
                    title="Fallback Item Creation Failed",
                    message=(
                        f"Failed to create fallback item {item_code} for {transaction_type} transactions.\n"
                        f"Error: {error_details}\n\n"
                        f"This may indicate a permission issue. Check Verenigingen Settings for system user configuration."
                    ),
                )
                # Don't throw here - fallback items are optional
                return
        except Exception as e:
            frappe.log_error(
                title="Unexpected Error in Fallback Item Creation",
                message=f"Error creating fallback item {item_code}: {str(e)}\n{frappe.get_traceback()}",
            )


# Helper functions for migration scripts
def get_item_for_purchase_transaction(tegenrekening_code, description="", amount=0, company=None):
    """
    Helper for purchase transactions (invoices, payments)

    ⚠️ DEPRECATED: Use eboekhouden_improved_item_naming.get_or_create_item_improved() instead.
    """
    frappe.logger().warning(
        "get_item_for_purchase_transaction() is deprecated. "
        "Use get_or_create_item_improved() from eboekhouden_improved_item_naming.py"
    )
    mapper = SmartTegenrekeningMapper(company=company)
    return mapper.get_item_for_tegenrekening(tegenrekening_code, description, "purchase", amount)


def get_item_for_sales_transaction(tegenrekening_code, description="", amount=0, company=None):
    """
    Helper for sales transactions (invoices, receipts)

    ⚠️ DEPRECATED: Use eboekhouden_improved_item_naming.get_or_create_item_improved() instead.
    """
    frappe.logger().warning(
        "get_item_for_sales_transaction() is deprecated. "
        "Use get_or_create_item_improved() from eboekhouden_improved_item_naming.py"
    )
    mapper = SmartTegenrekeningMapper(company=company)
    return mapper.get_item_for_tegenrekening(tegenrekening_code, description, "sales", amount)


def create_invoice_line_for_tegenrekening(
    tegenrekening_code, amount, description="", transaction_type="purchase", company=None
):
    """
    Create complete invoice line dict for a tegenrekening

    ⚠️ DEPRECATED: Use eboekhouden_improved_item_naming.get_or_create_item_improved() instead.
    """
    frappe.logger().warning(
        "create_invoice_line_for_tegenrekening() is deprecated. "
        "Use get_or_create_item_improved() from eboekhouden_improved_item_naming.py"
    )
    mapper = SmartTegenrekeningMapper(company=company)
    item_mapping = mapper.get_item_for_tegenrekening(
        tegenrekening_code, description, transaction_type, amount
    )

    # Check if mapping was successful
    if not item_mapping or not isinstance(item_mapping, dict):
        error_msg = f"Smart mapping failed for tegenrekening {tegenrekening_code}. Please configure the account and item mapping before importing transactions."
        frappe.throw(error_msg, title="Tegenrekening Mapping Failed")

    # Get cost center
    cost_center = frappe.db.get_value("Cost Center", {"company": mapper.company, "is_group": 0}, "name")

    line_dict = {
        "item_code": item_mapping.get("item_code"),
        "item_name": item_mapping.get("item_name"),
        "description": description or item_mapping.get("item_name", "Unknown item"),
        "qty": 1,
        "rate": abs(float(amount)),
        "amount": abs(float(amount)),
        "cost_center": cost_center,
    }

    # Add account field based on transaction type
    account = item_mapping.get("account")

    # If no account from mapping, try to get from item defaults
    if not account and item_mapping.get("item_code"):
        item_code = item_mapping.get("item_code")
        if frappe.db.exists("Item", item_code):
            if transaction_type == "sales":
                account = frappe.db.get_value(
                    "Item Default", {"parent": item_code, "company": mapper.company}, "income_account"
                )
            else:
                account = frappe.db.get_value(
                    "Item Default", {"parent": item_code, "company": mapper.company}, "expense_account"
                )

    # Only add account field if we have an account
    if account:
        if transaction_type == "sales":
            line_dict["income_account"] = account
        else:
            line_dict["expense_account"] = account

    return line_dict


@frappe.whitelist()
@development_only_api(operation_type=OperationType.UTILITY)
def test_tegenrekening_mapping():
    """Test the smart tegenrekening mapping system"""
    try:
        response = []
        response.append("=== TESTING SMART TEGENREKENING MAPPING ===")

        mapper = SmartTegenrekeningMapper()

        # Test cases from real E-Boekhouden accounts
        test_cases = [
            ("80001", "Membership contribution", "sales", 50.0),
            ("42200", "Campaign advertising", "purchase", 250.0),
            ("83250", "Event ticket sales", "sales", 25.0),
            ("44007", "Insurance payment", "purchase", 150.0),
            ("Verrekeningen", "Unknown account", "purchase", 100.0),  # Should create dynamic or fallback
        ]

        for account_code, description, transaction_type, amount in test_cases:
            mapping = mapper.get_item_for_tegenrekening(account_code, description, transaction_type, amount)

            response.append(f"\nAccount: {account_code} ({transaction_type})")
            response.append(f"  Description: {description}")
            response.append(f"  → Item: {mapping['item_code']}")
            response.append(f"  → Name: {mapping['item_name']}")
            response.append(f"  → Account: {mapping['account']}")
            response.append(f"  → Source: {mapping['source']}")

            # Test invoice line creation
            invoice_line = create_invoice_line_for_tegenrekening(
                account_code, amount, description, transaction_type
            )
            response.append(f"  → Invoice line: {invoice_line['item_code']} - €{invoice_line['rate']}")

        return "\n".join(response)

    except Exception as e:
        return f"Error: {e}\n{frappe.get_traceback()}"
