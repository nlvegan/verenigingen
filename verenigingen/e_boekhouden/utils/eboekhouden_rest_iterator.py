"""
E-Boekhouden REST API Iterator

Fetches all mutations by iterating through mutation IDs. This client specializes
in ID-based iteration and type-based fetching for bulk data retrieval.

Uses EBoekhoudenHTTPClientMixin for consistent token management and retry handling.
"""

from typing import Any, Dict, List, Optional

import frappe
import requests

from verenigingen.utils.security.api_security_framework import OperationType, high_security_api

from .http_client_mixin import EBoekhoudenHTTPClientMixin


class IncompleteMutationFetchError(Exception):
    """An e-Boekhouden fetch failed (not a 404), so the data returned so far is NOT complete.

    Raised for a failed mutation page (#3896), mutation detail (#3923) or relation fetch
    (#4435). Returning a partial list or None would let an import book only part of the
    period, or read an outage as "not found"; callers must treat this as a failed fetch.
    """


class EBoekhoudenRESTIterator(EBoekhoudenHTTPClientMixin):
    """
    REST API iterator for fetching e-Boekhouden mutations by ID or type.

    This client specializes in:
    - Fetching mutations by type with pagination
    - Estimating mutation ID ranges
    - Bulk mutation retrieval for migrations

    Inherits token management and retry logic from EBoekhoudenHTTPClientMixin.
    """

    def __init__(self, settings=None):
        """
        Initialize the REST iterator.

        Args:
            settings: E-Boekhouden Settings document, or None to load automatically
        """
        self._init_http_client(settings)

    def fetch_mutation_detail(self, mutation_id: int) -> Optional[Dict[str, Any]]:
        """
        Fetch detailed mutation data.

        Uses _request_with_retry for automatic retry on transient errors and
        token refresh on authentication failures.

        Args:
            mutation_id: The mutation ID to fetch

        Returns:
            Detailed mutation data, or None when the id does not exist (404)

        Raises:
            IncompleteMutationFetchError: any other failure (exception, 5xx, 401/403, other
                non-200). Returning None for those would be read as "not found" and the
                mutation silently dropped (#3923).
        """
        url = f"{self.base_url}/v1/mutation/{mutation_id}"
        try:
            response = self._request_with_retry("GET", url)
            if response.status_code == 200:
                return response.json()
        except Exception as e:
            message = f"Error fetching detail of mutation {mutation_id}: {str(e)}"
            frappe.log_error(title="REST Iterator", message=message)
            raise IncompleteMutationFetchError(message) from e

        if response.status_code == 404:
            return None

        message = f"Failed to fetch detail of mutation {mutation_id}: {response.status_code}"
        frappe.log_error(title="REST Iterator", message=message)
        raise IncompleteMutationFetchError(message)

    def fetch_mutations_by_type(
        self, mutation_type: int, limit: int = 500, progress_callback=None
    ) -> List[Dict[str, Any]]:
        """
        Fetch all mutations of a specific type using pagination

        Args:
            mutation_type: The mutation type (0=opening, 1=PINV/received, 2=SINV/sent, 3=customer payment, etc.)
            limit: Number of mutations per request (max 500)
            progress_callback: Optional callback for progress updates

        Returns:
            List of all mutations of the specified type

        Raises:
            IncompleteMutationFetchError: a page request failed (after the transport's own
                retries), so the list would be partial
        """
        all_mutations = []
        offset = 0
        total_fetched = 0

        while True:
            try:
                url = f"{self.base_url}/v1/mutation"
                params = {"type": mutation_type, "limit": min(limit, 500), "offset": offset}  # API max is 500

                response = self._request_with_retry("GET", url, params=params)

                if response.status_code == 200:
                    response_data = response.json()

                    if isinstance(response_data, dict) and "items" in response_data:
                        batch_mutations = response_data["items"]

                        if not batch_mutations:
                            # No more mutations to fetch
                            break

                        # Get detailed data for each mutation
                        detailed_mutations = []
                        for mutation in batch_mutations:
                            mutation_id = mutation.get("id")
                            if mutation_id is not None:
                                detailed = self.fetch_mutation_detail(mutation_id)
                                if not detailed:
                                    # 404 (id gone since the list): skip it, but leave a trace.
                                    frappe.log_error(
                                        title="REST Iterator",
                                        message=(
                                            f"Skipped mutation {mutation_id} of type {mutation_type}: "
                                            f"no detail returned (404 or empty body)"
                                        ),
                                    )
                                else:
                                    # DO NOT copy amount field for Type 1 (Purchase Invoices) or Type 2 (Sales Invoices)
                                    # These mutation types can have mixed positive/negative line items,
                                    # and the summary amount (net total) would incorrectly trigger credit note detection
                                    # Credit note detection must analyze individual line items, not just the net amount
                                    mutation_type_value = detailed.get("type", mutation.get("type"))
                                    if mutation_type_value not in [1, 2]:
                                        # For other mutation types (payments, journal entries, etc.), preserve amount field
                                        if "amount" not in detailed or detailed.get("amount") is None:
                                            if "amount" in mutation:
                                                detailed["amount"] = mutation["amount"]
                                    detailed_mutations.append(detailed)

                        all_mutations.extend(detailed_mutations)
                        total_fetched += len(detailed_mutations)

                        # Progress callback
                        if progress_callback:
                            progress_callback(
                                {
                                    "mutation_type": mutation_type,
                                    "batch_size": len(detailed_mutations),
                                    "total_fetched": total_fetched,
                                    "offset": offset,
                                }
                            )

                        # If we got fewer than requested, we're done
                        if len(batch_mutations) < params["limit"]:
                            break

                        offset += len(batch_mutations)

                    else:
                        message = f"Unexpected response format for type {mutation_type} at offset {offset}"
                        frappe.log_error(title="REST Iterator", message=message)
                        raise IncompleteMutationFetchError(message)

                else:
                    message = (
                        f"Failed to fetch mutations of type {mutation_type} at offset {offset}: "
                        f"{response.status_code}"
                    )
                    frappe.log_error(title="REST Iterator", message=message)
                    raise IncompleteMutationFetchError(message)

            except IncompleteMutationFetchError:
                raise
            except Exception as e:
                message = f"Error fetching mutations of type {mutation_type} at offset {offset}: {str(e)}"
                frappe.log_error(title="REST Iterator", message=message)
                raise IncompleteMutationFetchError(message) from e

        return all_mutations

    def estimate_id_range(self) -> Dict[str, Any]:
        """
        Estimate the range of mutation IDs by probing

        Returns:
            Dict with estimated start and end IDs
        """
        # Start with some reasonable guesses - INCLUDE 0 for opening balances!
        test_points = [0, 1, 100, 1000, 5000, 7000, 8000, 9000, 10000, 15000, 20000]

        lowest_found = None
        highest_found = None

        # Explicitly check for mutation 0 (opening balances) FIRST
        if self.fetch_mutation_detail(0):
            lowest_found = 0

        for test_id in test_points:
            mutation = self.fetch_mutation_detail(test_id)
            if mutation:
                if lowest_found is None or test_id < lowest_found:
                    lowest_found = test_id
                if highest_found is None or test_id > highest_found:
                    highest_found = test_id

        # If we found something, search around the boundaries
        if lowest_found is not None and lowest_found > 0:
            # Search backwards from lowest to find actual start - go down to 0
            for i in range(20):
                test_id = lowest_found - (i * 10)
                if test_id < 0:  # Changed from < 1 to < 0
                    break
                if self.fetch_mutation_detail(test_id):
                    lowest_found = test_id
                else:
                    break

        if highest_found:
            # Search forward from highest to find actual end
            for i in range(50):
                test_id = highest_found + (i * 10)
                if self.fetch_mutation_detail(test_id):
                    highest_found = test_id
                else:
                    break

        return {
            "success": bool(lowest_found is not None),
            "lowest_id": lowest_found if lowest_found is not None else 1,
            "highest_id": highest_found or 10000,
            "estimated": True,
        }


