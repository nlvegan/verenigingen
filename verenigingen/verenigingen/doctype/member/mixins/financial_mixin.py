import frappe
from frappe import _
from frappe.utils import flt

from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


class FinancialMixin:
    """Mixin for financial-related functionality"""

    def refresh_financial_data(self):
        """Refresh all financial data for this member"""
        try:
            results = {
                "payment_history": False,
                "dues_schedule_history": False,
                "sepa_mandates": False,
                "errors": [],
            }

            # Refresh payment history
            try:
                self.load_payment_history()
                results["payment_history"] = True
            except NON_RESUMABLE_DB_ERRORS:
                # 1213 rolled the whole transaction back, 1205 left it half-applied: a failure
                # result would let the caller carry on against that (#2969, rule from #2700).
                raise
            except Exception as e:
                results["errors"].append(f"Payment history: {str(e)}")

            # Refresh dues schedule history
            try:
                # Member.refresh_dues_schedule_history never existed on the controller;
                # the live rebuild is the history service (#3606).
                from verenigingen.services.member.history.member_history_update_service import (
                    get_member_history_update_service,
                )

                history_result = get_member_history_update_service().refresh_fee_change_history(self.name)
                if not history_result.success:
                    raise RuntimeError(history_result.error_message or "; ".join(history_result.errors or []))
                if history_result.data.get("reload_doc"):
                    self.reload()
                results["dues_schedule_history"] = True
            except NON_RESUMABLE_DB_ERRORS:
                # 1213 rolled the whole transaction back, 1205 left it half-applied: a failure
                # result would let the caller carry on against that (#2969, rule from #2700).
                raise
            except Exception as e:
                results["errors"].append(f"Dues schedule history: {str(e)}")

            # Refresh SEPA mandates
            try:
                sepa_result = self.refresh_sepa_mandates_table()
                results["sepa_mandates"] = sepa_result.get("success", False)
            except NON_RESUMABLE_DB_ERRORS:
                # 1213 rolled the whole transaction back, 1205 left it half-applied: a failure
                # result would let the caller carry on against that (#2969, rule from #2700).
                raise
            except Exception as e:
                results["errors"].append(f"SEPA mandates: {str(e)}")

            return {
                "success": len(results["errors"]) == 0,
                "results": results,
                "message": f"Refreshed financial data ({'with errors' if results['errors'] else 'successfully'})",
            }

        except NON_RESUMABLE_DB_ERRORS:
            # 1213 rolled the whole transaction back, 1205 left it half-applied: a failure
            # result would let the caller carry on against that (#2969, rule from #2700).
            raise
        except Exception as e:
            frappe.log_error(f"Error refreshing financial data for member {self.name}: {str(e)}")
            return {"success": False, "error": str(e)}

    def process_payment(self):
        """Process payment for this member"""
        try:
            # Check if member has required data for payment processing
            if not self.name:
                return {"success": False, "error": "Member document must be saved first"}

            # Process payment based on member's payment method
            if self.payment_method == "SEPA Direct Debit":
                if not self.has_active_sepa_mandate():
                    return {
                        "success": False,
                        "error": _("No active SEPA mandate found for direct debit processing"),
                    }
                return {
                    "success": False,
                    "error": _("SEPA direct debit batch processing is not yet implemented"),
                }

            elif self.payment_method == "Bank Transfer":
                return {"success": False, "error": _("Bank transfer processing is not yet implemented")}

            else:
                return {"success": False, "error": f"Unsupported payment method: {self.payment_method}"}

        except Exception as e:
            frappe.log_error(f"Error processing payment for member {self.name}: {str(e)}")
            return {"success": False, "error": str(e)}

    def mark_as_paid(self):
        """Mark this member as paid"""
        try:
            # Update payment status for outstanding invoices
            from verenigingen.utils.financial_utils import get_outstanding_invoices

            outstanding_invoices = get_outstanding_invoices(
                self.customer, fields=["name", "outstanding_amount", "company", "debit_to"]
            )

            for invoice in outstanding_invoices:
                if invoice.outstanding_amount > 0:
                    # Create payment entry. company/paid_from/paid_to were never set
                    # here (#1200): insert() fails the same #906 way ("Source
                    # Exchange Rate is mandatory"). paid_from is the invoice's own
                    # receivable account (matches Payment Entry's "Receive"
                    # convention: party_account = paid_from) -- the same
                    # invoice.debit_to reuse #906's fix made for the reciprocal
                    # "Pay" refund's paid_to. paid_to (the bank/cash side) reuses
                    # #906's own get_default_bank_cash_account() helper directly.
                    from erpnext.accounts.doctype.journal_entry.journal_entry import (
                        get_default_bank_cash_account,
                    )

                    bank_account = get_default_bank_cash_account(
                        invoice.company, "Bank"
                    ) or get_default_bank_cash_account(invoice.company, "Cash")
                    if not bank_account:
                        frappe.log_error(
                            f"No default bank/cash account configured for company {invoice.company}"
                        )
                        continue

                    payment_entry = frappe.new_doc("Payment Entry")
                    payment_entry.payment_type = "Receive"
                    payment_entry.company = invoice.company
                    payment_entry.party_type = "Customer"
                    payment_entry.party = self.customer
                    payment_entry.paid_from = invoice.debit_to
                    payment_entry.paid_to = bank_account["account"]
                    payment_entry.paid_amount = invoice.outstanding_amount
                    payment_entry.received_amount = invoice.outstanding_amount
                    payment_entry.reference_no = f"Manual payment - {self.name}"
                    payment_entry.reference_date = frappe.utils.today()

                    # Link to invoice
                    payment_entry.append(
                        "references",
                        {
                            "reference_doctype": "Sales Invoice",
                            "reference_name": invoice.name,
                            "allocated_amount": invoice.outstanding_amount,
                        },
                    )

                    payment_entry.insert()
                    # reload() guards against #609 (whole-second creation/modified
                    # timestamp -> TimestampMismatchError / CannotChangeConstantError
                    # on submit(), frappe#38219 precedent). Belt-and-braces alongside
                    # the doc_events["*"] on_change normaliser -- see
                    # verenigingen/api/chapter_join.py's matching call for the full
                    # rationale.
                    payment_entry.reload()
                    payment_entry.submit()

            # Refresh payment history
            self.refresh_financial_data()

            return {
                "success": True,
                "message": f"Member marked as paid - processed {len(outstanding_invoices)} invoices",
            }

        except Exception as e:
            frappe.log_error(f"Error marking member as paid {self.name}: {str(e)}")
            return {"success": False, "error": str(e)}

    def get_financial_summary(self):
        """Get comprehensive financial summary for this member"""
        try:
            # Calculate totals, outstanding amounts, etc.
            payment_history = getattr(self, "payment_history", [])

            stats = {
                "total_payments": len(payment_history),
                "total_amount": sum(flt(p.amount or 0) for p in payment_history),
                "outstanding_amount": sum(flt(p.outstanding_amount or 0) for p in payment_history),
                "paid_invoices": len([p for p in payment_history if p.payment_status == "Paid"]),
                "overdue_invoices": len([p for p in payment_history if p.payment_status == "Overdue"]),
                "unpaid_invoices": len(
                    [p for p in payment_history if p.payment_status in ["Unpaid", "Partially Paid"]]
                ),
                "has_sepa_mandate": self.has_active_sepa_mandate(),
                "payment_method": getattr(self, "payment_method", "Not Set"),
                "membership_invoices": len(
                    [p for p in payment_history if p.transaction_type == "Membership Invoice"]
                ),
                "regular_invoices": len(
                    [p for p in payment_history if p.transaction_type == "Regular Invoice"]
                ),
            }

            # Add SEPA mandate details if available
            if stats["has_sepa_mandate"]:
                mandate = self.get_default_sepa_mandate()
                if mandate:
                    stats["sepa_mandate_id"] = mandate.mandate_id
                    stats["sepa_mandate_status"] = mandate.status
                    stats["sepa_mandate_expiry"] = mandate.expiry_date

            return stats

        except Exception as e:
            frappe.log_error(f"Error getting financial summary for member {self.name}: {str(e)}")
            return {}