# from datetime import timedelta  # Duplicate import removed


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def estimate_mutation_range():
    """Estimate the range of mutation IDs"""
    try:
        iterator = EBoekhoudenRESTIterator()

        print("Estimating mutation ID range...")
        result = iterator.estimate_id_range()

        if result["success"]:
            print(f"\nEstimated range: {result['lowest_id']} to {result['highest_id']}")
            print(f"Total mutations (estimated): {result['highest_id'] - result['lowest_id'] + 1}")

            return {
                "success": True,
                "lowest_id": result["lowest_id"],
                "highest_id": result["highest_id"],
                "estimated_count": result["highest_id"] - result["lowest_id"] + 1,
            }
        else:
            return {"success": False, "error": "Could not find any mutations"}

    except Exception as e:
        return {"success": False, "error": str(e)}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def fix_crediteuren_accounts():
    """Fix Crediteuren accounts to be Payable type"""
    try:
        company = frappe.get_single("E-Boekhouden Settings").default_company

        # Find all Crediteuren accounts that are not Payable
        accounts = frappe.get_all(
            "Account",
            filters={
                "company": company,
                "account_name": ["like", "%Crediteuren%"],
                "account_type": ["!=", "Payable"],
                "is_group": 0,
            },
            fields=["name", "account_name", "account_type"],
        )

        fixed_count = 0
        for account in accounts:
            doc = frappe.get_doc("Account", account["name"])
            doc.account_type = "Payable"
            doc.root_type = "Liability"
            doc.save()
            fixed_count += 1

        return {
            "success": True,
            "fixed_count": fixed_count,
            "accounts_fixed": [acc["name"] for acc in accounts],
        }

    except Exception as e:
        import traceback

        return {"success": False, "error": str(e), "traceback": traceback.format_exc()}
